"""画面確認用のローカルサーバー（ログイン不要・サンプルデータ入り）。

本番のCloud Run APIやFirestoreには一切接続しません。frontend/ を配信し、/api/* をメモリ上の
サンプルデータで応答します。js/config.js だけ差し替えてGoogleログインを無効にします。

使い方（リポジトリのルートで実行）:
    python tools/preview_server.py            # http://localhost:5600
    python tools/preview_server.py frontend 5600 --empty    # 記録なしの初回画面
    python tools/preview_server.py frontend 5600 --legacy   # 設定APIがない旧サーバーの挙動
    python tools/preview_server.py frontend 5600 --auth     # ログイン画面の表示確認
    python tools/preview_server.py frontend 5600 --slow     # 通信が遅いときの読み込み表示
    python tools/preview_server.py frontend 5600 --partial  # 複数枚の読み取りで2枚目だけ失敗
    python tools/preview_server.py frontend 5600 --quota-low  # 今月のAI読み取りが残りわずかのときの表示
    python tools/preview_server.py frontend 5600 --support  # 設定画面の「このアプリを応援する」の表示

本番と同じく「前回から変わった分だけ」を返す同期に対応しています（--legacy のときは旧サーバーと同じく毎回全件）。
同期のたびに、全件か差分か・何件返したかを標準エラーへ表示します。

ログインした人だけに出る内容は、このサーバーでは確認できません（ログインしていない扱いになるため）。
設定画面の「利用状況」、管理者向けの「利用申請とアカウント管理」「全家計簿の利用状況と読み取り上限」は表示されず、
「家計簿とメンバー」は「メンバー情報を読み込み中...」のままです。--quota-low で見られるのは、
読み取り後の残り枚数のお知らせと、上限を超えたときの案内だけです。
これらの画面は、実際のAPIにログインした状態で確認してください。
"""
import json
import random
import re
import socket
import sys
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

args = [a for a in sys.argv[1:] if not a.startswith("--")]
FLAGS = {a for a in sys.argv[1:] if a.startswith("--")}
FRONTEND = Path(args[0] if args else "frontend").resolve()
PORT = int(args[1]) if len(args) > 1 else 5600
LEGACY = "--legacy" in FLAGS
EMPTY = "--empty" in FLAGS
SLOW = "--slow" in FLAGS
PARTIAL = "--partial" in FLAGS
MULTI = "--multi" in FLAGS
MEMBER_DEMO = "--member" in FLAGS
# 1か月にAIで読み取れる枚数（本番の初期値と同じ300枚）。--quota-low では、残りわずかの状態から始める。
QUOTA_LIMIT = 300
QUOTA_USED = 293 if "--quota-low" in FLAGS else 12

DEMO_HOUSEHOLDS = [
    {"id": "personal-demo", "name": "自分の家計簿", "role": "owner", "owner_subject": "demo-user"},
    {"id": "family-shared", "name": "家族の共有家計簿", "role": "member", "owner_subject": "family-owner"},
]
DEMO_INCOMING = [
    {
        "id": "inv-friend-1",
        "household_id": "friend-trip",
        "household_name": "旅行の割り勘家計簿",
        "role": "member",
        "status": "pending",
        "invited_by": {"name": "田中 太郎", "email": "taro@example.com"},
        "created_at": datetime.now(timezone.utc).isoformat(),
    },
    {
        "id": "inv-friend-2",
        "household_id": "club-shared",
        "household_name": "サークル会計（辞退テスト）",
        "role": "member",
        "status": "pending",
        "invited_by": {"name": "佐藤 花子", "email": "hanako@example.com"},
        "created_at": datetime.now(timezone.utc).isoformat(),
    },
]
DEMO_MEMBERS = {
    "personal-demo": [{"subject": "demo-user", "email": "demo@example.com", "name": "デモユーザー", "role": "owner", "status": "active"}],
    "family-shared": [
        {"subject": "family-owner", "email": "owner@example.com", "name": "家族オーナー", "role": "owner", "status": "active"},
        {"subject": "demo-user", "email": "demo@example.com", "name": "デモユーザー", "role": "member", "status": "active"},
    ],
    "friend-trip": [
        {"subject": "taro-1", "email": "taro@example.com", "name": "田中 太郎", "role": "owner", "status": "active"},
        {"subject": "demo-user", "email": "demo@example.com", "name": "デモユーザー", "role": "member", "status": "active"},
    ],
}

