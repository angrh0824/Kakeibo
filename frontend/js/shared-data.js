(() => {
    'use strict';

    function getBaseUrl() {
        const configured = String(window.KAKEIBO_API_BASE_URL || '').trim();
        const isLocalHost = ['localhost', '127.0.0.1'].includes(window.location.hostname);
        const isHttpOrigin = /^https?:$/.test(window.location.protocol);
        const fallback = isHttpOrigin && !isLocalHost ? window.location.origin : 'http://localhost:8000';
        return String(configured || fallback).replace(/\/+$/, '');
    }

    // サーバーの入力チェック（422）の結果を、どの項目を直せばよいか分かる日本語にする。
    const FIELD_LABELS = {
        name: '品名', store: '店名', date: '日付', price: '単価', quantity: '数量', category: 'カテゴリ',
        line_total: '金額', items: '品目', memo: 'メモ', email: 'メールアドレス', amount: '金額',
        categories: 'カテゴリ', recurring: '固定費', monthly_budget: '月の予算', budget: '予算'
    };

    function validationMessage(detail) {
        const first = detail.find(entry => entry && typeof entry === 'object') || {};
        const raw = String(first.msg || '').replace(/^Value error,\s*/, '');
        if (/[ぁ-んァ-ヶ一-龠]/.test(raw)) return raw;
        const loc = (Array.isArray(first.loc) ? first.loc : []).filter(part => part !== 'body');
        const field = [...loc].reverse().find(part => typeof part === 'string');
        const row = loc[0] === 'items' && typeof loc[1] === 'number' ? `（${loc[1] + 1}行目）` : '';
        const label = `${FIELD_LABELS[field] || '入力内容'}${row}`;
        const type = String(first.type || '');
        if (type === 'missing' || type.includes('too_short')) return `${label}を入力してください。`;
        if (type.includes('too_long')) return `${label}が長すぎます。`;
        if (type.includes('greater_than')) return `${label}は0以上にしてください。`;
        if (type.includes('less_than')) return `${label}が大きすぎます。`;
        return `${label}の形式が正しくありません。`;
    }

    function detailMessage(detail, fallback) {
        if (typeof detail === 'string' && detail) return detail;
        if (Array.isArray(detail) && detail.length) return validationMessage(detail);
        if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
        return fallback;
    }

    // 本文のないエラー（Cloud Runの上限超過やタイムアウトなど）向けの説明。
    function statusMessage(status) {
        if (status === 413) return '送るデータが大きすぎます。画像の枚数を減らしてもう一度お試しください。';
        if (status === 429) return '利用が集中しています。少し待ってからもう一度お試しください。';
        if (status === 502 || status === 503 || status === 504) return 'サーバーが混み合っているか、一時的に止まっています。少し待ってからもう一度お試しください。';
        if (status >= 500) return 'サーバーでエラーが起きました。少し待ってからもう一度お試しください。';
        return `通信エラーが発生しました（${status}）。`;
    }

    function makeUrl(path) {
        const normalized = String(path || '').startsWith('/') ? path : `/${path}`;
        return `${getBaseUrl()}/api${normalized}`;
    }

    async function request(path, options = {}) {
        const headers = new Headers(options.headers || {});
        const authHeaders = window.KakeiboAuth?.getAuthorizationHeaders?.() || {};
        Object.entries(authHeaders).forEach(([name, value]) => headers.set(name, value));

        if (window.KakeiboAuth?.enabled && !headers.has('Authorization')) {
            window.KakeiboAuth.handleUnauthorized();
            throw new Error('Googleログインが必要です。');
        }
        if (options.body && !(options.body instanceof FormData) && !(options.body instanceof Blob) && !headers.has('Content-Type')) {
            headers.set('Content-Type', 'application/json');
        }

        let response;
        try {
            response = await fetch(makeUrl(path), { ...options, headers });
        } catch (error) {
            if (error?.name === 'AbortError') throw error;
            throw new Error(navigator.onLine === false
                ? 'インターネットに接続されていません。電波の良い場所でもう一度お試しください。'
                : 'サーバーに接続できませんでした。少し待ってからもう一度お試しください。');
        }
        if (response.status === 401 || response.status === 403) {
            const payload = await response.clone().json().catch(() => ({}));
            const code = payload?.detail && typeof payload.detail === 'object' ? String(payload.detail.code || '') : '';
            const roleOnlyError = response.status === 403 && (code === 'owner_required' || code === 'admin_required');
            if (!roleOnlyError) {
                window.KakeiboAuth?.handleUnauthorized?.(detailMessage(payload.detail, 'このGoogleアカウントでは利用できません。'), response.status);
            }
        } else if (response.status === 409) {
            const payload = await response.clone().json().catch(() => ({}));
            const code = payload?.detail && typeof payload.detail === 'object' ? String(payload.detail.code || '') : '';
            if (code === 'household_access_revoked') {
                window.dispatchEvent(new CustomEvent('kakeibo:household-revoked', {
                    detail: {
                        householdId: window.KakeiboAuth?.getHouseholdId?.() || '',
                        message: detailMessage(payload.detail, '選択中の家計簿は現在利用できません。')
                    }
                }));
            }
        }
        return response;
    }

    async function requestJson(path, options = {}) {
        const response = await request(path, options);
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
            const error = new Error(detailMessage(payload.detail, statusMessage(response.status)));
            error.status = response.status;
            throw error;
        }
        return payload;
    }

    window.KakeiboShared = { getBaseUrl, makeUrl, request, requestJson, detailMessage, statusMessage };
})();
