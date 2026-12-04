import asyncio
import base64
import json
import httpx
import logging
import time
from typing import Any, Dict, List, Optional
from app.config import settings

logger = logging.getLogger(__name__)


class ReceiptAnalysisError(RuntimeError):
    """Raised when the configured vision model cannot analyze a receipt image.

    ``usage`` は、AIが実際に動いたと分かっているときだけ入れる（費用がかかったので、読み取り枠は戻さない）。
    ``ai_may_have_run`` は、依頼を送りきった後で返事を受け取れなかった・読めなかったときに True にする。
    AI側では処理が進んで費用がかかっているおそれがあるので、このときも読み取り枠は戻さない。
    """

    def __init__(self, message: str, usage: Dict[str, Any] | None = None, ai_may_have_run: bool = False):
        super().__init__(message)
        self.usage = usage or {}
        self.ai_may_have_run = bool(ai_may_have_run)


OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
# 混雑や瞬断のような一時的な失敗。少し待って1回だけやり直す。
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
AI_RETRY_DELAY_SECONDS = 1.5
AI_ATTEMPTS = 2
# 依頼を送りきる前に起きる失敗（つながらない、送信の途中で切れた）。AIは動いていないので、費用はかかっていない。
# これ以外の通信の失敗（返事待ちの時間切れなど）は、AI側で処理が進んでいるおそれがあるものとして扱う。
_NOT_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.WriteTimeout,
    httpx.WriteError,
    httpx.LocalProtocolError,
    httpx.UnsupportedProtocol,
)