random.seed(11)
TODAY = date.today()

STORES = {
    "マルエツ 鹿島田店": [("玉ねぎ 3個", 198, "食費", 0.00), ("国産若鶏もも肉", 698, "食費", 0.04), ("牛乳 1L", 228, "食費", 0.09),
                     ("食パン 6枚", 168, "食費", 0.05), ("卵 10個", 258, "食費", 0.14), ("キャベツ", 178, "食費", -0.08),
                     ("納豆 3P", 98, "食費", 0.0), ("バナナ", 158, "食費", 0.03), ("豆腐", 68, "食費", 0.0)],
    "セブン-イレブン 新川崎店": [("おにぎり 鮭", 168, "食費", 0.06), ("ホットコーヒー R", 120, "食費", 0.08), ("サラダチキン", 258, "食費", 0.0)],
    "ウエルシア 川崎店": [("ティッシュ 5箱", 398, "日用品", 0.05), ("シャンプー 詰替", 548, "衛生用品", 0.0),
                     ("歯磨き粉", 228, "衛生用品", 0.0), ("洗濯洗剤 詰替", 438, "日用品", -0.06)],
    "ダイソー 鹿島田店": [("収納ボックス", 110, "日用品", 0.0), ("スポンジ 3P", 110, "日用品", 0.0)],
    "イオンスタイル新川崎 食品・日用品フロア レジ担当03": [
        ("コカ・コーラ 綾鷹 濃い緑茶 525ml PET ラベルレス ケース販売 24本入", 1880, "食費", 0.05),
        ("トップバリュ 九州産もち麦入り十六穀ごはん 180g 6食パック お買い得品", 598, "食費", 0.02),
    ],
}
MANUAL = [("ランチ", "交際費", 1200, "同僚と"), ("カフェ", "食費", 520, ""), ("ドラッグストア（現金）", "衛生用品", 880, "")]


def iso(d: date, h=18, m=30):
    return datetime(d.year, d.month, d.day, h, m).isoformat()


