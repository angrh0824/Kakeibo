// 画面を描く前に実行する初期設定。
// セキュリティ設定（CSP）でページ内に直接書いたスクリプトを禁止しているため、別ファイルにしている。
(() => {
    'use strict';

    if (window.location.hostname === 'angrh0824.github.io') {
        window.location.replace('https://kakeibo.er2-0.workers.dev/' + window.location.search + window.location.hash);
        return;
    }

    // テーマは端末ごとの表示設定。描画前に反映してちらつきを防ぐ。
    try {
        const theme = localStorage.getItem('kakeibo.theme.v1');
        if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;
    } catch (_) { /* 保存領域が使えない環境では端末設定に従う */ }

    // ログインが必要な設定なら、確認が終わるまでアプリ画面を隠す（auth.js が外す）。
    if (window.KAKEIBO_GOOGLE_CLIENT_ID) document.documentElement.classList.add('auth-pending');
})();
