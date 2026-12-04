(() => {
    'use strict';

    // 利用状況（AI読み取りの枚数と、運営にかかる費用の目安）の表示。利用料の請求や精算は行わない。

    // 設定画面は描き直すたびに読み込みを頼まれる。この時間内に読んだものは読み直さない。
    const SETTINGS_FRESH_MS = 60000;
    let initialized = false;
    let ownerLoadedAt = 0;
    let adminLoadedAt = 0;
    // だれの・どの家計簿の内容を読み込んだか。変わっていたら、時間内でも読み直す。
    let ownerLoadedFor = '';
    let adminLoadedFor = '';
    // 読み込みの通し番号。返事が届いたときに番号が進んでいたら、その返事は古いので使わない
    // （家計簿の切り替えやログアウトのあとに、前の内容が表示されるのを防ぐ）。
    let ownerRequest = 0;
    let adminRequest = 0;
    // ログアウトした・利用できなくなったあとは、次にログインするまで何も読み込まない
    // （利用できなくなった直後は、ログイン中の情報がまだ残ったまま設定画面が描き直される）。
    let sessionEnded = false;
    // 全家計簿の一覧で入力欄を選んでいる間に届いた内容。欄から離れたときに反映する。
    let pendingAdminPayload = null;
    // 対象月の欄が「今月」を追いかけているか。利用者が別の月を選んだ欄は、その月のままにする
    // （今月を選び直すと、また追いかける）。
    let ownerFollowsMonth = true;
    let adminFollowsMonth = true;
    // 全家計簿の一覧の中を、マウスや指で押している途中かどうか。
    let adminListPressed = false;

    const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[char]));

    // 「今月」は日本時間で決める。サーバーが読み取り枚数を数える月と同じにするため
    // （端末の時間帯が日本でないと、月の変わり目に前の月や次の月を「今月」として表示してしまう）。
    function currentMonth() {
        const now = new Date(Date.now() + 9 * 60 * 60 * 1000);
        return `${now.getUTCFullYear()}-${String(now.getUTCMonth() + 1).padStart(2, '0')}`;
    }

    function yen(value, detailed = false) {
        const amount = Number(value) || 0;
        const decimals = detailed && Math.abs(amount) < 100 ? 2 : 0;
        return new Intl.NumberFormat('ja-JP', {
            style: 'currency', currency: 'JPY',
            minimumFractionDigits: decimals, maximumFractionDigits: decimals,
        }).format(amount);
    }

    function bytes(value) {
        const size = Math.max(0, Number(value) || 0);
        if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
        return `${(size / 1024 / 1024).toFixed(1)} MB`;
    }

    function count(value) {
        return Math.max(0, Math.round(Number(value) || 0)).toLocaleString('ja-JP');
    }

    function text(id, value) {
        const element = document.getElementById(id);
        if (element) element.textContent = value;
    }

    function notify(message, icon = '✓') {
        if (typeof window.showToast === 'function') window.showToast(message, icon);
    }

    function currentUser() {
        return window.KakeiboAuth?.getUser?.() || null;
    }

    // 「だれが・どの家計簿を・どの権限で」見ているか。家計簿ごとの利用状況は、これが変わったら読み直す。
    function viewerKey() {
        const user = currentUser();
        return user ? `${user.subject || user.email || ''}:${user.household?.id || ''}:${user.household?.role || ''}` : '';
    }

    // 全家計簿の一覧は、家計簿を切り替えても変わらない。見ている人（と、管理者かどうか）だけで決まる。
    function adminKey() {
        const user = currentUser();
        return user ? `${user.subject || user.email || ''}:${user.is_admin ? 'admin' : ''}` : '';
    }

    function settingsPageOpen() {
        return Boolean(document.getElementById('page-settings')?.classList.contains('active'));
    }

    // その月にAIで読み取った枚数。上限のある家計簿では上限の判定に使う数、上限のない家計簿では解析の記録から数える。
    function imagesRead(summary) {
        const quota = summary?.analysis_quota;
        if (quota && Number(quota.limit) > 0) return Math.max(0, Number(quota.used) || 0);
        return Math.max(0, Number(summary?.usage?.images) || 0);
    }

    function quotaLimit(summary) {
        return Math.max(0, Number(summary?.analysis_quota?.limit) || 0);
    }

    // 上限に対する状態。過去の月は記録として見せるだけなので、色を付けない。
    function quotaStatus(summary, thisMonth) {
        const limit = quotaLimit(summary);
        if (!limit || !thisMonth) return 'ok';
        const used = imagesRead(summary);
        if (used >= limit) return 'blocked';
        return used / limit >= 0.8 ? 'warning' : 'ok';
    }

    // ===== 家計簿のオーナー向け: この家計簿の利用状況 =====
    function renderOwner(payload) {
        const card = document.getElementById('household-billing-card');
        if (!card) return;
        const costs = payload.costs || {};
        const components = costs.components_jpy || {};
        const usage = payload.usage || {};
        const thisMonth = (payload.period || currentMonth()) === currentMonth();
        const limit = quotaLimit(payload);
        const used = imagesRead(payload);
        const status = quotaStatus(payload, thisMonth);

        text('billing-images-read', `${count(used)}枚`);
        text('billing-base-cost', yen(costs.estimated_cost_jpy, true));
        text('billing-cost-ai', yen(components.ai, true));
        text('billing-cost-run', yen(components.cloud_run, true));
        text('billing-cost-firestore', yen(components.firestore, true));
        text('billing-cost-storage', yen(components.storage, true));
        text('billing-estimate-note', payload.estimate_note || '費用は概算です。');

        const panel = document.getElementById('billing-limit-panel');
        if (panel) panel.hidden = !limit;
        if (limit) {
            text('billing-limit-label', `1か月の上限 ${count(limit)}枚`);
            text('billing-limit-remaining', thisMonth ? `残り ${count(limit - used)}枚` : '');
            const progress = document.getElementById('billing-limit-progress');
            if (progress) progress.style.width = `${Math.min(100, used / limit * 100)}%`;
            text('billing-limit-message', !thisMonth
                ? 'この月に読み取った枚数です（上限は現在の設定）。'
                : status === 'blocked'
                    ? '今月のAI読み取りは上限に達しました。翌月1日から再び使えます。手入力での記録は引き続き使えます。'
                    : status === 'warning'
                        ? '今月のAI読み取りは、残りが少なくなっています。翌月1日に元に戻ります。'
                        : '家計簿のメンバー全員の合計です。翌月1日に元に戻ります。');
        }

        const chips = document.getElementById('billing-usage-chips');
        if (chips) chips.innerHTML = [
            `${count(usage.ai_requests)}回のAI解析`,
            `${count(usage.total_tokens)} tokens`,
            `レシート ${count(usage.receipts_detected)}枚を検出`,
            `画像 ${bytes(usage.storage_bytes_current)}`,
        ].map(label => `<span>${esc(label)}</span>`).join('');

        card.dataset.status = status;
        card.classList.remove('is-unavailable');
        const failure = document.getElementById('billing-load-message');
        if (failure) failure.hidden = true;
        card.hidden = false;
    }

    // 読み込めなかったときは、数字を出さずに説明だけを見せる（前の家計簿や前の月の数字を、いまの内容と取り違えないように）。
    function showOwnerFailure(message) {
        const card = document.getElementById('household-billing-card');
        if (!card) return;
        card.dataset.status = 'ok';
        card.classList.add('is-unavailable');
        const failure = document.getElementById('billing-load-message');
        if (failure) {
            failure.textContent = message;
            failure.hidden = false;
        }
        card.hidden = false;
    }

    const OWNER_FIGURE_IDS = [
        'billing-images-read', 'billing-base-cost', 'billing-limit-label', 'billing-limit-remaining', 'billing-limit-message',
        'billing-cost-ai', 'billing-cost-run', 'billing-cost-firestore', 'billing-cost-storage', 'billing-estimate-note', 'billing-load-message',
    ];

    // 隠すだけでなく数字も消す（次に使う人の画面に、前の家計簿の内容を残さない）。
    function hideOwnerCard() {
        ownerRequest += 1;
        ownerLoadedAt = 0;
        ownerLoadedFor = '';
        document.getElementById('household-billing-card')?.setAttribute('hidden', '');
        OWNER_FIGURE_IDS.forEach(id => text(id, ''));
        const chips = document.getElementById('billing-usage-chips');
        if (chips) chips.innerHTML = '';
        const progress = document.getElementById('billing-limit-progress');
        if (progress) progress.style.width = '0%';
    }

    async function loadOwner() {
        if (sessionEnded) return;
        const user = currentUser();
        const key = viewerKey();
        // 別の家計簿（または別の人）の内容は、読み直しが済むまで見せない。
        if (ownerLoadedFor !== key) hideOwnerCard();
        const request = ++ownerRequest;
        ownerLoadedFor = key;
        ownerLoadedAt = Date.now();
        if (!user || user.household?.role !== 'owner') {
            document.getElementById('household-billing-card')?.setAttribute('hidden', '');
            return;
        }
        const period = document.getElementById('billing-period')?.value || currentMonth();
        try {
            const payload = await window.KakeiboShared.requestJson(`/billing/summary?period=${encodeURIComponent(period)}`);
            if (request !== ownerRequest) return;
            renderOwner(payload);
        } catch (error) {
            if (request !== ownerRequest) return;
            ownerLoadedAt = 0;
            showOwnerFailure(error instanceof Error ? error.message : '利用状況を読み込めませんでした。');
        }
    }

    // ===== 管理者向け: 全家計簿の利用状況と、家計簿ごとの読み取り上限 =====
    function adminList() {
        return document.getElementById('admin-billing-list');
    }

    // 一覧を作り直しても、まだ保存していない入力を消さないために控えておく。
    function unsavedLimits() {
        const entries = new Map();
        adminList()?.querySelectorAll('[data-image-limit-input]').forEach(input => {
            if (input.value !== input.defaultValue) entries.set(input.dataset.imageLimitInput, input.value);
        });
        return entries;
    }

    function restoreUnsavedLimits(entries) {
        if (!entries.size) return;
        adminList()?.querySelectorAll('[data-image-limit-input]').forEach(input => {
            const unsaved = entries.get(input.dataset.imageLimitInput);
            if (unsaved !== undefined) input.value = unsaved;
        });
    }

    function adminListFocused() {
        // 押している途中も、選んでいるのと同じに扱う（Safari はボタンを押しても選んだ状態にしないので、
        // 選んでいるかどうかだけでは、保存ボタンを押している途中だと分からない）。
        if (adminListPressed) return true;
        const list = adminList();
        return Boolean(list && list.contains(document.activeElement));
    }

    // 届いた一覧を画面に反映する。一覧の中を選んでいる間は作り直さない（入力欄からカーソルが外れ、
    // スマホではキーボードが閉じてしまう）。控えておき、一覧から離れたときに反映する。
    // force は、保存した直後など、すぐに反映したいとき。ただし入力欄を選んでいる間は force でも待つ
    // （保存してすぐ次の家計簿の欄に入力を始めたときに、カーソルが外れて数字が途中で切れないように）。
    function applyAdmin(payload, { force = false } = {}) {
        const focused = adminListFocused();
        const typing = focused && Boolean(document.activeElement.dataset?.imageLimitInput);
        if (typing || (focused && !force)) {
            pendingAdminPayload = payload;
            return;
        }
        pendingAdminPayload = null;
        renderAdmin(payload);
    }

    function flushPendingAdmin() {
        if (!pendingAdminPayload || adminListFocused()) return;
        const payload = pendingAdminPayload;
        pendingAdminPayload = null;
        renderAdmin(payload);
    }

    function renderAdmin(payload) {
        const households = Array.isArray(payload.households) ? payload.households : [];
        const thisMonth = (payload.period || currentMonth()) === currentMonth();
        // 全体の設定（標準の枚数）。0 は、読み取り枚数の上限そのものを使っていないという意味。
        const standard = Math.max(0, Number(payload.image_limit_default) || 0);
        text('admin-billing-base-total', yen(payload.total_estimated_cost_jpy, true));
        text('admin-billing-images-total', `${count(households.reduce((sum, summary) => sum + imagesRead(summary), 0))}枚`);
        text('admin-billing-household-count', `${count(households.length)}件`);
        const help = document.getElementById('admin-billing-help');
        if (help) help.hidden = !standard || !households.length;
        const container = adminList();
        if (!container) return;
        const unsaved = unsavedLimits();
        // 保存ボタンを押した直後の作り直しでは、同じ家計簿のボタンを選び直す（キーボードで操作している人の位置を保つ）。
        const focusedSave = container.contains(document.activeElement)
            ? document.activeElement.dataset?.saveImageLimit || ''
            : '';
        container.innerHTML = households.map(summary => {
            const household = summary.household || {};
            const limit = quotaLimit(summary);
            const used = imagesRead(summary);
            // 家計簿ごとの設定。null は設定なし（標準の枚数を使う）、0 は上限なし（データベースで直接設定した場合だけ）。
            const ownSetting = summary.image_limit?.household;
            const own = ownSetting === null || ownSetting === undefined ? null : Number(ownSetting);
            const reading = limit ? `${count(used)} / ${count(limit)}枚` : `${count(used)}枚（上限なし）`;
            const placeholder = own === 0 ? '上限なし' : `標準（${count(standard)}枚）`;
            // 読み上げソフトでは、どの行も同じ名前に聞こえてしまう。どの家計簿の欄・ボタンかを名前に入れる。
            const labelName = esc(household.name || '家計簿');
            const controls = standard ? `
                    <div class="admin-billing-controls">
                        <label class="admin-billing-field">
                            <span>月の読み取り上限（枚）</span>
                            <input class="form-input" type="number" inputmode="numeric" min="1" max="100000" step="1" placeholder="${esc(placeholder)}" value="${own > 0 ? own : ''}" data-image-limit-input="${esc(household.id)}" aria-label="${labelName}の月の読み取り上限（枚）">
                        </label>
                        <div class="admin-billing-actions">
                            <button class="btn btn-secondary" type="button" data-save-image-limit="${esc(household.id)}" aria-label="${labelName}の上限を保存">上限を保存</button>
                        </div>
                    </div>` : '';
            return `
                <div class="admin-billing-item" data-status="${quotaStatus(summary, thisMonth)}">
                    <div class="admin-billing-main">
                        <strong>${esc(household.name || '家計簿')}</strong>
                        <span>${esc(household.owner_email || 'オーナー未設定')}</span>
                    </div>
                    <div class="admin-billing-money">
                        <span>AI読み取り ${esc(reading)}</span>
                        <strong>${yen(summary.costs?.estimated_cost_jpy, true)}</strong>
                    </div>${controls}
                </div>`;
        }).join('') || '<p class="settings-help">家計簿がありません。</p>';
        restoreUnsavedLimits(unsaved);
        if (focusedSave) {
            Array.from(container.querySelectorAll('[data-save-image-limit]'))
                .find(button => button.dataset.saveImageLimit === focusedSave)?.focus();
        }
    }

    function hideAdminCard() {
        adminRequest += 1;
        adminLoadedAt = 0;
        adminLoadedFor = '';
        pendingAdminPayload = null;
        document.getElementById('platform-billing-card')?.setAttribute('hidden', '');
        // 全家計簿の一覧（家計簿名・メールアドレス・費用）を、次に使う人の画面に残さない。
        const container = adminList();
        if (container) container.innerHTML = '';
        ['admin-billing-base-total', 'admin-billing-images-total', 'admin-billing-household-count'].forEach(id => text(id, ''));
    }

    async function loadAdmin({ force = false } = {}) {
        if (sessionEnded) return;
        const user = currentUser();
        const key = adminKey();
        if (adminLoadedFor !== key) hideAdminCard();
        const request = ++adminRequest;
        adminLoadedFor = key;
        adminLoadedAt = Date.now();
        const card = document.getElementById('platform-billing-card');
        if (!user?.is_admin) {
            if (card) card.hidden = true;
            return;
        }
        if (card) card.hidden = false;
        const container = adminList();
        if (container && !container.children.length) container.innerHTML = '<p class="settings-help">利用状況を読み込み中...</p>';
        const period = document.getElementById('admin-billing-period')?.value || currentMonth();
        try {
            const payload = await window.KakeiboShared.requestJson(`/admin/billing/households?period=${encodeURIComponent(period)}`);
            if (request !== adminRequest) return;
            applyAdmin(payload, { force });
        } catch (error) {
            if (request !== adminRequest) return;
            adminLoadedAt = 0;
            const message = error instanceof Error ? error.message : '利用状況の一覧を読み込めませんでした。';
            // すでに一覧が出ているときは消さない（入力の途中かもしれない）。知らせるだけにする。
            if (container?.querySelector('.admin-billing-item')) notify(message, '⚠️');
            else if (container) container.innerHTML = `<p class="settings-help">${esc(message)}</p>`;
        }
    }

    async function load() {
        await Promise.all([loadOwner(), loadAdmin()]);
    }

    // 月をまたいで開いたままの画面では、対象月の欄が先月のまま残る。今月を追いかけている欄は今月に進め、
    // 読んだばかりでも読み直させる（先月の枚数を、今月の分と取り違えないように）。
    function followThisMonth() {
        const month = currentMonth();
        const ownerPeriod = document.getElementById('billing-period');
        if (ownerPeriod && ownerFollowsMonth && ownerPeriod.value !== month) {
            ownerPeriod.value = month;
            ownerLoadedAt = 0;
        }
        const adminPeriod = document.getElementById('admin-billing-period');
        if (adminPeriod && adminFollowsMonth && adminPeriod.value !== month) {
            adminPeriod.value = month;
            adminLoadedAt = 0;
        }
    }

    // 設定画面を開いたとき（描き直しを含む）に呼ばれる。読んだばかりなら何もしない。
    // 利用状況はここで初めて読む（アプリを開くたびに読むと、使わない通信が毎回発生する。
    // 全家計簿の一覧は、家計簿の数だけ読み込みが増える）。
    function loadForSettings() {
        if (sessionEnded || !currentUser()) return;
        followThisMonth();
        const now = Date.now();
        if (ownerLoadedFor !== viewerKey() || !ownerLoadedAt || now - ownerLoadedAt > SETTINGS_FRESH_MS) loadOwner();
        // 入力の途中でも読み直す（保存していない入力は引き継ぎ、欄を選んでいる間は画面への反映を待つ）。
        if (adminLoadedFor !== adminKey() || !adminLoadedAt || now - adminLoadedAt > SETTINGS_FRESH_MS) loadAdmin();
    }

    // ログイン直後・家計簿の切り替え直後・ログインを裏で更新した直後。
    // 前の人・前の家計簿・前の権限の内容は、読み直しが済むまで見せない。
    function onViewerChanged() {
        if (sessionEnded) return;
        if (ownerLoadedFor !== viewerKey()) hideOwnerCard();
        if (adminLoadedFor !== adminKey()) hideAdminCard();
        if (settingsPageOpen()) loadForSettings();
    }

    // ログアウトしたとき・利用できなくなったときは、利用状況の表示を残さない。
    function resetForSignedOut() {
        sessionEnded = true;
        hideOwnerCard();
        hideAdminCard();
        // 次に使う人は今月から見る（前の人が選んだ月を引き継がない）。
        ownerFollowsMonth = true;
        adminFollowsMonth = true;
        followThisMonth();
    }

    function onSignedIn() {
        sessionEnded = false;
        onViewerChanged();
    }

    async function saveImageLimit(button) {
        const householdId = button.dataset.saveImageLimit;
        const input = button.closest('.admin-billing-item')?.querySelector('[data-image-limit-input]');
        if (!householdId || !input) return;
        // 保存中は、もう一度押されても何もしない（下の説明を参照）。
        if (button.getAttribute('aria-disabled') === 'true') return;
        // 数字以外が入っていると、入力欄の値は空として読めてしまう。空欄（標準に戻す）と取り違えないよう先に確かめる。
        const raw = input.value.trim();
        const limit = raw === '' ? null : Number(raw);
        if (input.validity?.badInput || (limit !== null && !(Number.isInteger(limit) && limit >= 1 && limit <= 100000))) {
            notify('上限は1〜100,000の整数で入力してください。空欄にして保存すると、標準の枚数に戻ります。', '⚠️');
            input.focus();
            return;
        }
        // 保存中の目印。disabled にはしない（Chrome や Safari では、選んでいるボタンを disabled にすると選択が外れ、
        // 保存後に同じ家計簿のボタンを選び直せず、キーボードで操作している人が一覧の先頭からたどり直すことになる）。
        button.setAttribute('aria-disabled', 'true');
        try {
            await window.KakeiboShared.requestJson(`/admin/billing/households/${encodeURIComponent(householdId)}`, {
                method: 'PATCH',
                body: JSON.stringify({ monthly_image_limit: limit }),
            });
            // 保存できた値は「保存前の入力」ではなくなる（一覧の作り直しで、古い入力として戻さないように）。
            // 控えるのは送った値。保存を待つ間に打ち直した数字は、まだ保存していない入力として残す。
            input.defaultValue = raw;
            // 保存する前に届いて待たせていた一覧には、いま保存した数字が入っていない。このあとすぐ読み直すので捨てる
            // （残しておくと、欄から離れたときにその一覧で作り直され、保存した欄に保存前の数字が出てしまう）。
            pendingAdminPayload = null;
            // 保存ボタンを押しても、保存した入力欄が選ばれたままの端末がある（iPhoneなど）。欄を選んでいる間は
            // 一覧を作り直さないので、保存した数字のままなら欄から離れ、保存の結果がすぐ一覧に出るようにする。
            if (document.activeElement === input && input.value.trim() === raw) input.blur();
            await Promise.all([loadOwner(), loadAdmin({ force: true })]);
            notify(limit === null ? '読み取り上限を標準の枚数に戻しました' : `月の読み取り上限を${count(limit)}枚にしました`);
        } catch (error) {
            notify(error instanceof Error ? error.message : '読み取り上限を保存できませんでした。', '⚠️');
        } finally {
            button.removeAttribute('aria-disabled');
        }
    }

    // ===== 応援（任意の支払い）ページへのリンク =====
    // config.js の KAKEIBO_SUPPORT_URL に https のアドレスが入っているときだけ表示する。
    // 支払いは外部のページで行い、このアプリは金額やカード情報を受け取らない。
    function initSupportCard() {
        const card = document.getElementById('support-card');
        const link = document.getElementById('support-link');
        if (!card || !link) return;
        let url = null;
        try {
            url = new URL(String(window.KAKEIBO_SUPPORT_URL || '').trim());
        } catch (_) {
            url = null;
        }
        if (!url || url.protocol !== 'https:') {
            card.hidden = true;
            link.removeAttribute('href');
            return;
        }
        link.href = url.href;
        text('support-destination', `支払いは外部のページ（${url.hostname}）で行います。カード情報がこのアプリに送られたり、保存されたりすることはありません。`);
        card.hidden = false;
    }

    function initialize() {
        if (initialized) return;
        initialized = true;
        const month = currentMonth();
        const ownerPeriod = document.getElementById('billing-period');
        const adminPeriod = document.getElementById('admin-billing-period');
        if (ownerPeriod) ownerPeriod.value = month;
        if (adminPeriod) adminPeriod.value = month;
        ownerPeriod?.addEventListener('change', () => {
            ownerFollowsMonth = ownerPeriod.value === currentMonth();
            loadOwner();
        });
        adminPeriod?.addEventListener('change', () => {
            adminFollowsMonth = adminPeriod.value === currentMonth();
            loadAdmin();
        });

        adminList()?.addEventListener('click', event => {
            const button = event.target.closest('[data-save-image-limit]');
            if (button) saveImageLimit(button);
        });
        // 一覧の中を押している間は、一覧を作り直さない。指やマウスを離したあとで、待たせていた内容を反映する。
        adminList()?.addEventListener('pointerdown', event => {
            if (event.button === 0) adminListPressed = true;
        });
        const releaseAdminList = () => {
            if (!adminListPressed) return;
            adminListPressed = false;
            window.setTimeout(flushPendingAdmin, 0);
        };
        window.addEventListener('pointerup', releaseAdminList, true);
        window.addEventListener('pointercancel', releaseAdminList, true);
        // 一覧から離れたら、待たせていた内容を反映する。一覧の中での移動（入力欄から保存ボタンへ）では作り直さない
        // （押している途中のボタンを作り直すと、その操作が効かなくなる）。
        adminList()?.addEventListener('focusout', event => {
            if (adminList()?.contains(event.relatedTarget)) return;
            window.setTimeout(flushPendingAdmin, 0);
        });

        initSupportCard();
        if (currentUser()) onViewerChanged();
    }

    window.KakeiboBilling = { load, loadOwner, loadAdmin, loadForSettings };
    document.addEventListener('DOMContentLoaded', initialize);
    window.addEventListener('kakeibo:authenticated', onSignedIn);
    window.addEventListener('kakeibo:household-changed', onViewerChanged);
    // ログインを裏で更新したときに、家計簿や権限が変わっていると分かることがある。
    window.addEventListener('kakeibo:token-refreshed', onViewerChanged);
    window.addEventListener('kakeibo:signed-out', resetForSignedOut);
    window.addEventListener('kakeibo:access-lost', resetForSignedOut);
})();