def _reply_body(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _raw_usage(body: Any) -> Dict[str, Any]:
    usage = body.get("usage") if isinstance(body, dict) else None
    return usage if isinstance(usage, dict) else {}


def _was_billed(raw_usage: Dict[str, Any]) -> bool:
    """返事に、トークン数か費用が1つでも載っていれば「費用がかかった」とみなす。"""
    for key in ("prompt_tokens", "completion_tokens", "total_tokens", "cost"):
        try:
            if float(raw_usage.get(key) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _body_error_code(body: Any) -> Optional[int]:
    """中身がエラーだけの返事なら、そのエラー番号（分からなければ0）。ふつうの返事なら None。

    OpenRouter は、依頼を受け付けた後の失敗（AIが返事を作る前後の失敗）を、HTTP 200 のまま
    エラーだけを載せて返すことがある。HTTPの番号だけを見ていると、成功した返事と区別できない。
    """
    if not isinstance(body, dict) or not body.get("error") or body.get("choices"):
        return None
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    try:
        return int(code)
    except (TypeError, ValueError):
        return 0


async def _post_with_retry(client: Any, headers: Dict[str, str], payload: Dict[str, Any]) -> Any:
    """AIへ送る。一時的な失敗なら、少し待って1回だけやり直す。

    返事を待っている途中の時間切れはやり直さない（すでに処理が進んでいて、二重に費用がかかるおそれがあるため）。
    """
    for attempt in range(AI_ATTEMPTS):
        last_attempt = attempt == AI_ATTEMPTS - 1
        try:
            response = await client.post(OPENROUTER_CHAT_URL, headers=headers, json=payload)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if last_attempt:
                raise
            await asyncio.sleep(AI_RETRY_DELAY_SECONDS)
            continue
        if response.status_code in RETRYABLE_STATUS_CODES and not last_attempt:
            logger.warning("OpenRouter returned HTTP %s; retrying once", response.status_code)
            await asyncio.sleep(AI_RETRY_DELAY_SECONDS)
            continue
        if response.status_code == 200 and not last_attempt:
            # HTTP 200 のまま中身がエラーだけ、という一時的な失敗も1回だけやり直す
            # （費用がかかった形跡があるときは、二重の費用を避けるためやり直さない）。
            body = _reply_body(response)
            body_error = _body_error_code(body)
            if body_error in RETRYABLE_STATUS_CODES and not _was_billed(_raw_usage(body)):
                logger.warning("OpenRouter returned error %s inside an HTTP 200 reply; retrying once", body_error)
                await asyncio.sleep(AI_RETRY_DELAY_SECONDS)
                continue
        return response
    raise RuntimeError("unreachable")


# 運営側の対応が必要な状態。402は前払い残高の不足、403はキーや予算の上限到達（または利用の制限）、401はキーの無効。
OPERATOR_ACTION_STATUS_CODES = frozenset({401, 402, 403})
# 監視で拾うための目印（この文字列でログの通知を設定する）。
AI_UNAVAILABLE_LOG_MARKER = "KAKEIBO_AI_UNAVAILABLE"


def _status_error_message(status_code: int) -> str:
    if not status_code:
        return "AI解析サービスがエラーを返しました。時間をおいてもう一度お試しください。"
    if status_code in OPERATOR_ACTION_STATUS_CODES:
        # 利用者には原因を押しつけず、手入力へ案内する。
        return "AI読み取りを一時的に利用できません。時間をおいてお試しいただくか、手入力で記録してください。"
    if status_code == 429:
        return "AI読み取りが混み合っています。少し待ってからもう一度お試しください。"
    return f"AI解析サービスがエラーを返しました（HTTP {status_code}）。"


# 日本のスーパー・コンビニレシート特有の記法に完全対応した超高精度プロンプト
DEFAULT_RECEIPT_CATEGORIES = ["食費", "日用品", "衛生用品", "交際費", "その他"]

JAPANESE_RECEIPT_PROMPT = """
あなたは日本のレシート解析および会計データ抽出の最高峰エキスパートAIです。
提供されたレシート画像を隅々まで正確に読み取り、画像内にあるすべてのレシートを個別に抽出してください。以下の厳密なルールに従ってJSONを出力してください。

【複数レシートの扱い】
- 画像内にレシートが複数枚ある場合、見えている各レシートを必ず別々の要素として抽出してください。別のレシートの品目や合計を混ぜないでください。
- レシートは画像の上から下、同じ高さでは左から右の順で並べてください。
- レシートが重なっていて文字や合計が見えない場合は、推測で補わず、読める情報だけを抽出してください。
- レシートが1枚も見つからない場合は、`receipts` に空配列を返してください。

【厳密な抽出ルール】
1. 店舗名 (store):
   - レシート最上部のロゴや店名（例: "maruetsu 鹿島田店", "セブンイレブン" など）を正確に抽出してください。

2. 日付 (date):
   - レシートに記載されている購入日時（例: "2025年 9月27日 (土) 18:46" -> "2025-09-27T18:46:00"）をISO8601形式で抽出してください。

3. 最終税込合計金額 (total):
   - 「小計」や「外税%商品金額計」ではなく、消費税が含まれた最終支払額の【合計】金額（例: "合計 ¥2,676" なら 2676）を整数値で抽出してください。

4. 消費税と金額整合 (最重要):
   - `subtotal` に税抜商品の小計、`tax` に消費税の合計、`taxes` に税率ごとの税額（例: [{"rate": 8, "amount": 80}, {"rate": 10, "amount": 120}])を整数で抽出してください。読み取れない場合は 0 または空配列にしてください。
   - `items[].price` は必ず「税額を適切に配賦した後の税込の1個あたり実効単価」としてください。レシート上で商品価格と消費税が別表示でも、税抜価格のまま返してはいけません。
   - 税率が複数ある場合は、各商品の税区分・税率に応じて税額を商品へ配賦してください。税額の1円未満の端数は、対象商品の金額比で配賦し、最後に最も金額の大きい対象商品で調整してください。
   - 商品価格がすでに税込表示（内税）の場合は税額を二重加算しないでください。
   - `sum(items[].price * items[].quantity)` が、印字された税込の `total` と必ず一致するようにしてください。割引・クーポン・ポイント値引き後の実支払額を使い、支払方法やお釣りは含めないでください。

5. 購入品目リスト (items):
   - 商品名から "外8", "外10", "内8" などの税区分マークや記号は除去してください。
   - 「自動割引 30%∇ -277」や「組合せ値引(額) -8」などの割引・値引き行がある場合：
     - 直前の該当商品の単価・価格に割引を反映させるか、または正しく引いた後の金額を設定してください。
     - 例: 「豚ロース生姜焼 923円」の直下に「自動割引 30%∇ -277」がある場合、この商品の実質価格は 646円 (923 - 277) です。
     - 例: 「ひとり鍋 2個 358円」の直下に「組合せ値引(額) -8」がある場合、この商品の実質価格は 350円 (358 - 8) です。
   - 「小計」「消費税等」「合計」「お買物券」「クレ金額」などの集計・決済行は items に含めないでください。
   - 各商品のカテゴリは [{categories}] から最も近いものを1つ割り当ててください。どれにも当てはまらない場合は「その他」にしてください。

【出力フォーマット (JSONのみ)】
{"receipts": [{
  "store": "maruetsu 鹿島田店",
  "date": "2025-09-27T18:46:00",
  "total": 2676,
  "confidence": 0.98,
  "subtotal": 2478,
  "tax": 198,
  "taxes": [{"rate": 8, "amount": 198}],
  "items": [
    {
      "name": "ひとり鍋",
      "price": 175,
      "quantity": 2,
      "category": "食費"
    },
    {
      "name": "玉ねぎ",
      "price": 158,
      "quantity": 1,
      "category": "食費"
    },
    {
      "name": "金つぶたまご醤油",
      "price": 88,
      "quantity": 1,
      "category": "食費"
    },
    {
      "name": "ＴＶえびいか",
      "price": 298,
      "quantity": 1,
      "category": "食費"
    },
    {
      "name": "豚ロース生姜焼 (値引後)",
      "price": 646,
      "quantity": 1,
      "category": "食費"
    },
    {
      "name": "国産若鶏もも肉",
      "price": 938,
      "quantity": 1,
      "category": "食費"
    }
  ]
}]}

必ず余計な解説やMarkdown装飾（```jsonなど）を含めず、ValidなJSONオブジェクトのみを返してください。
"""

def build_receipt_prompt(categories: List[str] | None = None) -> str:
    """Insert the household's categories into the prompt. Names are user data, so keep them short and plain."""
    cleaned: List[str] = []
    for name in categories or DEFAULT_RECEIPT_CATEGORIES:
        text = " ".join(str(name).replace("[", "").replace("]", "").split())[:40]
        if text and text not in cleaned:
            cleaned.append(text)
    if "その他" not in cleaned:
        cleaned.append("その他")
    return JAPANESE_RECEIPT_PROMPT.replace("{categories}", ", ".join(cleaned[:30]))


async def analyze_receipt_image(
    image_bytes: bytes,
    content_type: str = "image/jpeg",
    household_id: str = "",
    categories: List[str] | None = None,
) -> Dict[str, Any]:
    """
    レシート画像を Base64 に変換し、OpenRouter 上の高精度ビジョンAIに送信して構造化データを取得する関数
    """
    if not settings.OPENROUTER_API_KEY:
        # キーが設定されていない（デプロイで設定が外れたなど）。キーの無効（401）と同じく運営側の対応が必要なので、
        # 利用者には手入力を案内し、監視で拾えるよう決まった目印を付けて記録する。
        logger.error("%s OPENROUTER_API_KEY is not configured", AI_UNAVAILABLE_LOG_MARKER)
        raise ReceiptAnalysisError(_status_error_message(401))

    base64_image = base64.b64encode(image_bytes).decode('utf-8')
    image_data_url = f"data:{content_type};base64,{base64_image}"

    headers = {
        "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}",
        "HTTP-Referer": "https://kakeibo-ver2.local",
        "X-Title": "NextGen Kakeibo App",
        "Content-Type": "application/json"
    }

    # OpenRouterで使用するモデル。DEFAULT_AI_MODELで指定したモデルをそのまま使用する。
    target_model = settings.DEFAULT_AI_MODEL

    payload = {
        "model": target_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": build_receipt_prompt(categories)},
                    {
                        "type": "image_url",
                        "image_url": {"url": image_data_url}
                    }
                ]
            }
        ],
    }
    if household_id:
        payload["user"] = household_id[:256]
    # 返答の長さに上限をつける（異常に長い返答で1回の費用が跳ね上がるのを防ぐ）。
    if int(settings.AI_MAX_OUTPUT_TOKENS) > 0:
        payload["max_tokens"] = int(settings.AI_MAX_OUTPUT_TOKENS)

    # GPT-5.6系列ではプロバイダ既定の推論設定を使い、その他のモデルには低いtemperatureを指定する。
    if not target_model.startswith("openai/gpt-5.6"):
        payload["temperature"] = 0.1

    usage_details: Dict[str, Any] = {}
    # AIが実際に動いた証拠があるか（返事の本体がある、またはトークン数・費用が載っている）。
    ai_ran = False
    # AIサービスから何らかの返事（HTTP 200）を受け取ったか。
    reply_received = False
    started_at = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await _post_with_retry(client, headers, payload)
            response.raise_for_status()
            reply_received = True
            res_json = response.json()
            raw_usage = _raw_usage(res_json)
            completion_details = raw_usage.get("completion_tokens_details")
            if not isinstance(completion_details, dict):
                completion_details = {}
            usage_details = {
                "request_id": str(res_json.get("id") or ""),
                "model": str(res_json.get("model") or target_model),
                "prompt_tokens": int(raw_usage.get("prompt_tokens") or 0),
                "completion_tokens": int(raw_usage.get("completion_tokens") or 0),
                "reasoning_tokens": int(completion_details.get("reasoning_tokens") or 0),
                "total_tokens": int(raw_usage.get("total_tokens") or 0),
                "cost_usd": float(raw_usage.get("cost") or 0),
                "duration_ms": max(0, int((time.perf_counter() - started_at) * 1000)),
            }
            ai_ran = bool(res_json.get("choices")) or _was_billed(raw_usage)
            error_code = _body_error_code(res_json)
            if error_code is not None:
                # HTTP 200 のまま、中身がエラーだけの返事。AIが動いた形跡がなければ、費用はかかっていないので
                # 利用として数えない（読み取り枠は戻る）。
                if error_code in OPERATOR_ACTION_STATUS_CODES:
                    logger.error("%s OpenRouter returned error %s inside an HTTP 200 reply", AI_UNAVAILABLE_LOG_MARKER, error_code)
                else:
                    logger.error("OpenRouter returned error %s inside an HTTP 200 reply", error_code)
                raise ReceiptAnalysisError(_status_error_message(error_code))
            if res_json["choices"][0].get("finish_reason") == "length":
                # 返答が上限の長さで打ち切られた（品目が非常に多い、または複数のレシートが写っている）。
                raise ReceiptAnalysisError("レシートの内容が長く、読み取りきれませんでした。レシートを分けて撮り直してください。")
            raw_content = res_json["choices"][0]["message"].get("content")
            if isinstance(raw_content, list):
                raw_content = "\n".join(
                    part.get("text", "") for part in raw_content if isinstance(part, dict)
                )
            if not isinstance(raw_content, str) or not raw_content.strip():
                raise ReceiptAnalysisError("AIから解析結果が返りませんでした。")
            raw_content = raw_content.strip()

            # Markdownコードブロック除去
            if raw_content.startswith("```"):
                lines = raw_content.split("\n")
                if lines[0].startswith("```"):
                    lines = lines[1:]
                if lines and lines[-1].startswith("```"):
                    lines = lines[:-1]
                raw_content = "\n".join(lines).strip()

            try:
                parsed_result = json.loads(raw_content)
            except json.JSONDecodeError:
                start = raw_content.find("{")
                end = raw_content.rfind("}")
                if start < 0 or end <= start:
                    raise ReceiptAnalysisError("AIの応答をJSONとして解釈できませんでした。")
                try:
                    parsed_result = json.loads(raw_content[start:end + 1])
                except json.JSONDecodeError as parse_error:
                    raise ReceiptAnalysisError("AIの応答をJSONとして解釈できませんでした。") from parse_error
            result = normalize_receipt_batch(parsed_result)
            result["_usage"] = usage_details
            return result

    except ReceiptAnalysisError as exc:
        if not exc.usage and ai_ran:
            exc.usage = usage_details
        raise
    except httpx.HTTPStatusError as e:
        status_code = e.response.status_code
        if status_code in OPERATOR_ACTION_STATUS_CODES:
            # 監視で拾えるよう、決まった目印を付けて記録する（残高の補充や、キー・上限の見直しが必要）。
            logger.error("%s OpenRouter returned HTTP %s", AI_UNAVAILABLE_LOG_MARKER, status_code)
        else:
            logger.error("OpenRouter APIエラー: %s", e, exc_info=True)
        raise ReceiptAnalysisError(_status_error_message(status_code)) from e
    except httpx.HTTPError as e:
        logger.error("OpenRouter APIへの接続に失敗しました: %s", e, exc_info=True)
        if isinstance(e, _NOT_SENT_ERRORS):
            # 依頼を送りきる前の失敗。AIは動いていないので、読み取り枠は戻してよい。
            raise ReceiptAnalysisError("AI解析サービスに接続できませんでした。") from e
        # 依頼を送った後で返事を受け取れなかった（返事待ちの時間切れなど）。途中で取り消せないので、
        # AI側では処理が進み、費用がかかっているおそれがある。費用の上限を守るため、読み取り枠は戻さない。
        raise ReceiptAnalysisError(
            "AIからの返事を受け取れませんでした。時間をおいてもう一度お試しください。",
            ai_may_have_run=True,
        ) from e
    except Exception as e:
        logger.error("AI画像解析に失敗しました: %s", e, exc_info=True)
        # 返事は届いたのに中身を読めなかった。AIが動いたかどうか分からないときも、読み取り枠は戻さない。
        raise ReceiptAnalysisError(
            "AIから返った解析結果を読み取れませんでした。",
            usage=usage_details if ai_ran else None,
            ai_may_have_run=reply_received,
        ) from e

