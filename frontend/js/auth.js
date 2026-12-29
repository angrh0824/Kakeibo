(() => {
    'use strict';

    // ログイン状態は端末に残し、次回以降はGoogleの自動ログイン（One Tap / FedCM）で通過させる。
    // GoogleのIDトークンは約1時間で期限が切れるため、期限の少し前に裏で更新する。
    const TOKEN_KEY = 'kakeibo.googleIdToken.v1';
    const USER_KEY = 'kakeibo.googleUser.v2';
    const HOUSEHOLD_KEY = 'kakeibo.activeHousehold.v1';
    const LAST_LOGIN_KEY = 'kakeibo.lastLogin.v1';
    const REFRESH_BEFORE_MS = 5 * 60 * 1000;
    const AUTO_SIGN_IN_WAIT_MS = 4500;
    const clientId = String(window.KAKEIBO_GOOGLE_CLIENT_ID || '').trim();
    const enabled = clientId.length > 0;
    let googleInitialized = false;
    let googleButtonRendered = false;
    let currentUser = null;
    // この画面（タブ）が表示している家計簿。ログインの期限切れでは消さない（ログインし直したときに同じ家計簿へ戻すため）。
    // 消すのは、ログアウトしたときと、利用できなくなったときだけ。
    let shownHouseholdId = '';
    let authViewportFrame = 0;
    let refreshTimer = 0;
    let autoSignInTimer = 0;
    let autoSignInActive = false;
    let revokedRecoveryPromise = null;

    // ===== 端末への保存（使えない環境でも動作は続ける） =====
    function read(key) {
        try {
            return localStorage.getItem(key) || sessionStorage.getItem(key) || '';
        } catch (_) {
            return '';
        }
    }

    function write(key, value) {
        try {
            localStorage.setItem(key, value);
            sessionStorage.removeItem(key);
        } catch (_) {
            try { sessionStorage.setItem(key, value); } catch (__) { /* 保存できなくても今回の表示は続ける */ }
        }
    }

    function remove(key) {
        try { localStorage.removeItem(key); } catch (_) { /* noop */ }
        try { sessionStorage.removeItem(key); } catch (_) { /* noop */ }
    }

    function getApiBaseUrl() {
        const configuredBase = String(window.KAKEIBO_API_BASE_URL || '').trim();
        const isLocalHost = ['localhost', '127.0.0.1'].includes(window.location.hostname);
        const isHttpOrigin = /^https?:$/.test(window.location.protocol);
        const fallback = isHttpOrigin && !isLocalHost ? window.location.origin : 'http://localhost:8000';
        return String(configuredBase || fallback).replace(/\/+$/, '');
    }

    function decodePayload(token) {
        try {
            const base64 = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
            const padded = base64.padEnd(Math.ceil(base64.length / 4) * 4, '=');
            return JSON.parse(decodeURIComponent(Array.from(atob(padded), char => `%${char.charCodeAt(0).toString(16).padStart(2, '0')}`).join('')));
        } catch (_) {
            return null;
        }
    }

    function tokenExpiresAt(token) {
        const payload = token ? decodePayload(token) : null;
        return payload && payload.exp ? payload.exp * 1000 : 0;
    }

    function getToken() {
        const token = read(TOKEN_KEY);
        if (!token || tokenExpiresAt(token) <= Date.now() + 30000) {
            if (token) remove(TOKEN_KEY);
            return '';
        }
        return token;
    }

    function lastLogin() {
        try {
            const value = JSON.parse(read(LAST_LOGIN_KEY) || 'null');
            return value && value.email ? value : null;
        } catch (_) {
            return null;
        }
    }

    // 通信の宛先にする家計簿。この画面（タブ）が表示している家計簿を使う。
    // 端末に覚えさせた「前回選んだ家計簿」は同じブラウザーのすべてのタブで共有されるので、それを宛先にすると、
    // 別のタブで家計簿を切り替えたときに、この画面の記録が切り替え先の家計簿へ保存されてしまう。
    // 覚えさせた家計簿を使うのは、ログインの確認が済む前（開いた直後）と、ログアウトや利用停止のあとだけ。
    // ログインの期限が切れただけのときは、表示していた家計簿のまま（ログインし直すと同じ家計簿に戻る）。
    function getHouseholdId() {
        const shown = String(currentUser?.household?.id || shownHouseholdId || '').trim();
        if (shown) return shown;
        try {
            return String(localStorage.getItem(HOUSEHOLD_KEY) || '').trim();
        } catch (_) {
            return '';
        }
    }

    // 次に開いたときに表示する家計簿として、端末に覚えさせる。
    function rememberHousehold(user) {
        try {
            if (user?.household?.id) localStorage.setItem(HOUSEHOLD_KEY, user.household.id);
        } catch (_) { /* noop */ }
    }

    function normalizeDetail(detail, fallback) {
        if (typeof detail === 'string' && detail) return detail;
        if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
        return fallback;
    }

    function setSidebarUser(user) {
        const name = document.getElementById('signed-in-user-name');
        const email = document.getElementById('signed-in-user-email');
        const avatar = document.getElementById('signed-in-user-avatar');
        const household = document.getElementById('active-household-name');
        const signOut = document.getElementById('btn-sign-out');
        if (name) name.textContent = user?.name || 'ユーザー';
        if (email) email.textContent = user?.email || '';
        if (household) household.textContent = user?.household?.name || '家計簿を選択';
        if (avatar) {
            avatar.textContent = (user?.name || user?.email || '家').trim().charAt(0).toUpperCase();
            if (user?.picture) {
                avatar.style.backgroundImage = `url("${String(user.picture).replace(/["\\]/g, '')}")`;
                avatar.classList.add('has-image');
            } else {
                avatar.style.backgroundImage = '';
                avatar.classList.remove('has-image');
            }
        }
        if (signOut) signOut.hidden = !enabled || !user;
    }

    function setError(message = '') {
        const error = document.getElementById('auth-error');
        if (!error) return;
        error.textContent = message;
        error.hidden = !message;
    }

    // 自動ログインを試している間の表示。失敗したらボタンでのログインに切り替える。
    function setAutoStatus(message = '') {
        const status = document.getElementById('auth-auto-status');
        const card = document.querySelector('.auth-card');
        if (status) {
            status.textContent = message;
            status.hidden = !message;
        }
        card?.classList.toggle('is-auto-signing-in', Boolean(message));
    }

    function syncAuthViewport() {
        const gate = document.getElementById('auth-gate');
        const viewport = window.visualViewport;
        if (!gate || !viewport) return;
        const width = Math.max(1, Math.round(viewport.width));
        const height = Math.max(1, Math.round(viewport.height));
        if (!Number.isFinite(width) || !Number.isFinite(height)) return;
        gate.style.setProperty('--auth-viewport-left', `${Math.round(viewport.offsetLeft || 0)}px`);
        gate.style.setProperty('--auth-viewport-top', `${Math.round(viewport.offsetTop || 0)}px`);
        gate.style.setProperty('--auth-viewport-width', `${width}px`);
        gate.style.setProperty('--auth-viewport-height', `${height}px`);
        gate.classList.add('auth-visual-viewport');
    }

    function requestAuthViewportSync() {
        if (authViewportFrame) return;
        authViewportFrame = window.requestAnimationFrame(() => {
            authViewportFrame = 0;
            syncAuthViewport();
        });
    }

    function initializeAuthViewport() {
        syncAuthViewport();
        window.addEventListener('resize', requestAuthViewportSync, { passive: true });
        window.addEventListener('orientationchange', requestAuthViewportSync, { passive: true });
        window.visualViewport?.addEventListener('resize', requestAuthViewportSync, { passive: true });
        window.visualViewport?.addEventListener('scroll', requestAuthViewportSync, { passive: true });
    }

    // 最初の確認中の印（auth-pending）は、描画前に boot.js が <html> に付ける。
    function clearPending() {
        document.documentElement.classList.remove('auth-pending');
        document.body.classList.remove('auth-pending');
    }

    function showGate(message = '') {
        clearPending();
        document.body.classList.add('auth-required');
        document.body.classList.remove('authenticated');
        const gate = document.getElementById('auth-gate');
        if (gate) gate.setAttribute('aria-hidden', 'false');
        requestAuthViewportSync();
        setError(message);
        renderGoogleButton();
    }

    function hideGate(user) {
        clearPending();
        document.body.classList.remove('auth-required');
        document.body.classList.add('authenticated');
        const gate = document.getElementById('auth-gate');
        if (gate) gate.setAttribute('aria-hidden', 'true');
        setSidebarUser(user);
        setError('');
        setAutoStatus('');
    }

    // サーバーが「このアカウントでは利用できない」（403）と答えたときに知らせる。
    // 受け取った側（app.js）が、この端末に残した家計簿の記録を消す。
    function notifyAccessLost() {
        shownHouseholdId = '';
        window.dispatchEvent(new CustomEvent('kakeibo:access-lost'));
    }

    function clearSession() {
        remove(TOKEN_KEY);
        remove(USER_KEY);
        window.clearTimeout(refreshTimer);
        currentUser = null;
        setSidebarUser(null);
    }

    function applyAuthPayload(payload) {
        const user = {
            ...(payload.user || {}),
            household: payload.household || null,
            households: Array.isArray(payload.households) ? payload.households : [],
        };
        currentUser = user;
        shownHouseholdId = String(user.household?.id || '');
        write(USER_KEY, JSON.stringify(user));
        if (user.email) write(LAST_LOGIN_KEY, JSON.stringify({ email: user.email, at: Date.now() }));
        return user;
    }

    async function validateToken(token, householdId = getHouseholdId()) {
        const headers = { Authorization: `Bearer ${token}` };
        if (householdId) headers['X-Household-ID'] = householdId;
        const response = await fetch(`${getApiBaseUrl()}/api/auth/me`, { headers });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || !payload.authenticated || !payload.user) {
            const error = new Error(normalizeDetail(payload.detail, 'このGoogleアカウントではログインできません。'));
            error.status = response.status;
            throw error;
        }
        return applyAuthPayload(payload);
    }

    // 期限の5分前に、画面を止めずに新しいトークンを受け取る。
    function scheduleRefresh(token) {
        window.clearTimeout(refreshTimer);
        const wait = tokenExpiresAt(token) - Date.now() - REFRESH_BEFORE_MS;
        refreshTimer = window.setTimeout(silentRefresh, Math.max(10000, wait));
    }

    async function silentRefresh() {
        if (!enabled || !currentUser) return;
        try {
            const googleIdentity = await waitForGoogleIdentity();
            initializeGoogle(googleIdentity);
            googleIdentity.prompt();
        } catch (error) {
            console.warn('ログインの自動更新を開始できませんでした。', error);
        }
    }

    async function handleCredentialResponse(response) {
        const token = String(response?.credential || '');
        window.clearTimeout(autoSignInTimer);
        autoSignInActive = false;
        if (!token) {
            setAutoStatus('');
            showGate('Googleから認証情報を受け取れませんでした。');
            return;
        }
        const previousSubject = currentUser?.subject || '';
        if (!document.body.classList.contains('authenticated')) setError('ログインと利用権限を確認しています…');
        try {
            const user = await validateToken(token);
            write(TOKEN_KEY, token);
            scheduleRefresh(token);
            const refreshedSameUser = previousSubject && previousSubject === user.subject && document.body.classList.contains('authenticated');
            // 裏での更新では、覚えさせた家計簿を書き換えない（別のタブで最後に選んだ家計簿を、次に開いたときに表示する）。
            if (!refreshedSameUser) rememberHousehold(user);
            hideGate(user);
            // 裏での更新なら画面はそのまま（離れていた間の変更だけ読み込む）。初回ログインやアカウント変更のときは読み込み直す。
            window.dispatchEvent(new CustomEvent(refreshedSameUser ? 'kakeibo:token-refreshed' : 'kakeibo:authenticated', { detail: user }));
        } catch (error) {
            if (error?.status === 403) notifyAccessLost();
            clearSession();
            setAutoStatus('');
            showGate(error instanceof Error ? error.message : 'ログインを確認できませんでした。');
        }
    }

    function waitForGoogleIdentity() {
        return new Promise((resolve, reject) => {
            if (window.google?.accounts?.id) {
                resolve(window.google.accounts.id);
                return;
            }
            let attempts = 0;
            const timer = window.setInterval(() => {
                attempts += 1;
                if (window.google?.accounts?.id) {
                    window.clearInterval(timer);
                    resolve(window.google.accounts.id);
                } else if (attempts >= 100) {
                    window.clearInterval(timer);
                    reject(new Error('Googleログインを読み込めませんでした。通信状態をご確認ください。'));
                }
            }, 100);
        });
    }

    function initializeGoogle(googleIdentity) {
        if (googleInitialized) return;
        const hint = lastLogin()?.email;
        googleIdentity.initialize({
            client_id: clientId,
            callback: handleCredentialResponse,
            // 前回と同じアカウントなら、確認なしでそのまま通過させる。
            auto_select: true,
            cancel_on_tap_outside: false,
            use_fedcm_for_prompt: true,
            itp_support: true,
            context: 'signin',
            ...(hint ? { login_hint: hint } : {}),
        });
        googleInitialized = true;
    }

    function googleButtonWidth(container) {
        const visualWidth = Math.floor(
            window.visualViewport?.width
            || document.documentElement.clientWidth
            || window.innerWidth
            || 320
        );
        const containerWidth = Math.floor(
            container.getBoundingClientRect().width
            || container.clientWidth
            || visualWidth - 40
        );
        return Math.min(320, Math.max(200, Math.min(containerWidth, visualWidth - 40)));
    }

    async function renderGoogleButton() {
        if (!enabled || googleButtonRendered) return;
        const container = document.getElementById('google-signin-button');
        if (!container) return;
        try {
            const googleIdentity = await waitForGoogleIdentity();
            initializeGoogle(googleIdentity);
            // 幅を測る前にレイアウトを待つ。描画が止まっている環境でも固まらないよう短い時間で打ち切る。
            await Promise.race([
                new Promise(resolve => window.requestAnimationFrame(resolve)),
                new Promise(resolve => window.setTimeout(resolve, 150))
            ]);
            googleIdentity.renderButton(container, {
                type: 'standard', theme: 'filled_black', size: 'large', shape: 'pill', text: 'signin_with',
                width: googleButtonWidth(container),
                locale: 'ja',
            });
            googleButtonRendered = true;
        } catch (error) {
            setError(error instanceof Error ? error.message : 'Googleログインを読み込めませんでした。');
        }
    }

    // 端末のGoogleアカウントで自動ログインを試す。前回ログインした人は確認なしで通過し、
    // 初めての人や確認が必要な場合は「○○として続行」の1タップ表示か、ボタンでのログインになる。
    async function tryAutoSignIn() {
        if (!enabled || autoSignInActive) return;
        autoSignInActive = true;
        const previous = lastLogin();
        if (previous) setAutoStatus(`${previous.email} でログインしています…`);
        window.clearTimeout(autoSignInTimer);
        autoSignInTimer = window.setTimeout(() => {
            autoSignInActive = false;
            setAutoStatus('');
        }, AUTO_SIGN_IN_WAIT_MS);
        try {
            const googleIdentity = await waitForGoogleIdentity();
            initializeGoogle(googleIdentity);
            // FedCMでは「表示されなかった」「スキップされた」の通知は廃止予定のため使わない。
            // 閉じられた通知か、待ち時間の打ち切りでボタンでのログインに切り替える。
            googleIdentity.prompt(notification => {
                const dismissed = notification?.isDismissedMoment?.() && notification?.getDismissedReason?.() !== 'credential_returned';
                if (dismissed && !document.body.classList.contains('authenticated')) {
                    window.clearTimeout(autoSignInTimer);
                    autoSignInActive = false;
                    setAutoStatus('');
                }
            });
        } catch (error) {
            window.clearTimeout(autoSignInTimer);
            autoSignInActive = false;
            setAutoStatus('');
            setError(error instanceof Error ? error.message : 'Googleログインを読み込めませんでした。');
        }
    }

    async function selectHousehold(householdId) {
        const token = getToken();
        if (!token) throw new Error('もう一度ログインしてください。');
        const user = await validateToken(token, String(householdId || ''));
        rememberHousehold(user);
        hideGate(user);
        window.dispatchEvent(new CustomEvent('kakeibo:household-changed', { detail: user }));
        return user;
    }

    // 選んでいた家計簿から外された（409 household_access_revoked）とき、その家計簿の端末キャッシュを消し、
    // 利用できる別の家計簿へ安全に切り替える（失敗した書き込みが別家計簿へ入らないようにする）。
    async function recoverRevokedHousehold(revokedId = '') {
        if (revokedRecoveryPromise) return revokedRecoveryPromise;
        revokedRecoveryPromise = (async () => {
            const targetId = String(revokedId || getHouseholdId() || '').trim();
            if (typeof window.discardPendingDeviceSave === 'function') window.discardPendingDeviceSave();
            if (targetId) {
                window.KakeiboLocalStore?.remove?.(targetId);
                try {
                    if (localStorage.getItem(HOUSEHOLD_KEY) === targetId) localStorage.removeItem(HOUSEHOLD_KEY);
                } catch (_) { /* noop */ }
            }
            shownHouseholdId = '';
            const token = getToken();
            if (!token) {
                window.KakeiboAuth?.handleUnauthorized?.();
                return;
            }
            try {
                const user = await validateToken(token, '');
                rememberHousehold(user);
                hideGate(user);
                window.dispatchEvent(new CustomEvent('kakeibo:household-changed', { detail: user }));
                window.showToast?.(`選んでいた家計簿を利用できなくなったため、「${user.household?.name || '別の家計簿'}」に切り替えました`, 'alert');
            } catch (error) {
                if (error?.status === 403) notifyAccessLost();
                clearSession();
                showGate(error instanceof Error ? error.message : 'このGoogleアカウントでは利用できません。');
            }
        })().finally(() => {
            revokedRecoveryPromise = null;
        });
        return revokedRecoveryPromise;
    }

    // アプリに戻ってきたとき、期限が近ければ先に更新しておく。
    function refreshIfNeeded() {
        if (!enabled || document.hidden || !currentUser) return;
        const token = read(TOKEN_KEY);
        if (!token || tokenExpiresAt(token) - Date.now() < REFRESH_BEFORE_MS) silentRefresh();
    }

    // 保存済みのログインで入れるか確かめる。通信できないときは、つながりしだい自動でやり直す。
    async function resumeSession() {
        const token = getToken();
        if (!token) {
            showGate();
            tryAutoSignIn();
            return;
        }
        try {
            const user = await validateToken(token);
            rememberHousehold(user);
            scheduleRefresh(token);
            hideGate(user);
            window.dispatchEvent(new CustomEvent('kakeibo:authenticated', { detail: user }));
        } catch (error) {
            if (!error?.status) {
                // 電波が弱いだけならログイン状態は消さず、つながったら自動でもう一度試す。
                showGate('通信できませんでした。電波が戻ると自動でもう一度試します。');
                window.addEventListener('online', () => {
                    if (!document.body.classList.contains('authenticated')) resumeSession();
                }, { once: true });
                return;
            }
            if (error.status === 403) notifyAccessLost();
            clearSession();
            showGate(error.status === 401 ? '' : (error instanceof Error ? error.message : 'ログインの有効期限が切れました。'));
            if (error.status === 401) tryAutoSignIn();
        }
    }

    async function initialize() {
        initializeAuthViewport();
        document.getElementById('btn-sign-out')?.addEventListener('click', () => {
            clearSession();
            shownHouseholdId = '';
            remove(LAST_LOGIN_KEY);
            // ログアウトした直後に自動でまたログインしないようにする。
            window.google?.accounts?.id?.disableAutoSelect();
            window.dispatchEvent(new CustomEvent('kakeibo:signed-out'));
            showGate('ログアウトしました。');
        });
        // 同じブラウザーの別のタブ（画面）で、ログアウトをはさまずに別のアカウントでログインしたら、この画面はログアウトする。
        // そうしないと、この画面には前の人の記録が出たまま、次に保存した記録が次の人のログインで送られ、次の人の家計簿に入ってしまう。
        // 「前回ログインした人」の控えのメールアドレスが、この画面の人と違うものに変わったことを合図にする
        // （同じ人のログインの更新では時刻だけが変わるので、何もしない）。
        window.addEventListener('storage', event => {
            if (!currentUser || event.key !== LAST_LOGIN_KEY || !event.newValue) return;
            let email = '';
            try { email = String(JSON.parse(event.newValue)?.email || ''); } catch (_) { /* 読めない控えは無視する */ }
            const mine = String(currentUser.email || '');
            if (!email || !mine || email.trim().toLowerCase() === mine.trim().toLowerCase()) return;
            // 端末に保存してあるログイン情報には触れない（いまログインしている次の人のもの）。
            window.clearTimeout(refreshTimer);
            setSidebarUser(null);
            currentUser = null;
            // ログアウトと同じく、この画面が表示していた家計簿も忘れる（次のログインは「次に開いたときに表示する家計簿」から始める）。
            shownHouseholdId = '';
            window.dispatchEvent(new CustomEvent('kakeibo:signed-out', { detail: { otherAccount: true } }));
            showGate('別の画面で別のアカウントに切り替えたため、この画面はログアウトしました。もう一度ログインしてください。');
        });
        // 同じブラウザーの別のタブ（画面）でログアウトしたら、この画面もログアウトする。
        // そうしないと、この画面に記録が出たままになり、消したはずの端末の記録をこの画面が書き戻してしまう。
        // 「前回ログインした人」の控えを消すのはログアウトのときだけなので、それを合図にする
        // （ログインの期限切れでは消えないので、期限切れをログアウトと取り違えない）。
        const signOutThisTab = (message = '別の画面でログアウトしたため、この画面もログアウトしました。') => {
            // 端末に保存してあるログイン情報には触れない（ログアウトした側が、もう消している。この画面が眠っていて
            // 知らせが遅れて届き、その間に次の人がログインしていた場合に、その人のログイン情報を消さないため）。
            window.clearTimeout(refreshTimer);
            currentUser = null;
            shownHouseholdId = '';
            setSidebarUser(null);
            window.dispatchEvent(new CustomEvent('kakeibo:signed-out'));
            showGate(message);
        };
        window.addEventListener('storage', event => {
            if (!currentUser) return;
            if (event.key !== LAST_LOGIN_KEY || event.newValue !== null || event.oldValue === null) return;
            signOutThisTab();
        });
        // 「戻る」で前の表示がそのまま戻ってきたとき（ブラウザーが画面を丸ごと取っておく仕組み）は、
        // 取っておかれていた間のログアウトの合図がこの画面に届いていない。戻ってきた時点で控えを確かめ、
        // 消えている（ログアウト済み）か、別の人に替わっていたら、この画面もログアウトする。
        window.addEventListener('pageshow', event => {
            if (!event.persisted || !currentUser?.email) return;
            const stored = lastLogin()?.email;
            if (stored === currentUser.email) return;
            signOutThisTab(stored ? '別の画面で別のアカウントに切り替えたため、この画面はログアウトしました。もう一度ログインしてください。' : undefined);
        });
        document.addEventListener('visibilitychange', refreshIfNeeded);
        window.addEventListener('focus', refreshIfNeeded);
        window.addEventListener('kakeibo:household-revoked', event => {
            recoverRevokedHousehold(event?.detail?.householdId || '');
        });
        if (!enabled) {
            clearPending();
            document.body.classList.remove('auth-required');
            setSidebarUser(null);
            return;
        }
        await resumeSession();
    }

    window.KakeiboAuth = {
        enabled,
        getToken,
        getUser: () => currentUser,
        // ログインの確認が終わる前でも、保存してあるログイン情報から利用者を特定する
        // （この端末に保存した記録の持ち主と照らし合わせるために使う）。
        getSubject() {
            if (currentUser?.subject) return String(currentUser.subject);
            const payload = decodePayload(getToken());
            return payload && payload.sub ? String(payload.sub) : '';
        },
        getHouseholdId,
        selectHousehold,
        getAuthorizationHeaders() {
            const token = getToken();
            if (!token) return {};
            const headers = { Authorization: `Bearer ${token}` };
            const householdId = getHouseholdId();
            if (householdId) headers['X-Household-ID'] = householdId;
            return headers;
        },
        handleUnauthorized(message = 'ログインの有効期限が切れました。もう一度ログインしてください。', status = 0) {
            const expired = !getToken();
            if (!expired && status === 403) notifyAccessLost();
            clearSession();
            // 期限切れなら、まず自動ログインで静かに戻す。権限がない場合は理由を表示する。
            showGate(expired ? '' : normalizeDetail(message, 'このGoogleアカウントでは利用できません。'));
            if (expired) tryAutoSignIn();
        }
    };

    document.addEventListener('DOMContentLoaded', initialize);
})();
