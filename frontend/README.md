# 次世代家計簿 - フロントエンド

AIレシート解析と家族共有クラウドデータに対応した家計簿UIです。

## 実行形態

フロントエンドは静的HTMLとしてCloudflare（Workersの静的ファイル配信）から配信します（旧アドレスのGitHub Pagesは`github-pages-redirect/`を配信し、Cloudflareへ自動転送します）。許可されたGoogleアカウントだけがCloud Run APIを利用でき、レシート・商品情報はFirestore、圧縮済みレシート画像は非公開Cloud Storageへ保存されます。ブラウザ`localStorage`は正本として使用しません。

表示を速くして通信を減らすため、記録・設定・レシート写真の写しを端末のブラウザー内（IndexedDBとCache Storage、`js/local-store.js`）にも置きます。開いたときはまず写しで表示し、サーバーからは「前回から変わった分」だけを受け取ります。写しはログアウト・利用停止・家計簿から外れたときに消します。

## 主な機能

- ホーム: 今月の支出、予算の残りと1日あたりの目安、月末の見込み、カテゴリ別の予算バー、支出のペース、値動きした品目
- 複数画像および1画像内の複数レシートのAI解析。確認画面で元画像と並べて修正
- 手入力（現金・家賃・サブスクなど）と、毎月自動で計上する固定費
- 家計簿ごとの予算・カテゴリ（追加・名前変更・統合・色）を家族で共有
- 履歴: 日ごとの一覧、店名・品名・メモ検索、種類とカテゴリの絞り込み
- 分析: 月ごとのカテゴリ別推移（表でも確認可）、よく行くお店、品目ごとの価格推移と表記ゆれの統合
- ライト・ダーク両対応、スマートフォンは下部タブ、PCは左メニュー
- CSV・JSONの書き出し（CSVは自動計上した固定費も含む）
- ホーム画面に追加できるWebアプリ（Androidの「戻る」でシートを閉じる、アイコン長押しの「記録する」）
- 送信前の画像縮小、複数画像の並行解析と一部失敗時の継続、二重登録の注意
- 2回目以降は、ログインの確認が済むとすぐ端末の写しで表示し、変わった分だけを同期（1か月のAI読み取り枚数の残りが少なくなると知らせる）
- Googleアカウントの許可メール制御と家計簿の招待共有

## 技術スタック

- HTML5 / CSS3 / Vanilla JavaScript
- Chart.js 4.4.3
- Google Identity Services
- FastAPI / Cloud Run
- Firestore / Cloud Storage

## ローカル実行

```bash
cd backend
python -m uvicorn app.main:app --reload --port 8000
```

別ターミナル:

```bash
cd frontend
python -m http.server 5500
# http://localhost:5500
# 設定API（/api/household/settings）がない古いサーバーでも、設定を端末へ保存して動作します。
```

ローカルから実際のFirestoreとCloud Storageを利用する場合はApplication Default Credentialsと対象Google Cloudリソースへの権限が必要です。通常のUI確認では本番Cloud Run APIを使用できます。

## ログインなしで画面を確認する

本番APIに接続せず、サンプルデータで画面だけを確認できます。

```bash
python tools/preview_server.py
# http://localhost:5600
```

指定したポートがすでに使われているときは、起動せずにその旨を表示して終了します。先に動いている確認用サーバーを止めるか、別のポート番号を指定してください（例: `python tools/preview_server.py frontend 5601`）。

`--empty`で記録なしの初回画面、`--legacy`で設定APIも差分同期もない旧サーバー（毎回全件を返す）、`--auth`でログイン画面、`--slow`で通信が遅いときの読み込み表示、`--partial`で複数枚の読み取りの一部失敗、`--quota-low`で今月のAI読み取り枚数が残りわずかのときの表示（残り枚数のお知らせと、上限を超えたときの案内）、`--support`で設定画面の「このアプリを応援する」の表示を確認できます。確認用サーバーも本番と同じ差分同期（`X-Sync-Since`）に対応しています。

ログインした人だけに出る内容は、確認用サーバーでは確認できません（ログインしていない扱いになるため）。設定画面の「利用状況」、管理者向けの「利用申請とアカウント管理」「全家計簿の利用状況と読み取り上限」（上限の変更を含む）は表示されず、「家計簿とメンバー」は「メンバー情報を読み込み中...」のままです。`--quota-low`で見られるのは、読み取り後の残り枚数のお知らせと、上限を超えたときの案内だけです。これらの画面は、実際のAPIにログインした状態で確認してください。

`index.html`のContent Security Policyで、通信先を自サイト・本番Cloud Run・`localhost:8000`・`accounts.google.com`に限定しています。APIの置き場所を変えたら`connect-src`も更新してください。

## デプロイ

Cloudflareへは、`main`へのpush時に`.github/workflows/cloudflare.yml`が自動配信します（GitHubリポジトリに`CLOUDFLARE_API_TOKEN`を設定している場合。未設定時や手動実行時はリポジトリのルートで`npx wrangler deploy`を実行します。設定は`wrangler.jsonc`、応答ヘッダーは`frontend/_headers`）。旧アドレスのGitHub Pagesには`.github/workflows/pages.yml`が`github-pages-redirect/`（自動転送ページ）を配信します。FastAPIはCloud Runで稼働します。サーバーと画面の両方を更新するときは、サーバーを先に更新します。pushの前に、リポジトリのルートでCloud Runを更新してください（`gcloud run deploy kakeibo-api --source backend --region asia-northeast1 --project kakeibo-app-0824`。`--project`を省くとgcloudの既定のプロジェクトへ公開され、本番のサーバーが古いまま残ることがあります）。順番は「Cloud Run → push（`.github/workflows/cloudflare.yml`、未設定時は`npx wrangler deploy`）」です。

```javascript
window.KAKEIBO_API_BASE_URL = "https://<cloud-run-service>.run.app";
window.KAKEIBO_GOOGLE_CLIENT_ID = "<web-oauth-client-id>.apps.googleusercontent.com";
window.KAKEIBO_SUPPORT_URL = ""; // 任意。応援ページ（Stripeの支払いリンクなど）のアドレス
```

`KAKEIBO_SUPPORT_URL`に`https`で始まるアドレスを入れると、設定画面に「このアプリを応援する」が表示されます（空なら表示しません）。

OAuthクライアントIDは公開識別子です。クライアントシークレットとOpenRouter APIキーはフロントへ置かないでください。Cloud Runには認証設定に加え、`FIRESTORE_DATABASE`と`GCS_BUCKET_NAME`を設定します。

詳細は`docs/00_現行実装仕様.md`を参照してください。`firebase.json`はFirebase Hostingへ切り替える場合の代替設定です。