def make_receipts():
    if EMPTY:
        return []
    receipts = []
    start = date(2026, 6, 1)
    days = (TODAY - start).days
    for offset in range(days + 1):
        d = start + timedelta(days=offset)
        progress = offset / max(1, days)
        for n in range(random.choice([0, 1, 1, 1, 2])):
            store = random.choice(list(STORES))
            pool = STORES[store]
            picks = random.sample(pool, k=min(len(pool), random.randint(1, 5)))
            items = []
            for name, base, cat, drift in picks:
                q = random.choice([1, 1, 1, 2])
                p = int(round(base * (1 + drift * progress)))
                items.append({"name": name, "price": p, "quantity": q, "category": cat, "line_total": p * q})
            receipts.append({
                "id": uuid.uuid4().hex[:12], "store": store, "date": iso(d, random.randint(9, 21), random.randint(0, 59)),
                "total": sum(i["line_total"] for i in items), "confidence": round(random.uniform(0.82, 0.99), 2),
                "status": "review" if random.random() < 0.06 else "validated", "items": items, "entry_type": "receipt",
                # 本番と同じく、写真1枚ごとに別の保存名にする（同じ名前だと、画面では1枚の写真として扱われる）。
                "image_storage": {"provider": "gcs", "bucket": "mock", "object_name": f"receipts/mock/{offset}-{n}.jpg"},
            })
        if random.random() < 0.18:
            name, cat, amount, memo = random.choice(MANUAL)
            receipts.append({
                "id": uuid.uuid4().hex[:12], "store": name, "date": iso(d, 12, 0), "total": amount, "confidence": 1,
                "status": "manual", "entry_type": "manual", "memo": memo,
                "items": [{"name": name, "price": amount, "quantity": 1, "category": cat, "line_total": amount}],
            })
    # 電気代: 先月までは記録済み、今月はまだ（ホームで記録を促す）
    month = date(2026, 6, 10)
    while month < date(TODAY.year, TODAY.month, 1):
        amount = random.choice([6800, 7400, 8900, 9600, 7200])
        receipts.append({
            "id": uuid.uuid4().hex[:12], "store": "電気代", "date": iso(month, 12, 0), "total": amount, "confidence": 1,
            "status": "manual", "entry_type": "manual", "recurring_id": "power", "source_filename": "recurring:power",
            "items": [{"name": "電気代", "price": amount, "quantity": 1, "category": "住居・光熱", "line_total": amount}],
        })
        month = date(month.year + (month.month // 12), month.month % 12 + 1, 10)
    return receipts


RECEIPTS = make_receipts()

# ===== 変わった分だけの同期（本番の shared_storage.py と同じ考え方） =====
SYNC_SAFETY_MARGIN = timedelta(minutes=5)
SYNC_MAX_CURSOR_AGE = timedelta(days=365)
CHANGED_AT = {}   # 記録ID -> 最後に変わった時刻
DELETED_AT = {}   # 消した記録ID -> 消した時刻


def now_utc():
    return datetime.now(timezone.utc)


# このサーバーを起動した時刻。記録は起動のたびに作り直すので、前回の起動中に渡した起点は使えない。
STARTED_AT = now_utc()


def touch(receipt_id):
    CHANGED_AT[receipt_id] = now_utc()


def new_sync_cursor():
    return (now_utc() - SYNC_SAFETY_MARGIN).isoformat()


def parse_sync_cursor(value):
    try:
        parsed = datetime.fromisoformat(str(value or "").strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    now = now_utc()
    if parsed > now or now - parsed > SYNC_MAX_CURSOR_AGE:
        return None
    # 前回の起動中に渡した起点なら、全件を返す（そのまま使うと、ブラウザーに前回の記録が残ったままになる）。
    if parsed < STARTED_AT - SYNC_SAFETY_MARGIN:
        return None
    return parsed

SETTINGS = None if EMPTY else {
    "categories": [
        {"name": "食費", "color": "c1", "budget": 45000}, {"name": "日用品", "color": "c2", "budget": 8000},
        {"name": "衛生用品", "color": "c3", "budget": 5000}, {"name": "交際費", "color": "c4", "budget": 10000},
        {"name": "住居・光熱", "color": "c5", "budget": 0}, {"name": "通信・サブスク", "color": "c7", "budget": 0},
        {"name": "その他", "color": "gray", "budget": 0},
    ],
    "monthly_budget": 170000,
    "recurring": [
        {"id": "rent", "name": "家賃", "amount": 85000, "category": "住居・光熱", "day": 27, "start_month": "2026-06", "end_month": "", "memo": ""},
        {"id": "phone", "name": "スマホ代", "amount": 3280, "category": "通信・サブスク", "day": 20, "start_month": "2026-06", "end_month": "", "memo": ""},
        {"id": "video", "name": "動画配信", "amount": 990, "category": "通信・サブスク", "day": 3, "start_month": "2026-06", "end_month": "", "memo": ""},
        {"id": "power", "name": "電気代", "amount": 0, "category": "住居・光熱", "day": 10, "start_month": "2026-06", "end_month": "", "memo": ""},
    ],
}
DEFAULT_SETTINGS = {
    "categories": [
        {"name": "食費", "color": "c1", "budget": 0}, {"name": "日用品", "color": "c2", "budget": 0},
        {"name": "衛生用品", "color": "c3", "budget": 0}, {"name": "交際費", "color": "c4", "budget": 0},
        {"name": "住居・光熱", "color": "c5", "budget": 0}, {"name": "通信・サブスク", "color": "c7", "budget": 0},
        {"name": "その他", "color": "gray", "budget": 0},
    ],
    "monthly_budget": 0, "recurring": [], "is_default": True,
}

RECEIPT_SVG = """<svg xmlns='http://www.w3.org/2000/svg' width='360' height='640' viewBox='0 0 360 640'>
<rect width='360' height='640' fill='#fff'/><g font-family='monospace' font-size='16' fill='#222'>
<text x='24' y='48' font-size='22'>{store}</text><text x='24' y='80'>{date}</text>{lines}
<text x='24' y='600' font-size='20'>合計 ¥{total:,}</text></g></svg>"""


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(FRONTEND), **kw)

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, self.path))

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _find(self, rid):
        return next((r for r in RECEIPTS if r["id"] == rid), None)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/js/config.js":
            client_id = "000000000000-mock.apps.googleusercontent.com" if ("--auth" in FLAGS or MEMBER_DEMO) else ""
            # 応援ページのアドレスは、確認用の見本（実在の支払いページではない）。
            support_url = "https://example.com/support" if "--support" in FLAGS else ""
            extra = ""
            if MEMBER_DEMO:
                import base64
                exp = int(time.time()) + 3600 * 6
                header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode().rstrip("=")
                payload = base64.urlsafe_b64encode(json.dumps({"sub": "demo-user", "email": "demo@example.com", "exp": exp}).encode()).decode().rstrip("=")
                fake_jwt = f"{header}.{payload}.sig"
                extra = (
                    f'try {{ localStorage.setItem("kakeibo.googleIdToken.v1", "{fake_jwt}"); '
                    f'if (!localStorage.getItem("kakeibo.activeHousehold.v1")) localStorage.setItem("kakeibo.activeHousehold.v1", "family-shared"); }} catch (_) {{}}\n'
                )
            body = ('window.KAKEIBO_API_BASE_URL = window.location.origin;\nwindow.KAKEIBO_GOOGLE_CLIENT_ID = "%s";\n'
                    'window.KAKEIBO_SUPPORT_URL = "%s";\n%s' % (client_id, support_url, extra)).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if MEMBER_DEMO and path == "/api/auth/me":
            req_id = (self.headers.get("X-Household-ID") or "").strip()
            selected = next((h for h in DEMO_HOUSEHOLDS if h["id"] == req_id), DEMO_HOUSEHOLDS[0])
            return self._json(200, {
                "authenticated": True,
                "user": {"subject": "demo-user", "email": "demo@example.com", "name": "デモユーザー", "picture": "", "status": "active", "is_admin": False},
                "household": {"id": selected["id"], "name": selected["name"], "role": selected["role"]},
                "households": DEMO_HOUSEHOLDS,
            })
        if MEMBER_DEMO and path == "/api/household/invitations/incoming":
            return self._json(200, {"success": True, "invitations": DEMO_INCOMING, "count": len(DEMO_INCOMING)})
        if MEMBER_DEMO and path == "/api/household/members":
            req_id = (self.headers.get("X-Household-ID") or "").strip()
            selected = next((h for h in DEMO_HOUSEHOLDS if h["id"] == req_id), None)
            if not selected:
                return self._json(409, {"detail": {"code": "household_access_revoked", "message": "選択中の家計簿は現在利用できません。"}})
            return self._json(200, {"success": True, "household": selected, "members": DEMO_MEMBERS.get(selected["id"], []), "invitations": []})
        if MEMBER_DEMO and path == "/api/billing/summary":
            return self._json(200, {"success": True, "period": datetime.now().strftime("%Y-%m"), "household": DEMO_HOUSEHOLDS[0], "usage": {}, "costs": {"components_jpy": {}, "estimated_cost_jpy": 0}, "analysis_quota": {"limit": 300, "used": 12, "remaining": 288}, "image_limit": {"default": 300, "household": None}})
        if SLOW and path in ("/api/receipts", "/api/household/settings"):
            time.sleep(2.5)
        if path == "/api/receipts":
            served_hh = (self.headers.get("X-Household-ID") or "").strip() if MEMBER_DEMO else "preview-home"
            if MEMBER_DEMO and served_hh and not any(h["id"] == served_hh for h in DEMO_HOUSEHOLDS):
                return self._json(409, {"detail": {"code": "household_access_revoked", "message": "選択中の家計簿は現在利用できません。"}})
            served_hh = served_hh or (DEMO_HOUSEHOLDS[0]["id"] if MEMBER_DEMO else "preview-home")
            ordered = sorted(RECEIPTS, key=lambda r: r["date"], reverse=True)
            if LEGACY:
                return self._json(200, {"success": True, "receipts": ordered})
            cursor = new_sync_cursor()
            since = parse_sync_cursor(self.headers.get("X-Sync-Since"))
            if since is None:
                sys.stderr.write(f"sync: full, {len(ordered)} receipts\n")
                return self._json(200, {"success": True, "mode": "full", "receipts": ordered, "count": len(ordered),
                                        "cursor": cursor, "household_id": served_hh})
            changed = [r for r in ordered if r["id"] in CHANGED_AT and CHANGED_AT[r["id"]] > since]
            deleted = [rid for rid, at in DELETED_AT.items() if at > since]
            sys.stderr.write(f"sync: delta, {len(changed)} changed, {len(deleted)} deleted\n")
            return self._json(200, {"success": True, "mode": "delta", "receipts": changed, "deleted_ids": deleted,
                                    "count": len(changed), "cursor": cursor, "household_id": served_hh})
        if path == "/api/household/settings":
            if LEGACY:
                return self._json(404, {"detail": "Not Found"})
            return self._json(200, {"success": True, "settings": SETTINGS or DEFAULT_SETTINGS})
        m = re.match(r"^/api/receipts/([^/]+)/image$", path)
        if m:
            r = self._find(m.group(1))
            if not r:
                return self._json(404, {"detail": "レシートが見つかりません。"})
            lines = "".join(f"<text x='24' y='{130 + i * 28}'>{it['name'][:10]} ¥{it['line_total']:,}</text>" for i, it in enumerate(r["items"][:14]))
            svg = RECEIPT_SVG.format(store=r["store"], date=r["date"][:16].replace("T", " "), lines=lines, total=r["total"]).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(svg)))
            self.end_headers()
            self.wfile.write(svg)
            return
        if path.startswith("/api/"):
            return self._json(404, {"detail": "mock: not implemented"})
        return super().do_GET()

    def do_POST(self):
        global SETTINGS, QUOTA_USED
        path = self.path.split("?")[0]
        raw = self._body()
        if MEMBER_DEMO:
            m_acc = re.match(r"^/api/household/invitations/([^/]+)/accept$", path)
            if m_acc:
                inv = next((i for i in DEMO_INCOMING if i["id"] == m_acc.group(1)), None)
                if not inv:
                    return self._json(404, {"detail": "有効な招待が見つかりません。"})
                DEMO_INCOMING.remove(inv)
                new_hh = {"id": inv["household_id"], "name": inv["household_name"], "role": "member", "owner_subject": "taro-1"}
                if not any(h["id"] == new_hh["id"] for h in DEMO_HOUSEHOLDS):
                    DEMO_HOUSEHOLDS.append(new_hh)
                return self._json(200, {"success": True, "household": new_hh})
            m_dec = re.match(r"^/api/household/invitations/([^/]+)/decline$", path)
            if m_dec:
                inv = next((i for i in DEMO_INCOMING if i["id"] == m_dec.group(1)), None)
                if not inv:
                    return self._json(404, {"detail": "有効な招待が見つかりません。"})
                DEMO_INCOMING.remove(inv)
                return self._json(200, {"success": True})
            if path == "/api/household/leave":
                req_id = (self.headers.get("X-Household-ID") or "").strip()
                target = next((h for h in DEMO_HOUSEHOLDS if h["id"] == req_id), None)
                if not target or target["role"] == "owner" or len(DEMO_HOUSEHOLDS) <= 1:
                    return self._json(400, {"detail": "脱退できません。"})
                DEMO_HOUSEHOLDS.remove(target)
                fallback = next((h["id"] for h in DEMO_HOUSEHOLDS if h["role"] == "owner"), DEMO_HOUSEHOLDS[0]["id"])
                return self._json(200, {"success": True, "left_household_id": req_id, "fallback_household_id": fallback})
        if path == "/api/receipts/analyze":
            # 送られてきた画像の枚数と大きさを表示する（送信前の縮小が効いているかの確認用）
            count = max(1, raw.count(b'name="files"'))
            sys.stderr.write(f"analyze: {count} files, {len(raw):,} bytes\n")
            # 本番と同じく、今月の枚数が足りなければ読み取らずに断る。
            if QUOTA_USED + count > QUOTA_LIMIT:
                remaining = max(0, QUOTA_LIMIT - QUOTA_USED)
                detail = (
                    f"今月のAI読み取りは残り{remaining}枚です（上限{QUOTA_LIMIT}枚）。枚数を減らしてもう一度お試しください。"
                    if remaining else
                    f"今月のAI読み取りは上限（{QUOTA_LIMIT}枚）に達しました。翌月1日から再び使えます。手入力での記録は引き続き使えます。"
                )
                return self._json(429, {"detail": detail})
            images = []
            for index in range(count):
                if PARTIAL and index == 1:
                    images.append({"filename": f"r{index}.jpg", "receipts": [], "error": "AI解析サービスに接続できませんでした。"})
                    continue
                # 本番と同じく、写真1枚ごとに別の保存名を付ける（読み取りのたびに同じ名前だと、別の写真が1枚にまとまってしまう）。
                token = uuid.uuid4().hex[:12]
                if MULTI and index == 0:
                    base_img = {"provider": "gcs", "bucket": "mock", "object_name": f"receipts/mock/multi-{token}.jpg",
                                "sha256": f"mock{token}", "size_bytes": 1000}
                    now_iso = datetime.now().replace(second=0, microsecond=0).isoformat()
                    samples = [
                        {"store": "マルエツ 1枚目", "date": now_iso, "total": 546, "confidence": 0.95,
                         "items": [{"name": "卵 10個", "price": 298, "quantity": 1, "category": "食費", "line_total": 298},
                                   {"name": "牛乳 1L", "price": 248, "quantity": 1, "category": "食費", "line_total": 248}],
                         "image_storage": base_img},
                        {"store": "誤読取レシート 2枚目", "date": now_iso, "total": 9999, "confidence": 0.41,
                         "items": [{"name": "謎の品目", "price": 9999, "quantity": 1, "category": "その他", "line_total": 9999}],
                         "image_storage": base_img},
                        {"store": "セブン-イレブン 3枚目", "date": now_iso, "total": 288, "confidence": 0.92,
                         "items": [{"name": "おにぎり 鮭", "price": 168, "quantity": 1, "category": "食費", "line_total": 168},
                                   {"name": "コーヒー R", "price": 120, "quantity": 1, "category": "食費", "line_total": 120}],
                         "image_storage": base_img},
                        {"store": "ウエルシア 4枚目", "date": now_iso, "total": 418, "confidence": 0.96,
                         "items": [{"name": "ティッシュ 5箱", "price": 418, "quantity": 1, "category": "日用品", "line_total": 418}],
                         "image_storage": base_img},
                    ]
                    images.append({"filename": f"r{index}.jpg", "receipts": samples})
                    continue
                sample = {"store": "マルエツ 鹿島田店", "date": datetime.now().replace(second=0, microsecond=0).isoformat(), "total": 1298, "confidence": 0.94,
                          "items": [{"name": "卵 10個", "price": 298, "quantity": 1, "category": "食費", "line_total": 298},
                                    {"name": "牛乳 1L", "price": 248, "quantity": 2, "category": "食費", "line_total": 496},
                                    {"name": "ティッシュ 5箱", "price": 418, "quantity": 1, "category": "日用品", "line_total": 418},
                                    {"name": "バナナ", "price": 86, "quantity": 1, "category": "食費", "line_total": 86}],
                          "image_storage": {"provider": "gcs", "bucket": "mock", "object_name": f"receipts/mock/upload-{token}.jpg",
                                            "sha256": f"mock{token}", "size_bytes": 1000}}
                images.append({"filename": f"r{index}.jpg", "receipts": [sample]})
            receipts = [receipt for image in images for receipt in image["receipts"]]
            if SLOW:
                time.sleep(2)
            # AIを使わずに終わった画像（接続できなかった分）は、今月の枚数に数えない（本番と同じ）。
            QUOTA_USED += sum(1 for image in images if not image.get("error"))
            return self._json(200, {"success": True, "receipts": receipts, "images": images,
                                    "failed_images": sum(1 for image in images if image.get("error")),
                                    "analysis_quota": {"limit": QUOTA_LIMIT, "used": QUOTA_USED,
                                                       "remaining": max(0, QUOTA_LIMIT - QUOTA_USED)}})
        if path == "/api/receipts":
            data = json.loads(raw or b"{}")
            data["id"] = uuid.uuid4().hex[:12]
            data["total"] = sum(int(i.get("line_total") or 0) for i in data.get("items", []))
            if LEGACY:
                for key in ("entry_type", "memo", "recurring_id"):
                    data.pop(key, None)
            RECEIPTS.append(data)
            touch(data["id"])
            return self._json(201, {"success": True, "receipt": data})
        if path == "/api/household/categories/reassign":
            if LEGACY:
                return self._json(404, {"detail": "Not Found"})
            body = json.loads(raw or b"{}")
            src, dst = body["from_name"], body["to_name"]
            settings = json.loads(json.dumps(SETTINGS or DEFAULT_SETTINGS))
            names = [c["name"] for c in settings["categories"]]
            if src not in names:
                return self._json(404, {"detail": f"カテゴリ「{src}」が見つかりません。"})
            if dst in names:
                s = next(c for c in settings["categories"] if c["name"] == src)
                t = next(c for c in settings["categories"] if c["name"] == dst)
                t["budget"] += s["budget"]
                settings["categories"] = [c for c in settings["categories"] if c["name"] != src]
            else:
                for c in settings["categories"]:
                    if c["name"] == src:
                        c["name"] = dst
            for r in settings.get("recurring", []):
                if r["category"] == src:
                    r["category"] = dst
            affected = 0
            for rec in RECEIPTS:
                hit = False
                for it in rec["items"]:
                    if it.get("category") == src:
                        it["category"] = dst
                        hit = True
                affected += hit
                if hit:
                    touch(rec["id"])
            settings.pop("is_default", None)
            SETTINGS = settings
            return self._json(200, {"success": True, "settings": SETTINGS, "affected_receipts": affected})
        return self._json(404, {"detail": "mock: not implemented"})

    def do_PUT(self):
        global SETTINGS
        path = self.path.split("?")[0]
        raw = self._body()
        if path == "/api/household/settings":
            if LEGACY:
                return self._json(404, {"detail": "Not Found"})
            SETTINGS = json.loads(raw or b"{}")
            return self._json(200, {"success": True, "settings": SETTINGS})
        m = re.match(r"^/api/receipts/([^/]+)$", path)
        if m:
            r = self._find(m.group(1))
            if not r:
                return self._json(404, {"detail": "レシートが見つかりません。"})
            data = json.loads(raw or b"{}")
            data["total"] = sum(int(i.get("line_total") or 0) for i in data.get("items", []))
            if not data.get("image_storage") and r.get("image_storage"):
                data["image_storage"] = r["image_storage"]
            r.update(data)
            touch(r["id"])
            return self._json(200, {"success": True, "receipt": r})
        return self._json(404, {"detail": "mock: not implemented"})

    def do_PATCH(self):
        path = self.path.split("?")[0]
        raw = self._body()
        if path == "/api/items/master":
            body = json.loads(raw or b"{}")
            affected = 0
            for rec in RECEIPTS:
                hit = False
                for it in rec["items"]:
                    if it.get("name") == body["old_name"]:
                        it["name"] = body["new_name"]
                        it["category"] = body["category"]
                        hit = True
                affected += hit
                if hit:
                    touch(rec["id"])
            return self._json(200, {"success": True, "affected_receipts": affected})
        return self._json(404, {"detail": "mock: not implemented"})

    def do_DELETE(self):
        path = self.path.split("?")[0]
        m = re.match(r"^/api/receipts/([^/]+)$", path)
        if m:
            r = self._find(m.group(1))
            if r:
                RECEIPTS.remove(r)
                CHANGED_AT.pop(r["id"], None)
                DELETED_AT[r["id"]] = now_utc()
            return self._json(200, {"success": True, "receipt": r, "image_deleted": False})
        return self._json(404, {"detail": "mock: not implemented"})


class PreviewServer(ThreadingHTTPServer):
    # Windowsでは、標準の設定（アドレスの再利用）のままだと、すでに使われているポートでも2つ目が起動できてしまい、
    # ブラウザーが先に動いていた古いほうの確認用サーバーと話し続ける。Windowsのときだけ、このポートを独占して開く。
    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


if __name__ == "__main__":
    try:
        server = PreviewServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        print(f"ポート {PORT} では起動できませんでした。すでに別の確認用サーバーが同じポートで動いている可能性があります。", file=sys.stderr)
        print(f"先に動いているほうを止めるか、別のポート番号を指定してください（例: python tools/preview_server.py frontend {PORT + 1}）。", file=sys.stderr)
        print(f"詳細: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"serving {FRONTEND} on http://localhost:{PORT} receipts={len(RECEIPTS)} legacy={LEGACY} slow={SLOW} partial={PARTIAL}", flush=True)
    server.serve_forever()