def _to_int(value: Any, default: int = 0) -> int:
    """Convert common receipt number formats (¥1,234 / 1234.0) to yen."""
    if value is None or isinstance(value, bool):
        return default
    try:
        if isinstance(value, str):
            value = value.replace(",", "").replace("¥", "").replace("円", "").replace("%", "").strip()
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _to_confidence(value: Any) -> float:
    """Accept 0.93, "0.93", 93 or "93%" and return a value between 0 and 1."""
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        number = float(str(value).replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0
    if number > 1:
        number /= 100
    return min(1.0, max(0.0, number))


def _explicit_tax_total(candidate: Dict[str, Any]) -> Any:
    """Return a declared tax amount, or None when the model did not provide one."""
    for key in ("tax", "tax_total", "tax_amount"):
        if key in candidate and candidate.get(key) not in (None, ""):
            return _to_int(candidate.get(key))
    taxes = candidate.get("taxes")
    if isinstance(taxes, list):
        amounts = [_to_int(tax.get("amount")) for tax in taxes if isinstance(tax, dict)]
        if amounts:
            return sum(amounts)
    return None


def _distribute_delta(delta: int, weights: List[int]) -> List[int]:
    """Distribute a yen delta proportionally with deterministic largest-remainder rounding."""
    if not weights or delta == 0:
        return [0] * len(weights)
    positive_weights = [max(0, weight) for weight in weights]
    if not any(positive_weights):
        positive_weights = [1] * len(weights)
    magnitude = abs(delta)
    weight_total = sum(positive_weights)
    allocations = [(magnitude * weight) // weight_total for weight in positive_weights]
    remainders = [
        (magnitude * weight) % weight_total for weight in positive_weights
    ]
    remaining = magnitude - sum(allocations)
    for index in sorted(range(len(weights)), key=lambda i: (remainders[i], positive_weights[i]), reverse=True)[:remaining]:
        allocations[index] += 1
    sign = 1 if delta > 0 else -1
    return [sign * allocation for allocation in allocations]


def _reconcile_receipt_items(candidate: Dict[str, Any], raw_items: List[Any]) -> tuple[List[Dict[str, Any]], bool]:
    """Make the displayed item line totals add up to the printed tax-inclusive total."""
    items: List[Dict[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        quantity = max(1, _to_int(raw_item.get("quantity"), 1))
        price = max(0, _to_int(raw_item.get("price"), 0))
        fallback_line_total = price * quantity
        line_total = max(0, _to_int(raw_item.get("line_total"), fallback_line_total))
        item = {
            "name": str(raw_item.get("name") or "").strip(),
            "price": price,
            "quantity": quantity,
            "category": str(raw_item.get("category") or "その他"),
            "line_total": line_total,
        }
        if raw_item.get("tax_rate") not in (None, ""):
            item["tax_rate"] = _to_int(raw_item.get("tax_rate"))
        items.append(item)

    total = _to_int(candidate.get("total"))
    if total <= 0 or not items:
        return items, False

    current_total = sum(item["line_total"] for item in items)
    delta = total - current_total
    if delta == 0:
        return items, False

    explicit_tax = _explicit_tax_total(candidate)
    subtotal = _to_int(candidate.get("subtotal"))
    plausible_delta = abs(delta) <= max(500, int(total * 0.25))
    if explicit_tax is None and subtotal <= 0 and not plausible_delta:
        return items, False
    if delta < -current_total:
        return items, False

    weights = []
    for item in items:
        tax_rate = item.get("tax_rate")
        weights.append(0 if tax_rate == 0 else item["line_total"])
    allocations = _distribute_delta(delta, weights)
    for item, allocation in zip(items, allocations):
        target_line_total = max(0, item["line_total"] + allocation)
        item["line_total"] = target_line_total
        item["price"] = max(0, int(round(target_line_total / item["quantity"])))
    return items, True


def normalize_receipt_batch(result: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Normalize AI responses to a consistent batch format."""
    if isinstance(result, dict) and isinstance(result.get("receipts"), list):
        candidates = result["receipts"]
    elif isinstance(result, dict):
        # Support the previous single-receipt response format.
        candidates = [result]
    elif isinstance(result, list):
        # 「receipts」で包まずに、レシートの配列だけを返すAIもある。そのままレシートの一覧として扱う
        # （これを受け付けないと、読み取り枠を使ったのに「レシートを検出できませんでした」になる）。
        candidates = result
    else:
        candidates = []

    receipts: List[Dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue

        raw_items = candidate.get("items", [])
        if not isinstance(raw_items, list):
            raw_items = []
        items, tax_reconciled = _reconcile_receipt_items(candidate, raw_items)
        raw_taxes = candidate.get("taxes", [])
        taxes = [
            {"rate": _to_int(tax.get("rate")), "amount": _to_int(tax.get("amount"))}
            for tax in raw_taxes if isinstance(tax, dict)
        ] if isinstance(raw_taxes, list) else []

        receipts.append({
            "store": str(candidate.get("store") or ""),
            "date": str(candidate.get("date") or ""),
            "total": _to_int(candidate.get("total")),
            "subtotal": _to_int(candidate.get("subtotal")),
            "tax": _explicit_tax_total(candidate) or 0,
            "taxes": taxes,
            "tax_reconciled": tax_reconciled,
            "confidence": _to_confidence(candidate.get("confidence")),
            "items": items,
        })

    return {"receipts": receipts}
