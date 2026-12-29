(() => {
    'use strict';

    // 全アカウントの一覧を読んだ時刻。この時間内なら、設定画面を描き直しても読み直さない。
    const ADMIN_USERS_FRESH_MS = 60000;
    let initialized = false;
    let adminUsersLoadedAt = 0;
    let adminPendingCount = 0;
    let incomingInviteCount = 0;

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        }[char]));
    }

    function notify(message, icon = '✓') {
        if (typeof window.showToast === 'function') window.showToast(message, icon);
    }

    function confirmAction(options) {
        if (typeof window.KakeiboConfirm === 'function') return window.KakeiboConfirm({ cancelLabel: 'キャンセル', ...options });
        return Promise.resolve(window.confirm(options.title));
    }

    function empty(message) {
        return `<p class="settings-help">${esc(message)}</p>`;
    }

    function syncSettingsNavBadges() {
        const total = adminPendingCount + incomingInviteCount;
        const navBadge = document.getElementById('admin-nav-request-count');
        if (navBadge) {
            navBadge.textContent = String(total);
            navBadge.hidden = total === 0;
        }
        const tabBadge = document.getElementById('admin-tab-request-count');
        if (tabBadge) {
            tabBadge.textContent = String(total);
            tabBadge.hidden = total === 0;
        }
    }

    function updateAdminBadge(count) {
        adminPendingCount = Math.max(0, Number(count) || 0);
        const badge = document.getElementById('admin-request-count');
        if (badge) {
            badge.textContent = `${adminPendingCount} PENDING`;
            badge.classList.toggle('has-pending', adminPendingCount > 0);
        }
        syncSettingsNavBadges();
    }

    function updateIncomingBadge(count) {
        incomingInviteCount = Math.max(0, Number(count) || 0);
        const badge = document.getElementById('incoming-invite-count');
        if (badge) {
            badge.textContent = `${incomingInviteCount}件`;
            badge.hidden = incomingInviteCount === 0;
        }
        syncSettingsNavBadges();
    }

    function renderIncomingInvitations(payload) {
        const section = document.getElementById('incoming-invitations-section');
        const list = document.getElementById('incoming-invitations-list');
        const invitations = Array.isArray(payload?.invitations) ? payload.invitations : [];
        updateIncomingBadge(invitations.length);
        if (!section || !list) return;
        section.hidden = invitations.length === 0;
        list.innerHTML = invitations.map(invitation => {
            const inviterName = invitation.invited_by?.name || invitation.invited_by?.email || 'オーナー';
            const inviterEmail = invitation.invited_by?.email && invitation.invited_by?.email !== inviterName
                ? `（${invitation.invited_by.email}）`
                : '';
            return `
                <div class="access-item access-item-incoming">
                    <div class="access-item-main">
                        <div class="access-item-name">${esc(invitation.household_name || '家計簿')}<span class="access-role">招待</span></div>
                        <div class="access-item-meta">${esc(inviterName)}${esc(inviterEmail)} からの招待 · 参加すると記録を共有します</div>
                    </div>
                    <div class="access-item-actions">
                        <button class="btn btn-primary" type="button" data-accept-invitation="${esc(invitation.id)}" data-invite-household-name="${esc(invitation.household_name || '家計簿')}">参加する</button>
                        <button class="btn btn-secondary" type="button" data-decline-invitation="${esc(invitation.id)}" data-invite-household-name="${esc(invitation.household_name || '家計簿')}">辞退</button>
                    </div>
                </div>`;
        }).join('');
    }

    async function loadIncomingInvitations({ announce = false } = {}) {
        const user = window.KakeiboAuth?.getUser?.();
        if (!user) {
            renderIncomingInvitations({ invitations: [] });
            return;
        }
        try {
            const payload = await window.KakeiboShared.requestJson('/household/invitations/incoming');
            renderIncomingInvitations(payload);
            if (announce && payload.count > 0) {
                notify(`家計簿への招待が${payload.count}件届いています（設定から参加できます）`, '🔔');
            }
        } catch (error) {
            console.error('届いている招待を確認できませんでした。', error);
        }
    }

    function renderMembers(payload) {
        const container = document.getElementById('household-members-list');
        if (!container) return;
        const authUser = window.KakeiboAuth?.getUser?.() || {};
        const isOwner = authUser.household?.role === 'owner';
        const members = Array.isArray(payload.members) ? payload.members : [];
        const invitations = Array.isArray(payload.invitations) ? payload.invitations : [];
        const memberHtml = members.map(member => {
            const canRemove = isOwner && member.role !== 'owner' && member.subject !== authUser.subject;
            return `
                <div class="access-item">
                    <div class="access-item-main">
                        <div class="access-item-name">${esc(member.name || member.email)}<span class="access-role">${member.role === 'owner' ? 'OWNER' : 'MEMBER'}</span></div>
                        <div class="access-item-meta">${esc(member.email)} · ${member.status === 'active' ? '利用中' : esc(member.status)}</div>
                    </div>
                    ${canRemove ? `<div class="access-item-actions"><button class="btn btn-secondary" type="button" data-remove-member="${esc(member.subject)}">メンバー解除</button></div>` : ''}
                </div>`;
        }).join('');
        const inviteHtml = invitations.map(invitation => `
            <div class="access-item">
                <div class="access-item-main">
                    <div class="access-item-name">${esc(invitation.email)}<span class="access-role">INVITED</span></div>
                    <div class="access-item-meta">相手の参加承認待ち（未登録の方は管理者承認後に表示）</div>
                </div>
                ${isOwner ? `<div class="access-item-actions"><button class="btn btn-secondary" type="button" data-cancel-invitation="${esc(invitation.id)}">招待取消</button></div>` : ''}
            </div>`).join('');
        container.innerHTML = memberHtml + inviteHtml || empty('メンバー情報がありません。');
    }

    async function loadHousehold() {
        const user = window.KakeiboAuth?.getUser?.();
        if (!user) return;
        const selector = document.getElementById('household-selector');
        const badge = document.getElementById('household-role-badge');
        const inviteForm = document.getElementById('household-invite-form');
        const leaveSection = document.getElementById('household-leave-section');
        const households = Array.isArray(user.households) ? user.households : [];
        if (selector) {
            selector.innerHTML = households.map(household =>
                `<option value="${esc(household.id)}" ${household.id === user.household?.id ? 'selected' : ''}>${esc(household.name)}${household.role === 'owner' ? '（オーナー）' : ''}</option>`
            ).join('');
        }
        if (badge) badge.textContent = user.household?.role === 'owner' ? 'OWNER' : 'MEMBER';
        if (inviteForm) inviteForm.hidden = user.household?.role !== 'owner';
        if (leaveSection) leaveSection.hidden = !(user.household?.role !== 'owner' && households.length > 1);
        await Promise.all([
            loadIncomingInvitations(),
            window.KakeiboShared.requestJson('/household/members')
                .then(renderMembers)
                .catch(error => {
                    const container = document.getElementById('household-members-list');
                    if (container) container.innerHTML = empty(error instanceof Error ? error.message : 'メンバーを読み込めませんでした。');
                })
        ]);
    }

    function renderRequests(requestPayload) {
        const requests = Array.isArray(requestPayload.requests) ? requestPayload.requests : [];
        updateAdminBadge(requests.length);
        const requestContainer = document.getElementById('admin-signup-requests');
        if (requestContainer) {
            requestContainer.innerHTML = requests.map(request => `
                <div class="access-item">
                    <div class="access-item-main">
                        <div class="access-item-name">${esc(request.name || request.email)}</div>
                        <div class="access-item-meta">${esc(request.email)} · 初回利用申請</div>
                    </div>
                    <div class="access-item-actions"><button class="btn btn-primary" type="button" data-approve-user="${esc(request.subject)}">承認する</button></div>
                </div>`).join('') || empty('承認待ちの申請はありません。');
        }
    }

    function renderUsers(userPayload) {
        const users = Array.isArray(userPayload.users) ? userPayload.users : [];
        const current = window.KakeiboAuth?.getUser?.() || {};
        const userContainer = document.getElementById('admin-user-list');
        if (userContainer) {
            userContainer.innerHTML = users.map(account => {
                const isSelf = account.subject === current.subject;
                const isBanned = account.status === 'banned';
                const action = isSelf ? '' : isBanned
                    ? `<button class="btn btn-secondary" type="button" data-unban-user="${esc(account.subject)}">BAN解除</button>`
                    : `<button class="btn btn-secondary" type="button" data-ban-user="${esc(account.subject)}">BAN</button>`;
                return `
                    <div class="access-item">
                        <div class="access-item-main">
                            <div class="access-item-name ${isBanned ? 'access-status-banned' : ''}">${esc(account.name || account.email)}${account.is_admin ? '<span class="access-role">ADMIN</span>' : ''}</div>
                            <div class="access-item-meta">${esc(account.email)} · ${isBanned ? '利用停止' : account.status === 'active' ? '利用中' : '承認待ち'} · ${account.household_count}家計簿</div>
                        </div>
                        ${action ? `<div class="access-item-actions">${action}</div>` : ''}
                    </div>`;
            }).join('') || empty('利用アカウントがありません。');
        }
    }

    // 管理者かどうかを確かめ、管理者用カードの表示を切り替える。
    function showAdminCard() {
        const user = window.KakeiboAuth?.getUser?.();
        const card = document.getElementById('platform-admin-card');
        if (!user?.is_admin) {
            if (card) card.hidden = true;
            updateAdminBadge(0);
            return false;
        }
        if (card) card.hidden = false;
        return true;
    }

    // ログイン直後は「承認待ちの件数」だけを確かめる。
    // 全アカウントの一覧は利用者の数だけ読み込みが増えるため、設定画面を開いたときに読む。
    async function loadAdminRequests({ announce = false } = {}) {
        if (!showAdminCard()) return;
        try {
            const requests = await window.KakeiboShared.requestJson('/admin/signup-requests');
            renderRequests(requests);
            if (announce && requests.count > 0) notify(`${requests.count}件の新しい利用申請があります`, '🔔');
        } catch (error) {
            console.error('管理者通知を確認できませんでした。', error);
        }
    }

    async function loadAdmin({ announce = false, force = false } = {}) {
        if (!showAdminCard()) return;
        // 設定画面は描き直すたびにここを通る。読んだばかりの一覧は読み直さない。
        const usersFresh = !force && adminUsersLoadedAt > 0 && Date.now() - adminUsersLoadedAt < ADMIN_USERS_FRESH_MS;
        try {
            const [requests, users] = await Promise.all([
                window.KakeiboShared.requestJson('/admin/signup-requests'),
                usersFresh ? Promise.resolve(null) : window.KakeiboShared.requestJson('/admin/users')
            ]);
            renderRequests(requests);
            if (users) {
                renderUsers(users);
                adminUsersLoadedAt = Date.now();
            }
            if (announce && requests.count > 0) notify(`${requests.count}件の新しい利用申請があります`, '🔔');
        } catch (error) {
            console.error('管理者通知を確認できませんでした。', error);
        }
    }

    async function load() {
        await Promise.all([loadHousehold(), loadAdmin()]);
    }

    function initialize() {
        if (initialized) return;
        initialized = true;
        document.getElementById('household-selector')?.addEventListener('change', async event => {
            event.target.disabled = true;
            try {
                await window.KakeiboAuth.selectHousehold(event.target.value);
                notify('表示する家計簿を切り替えました');
            } catch (error) {
                notify(error instanceof Error ? error.message : '家計簿を切り替えられませんでした', '⚠️');
            } finally {
                event.target.disabled = false;
            }
        });
        document.getElementById('household-invite-form')?.addEventListener('submit', async event => {
            event.preventDefault();
            const input = document.getElementById('household-invite-email');
            const button = event.currentTarget.querySelector('button[type="submit"]');
            button.disabled = true;
            try {
                await window.KakeiboShared.requestJson('/household/invitations', {
                    method: 'POST', body: JSON.stringify({ email: input.value })
                });
                input.value = '';
                await loadHousehold();
                notify('招待を登録しました。相手が「参加する」を押すと共有されます', '✉️');
            } catch (error) {
                notify(error instanceof Error ? error.message : '招待を登録できませんでした', '⚠️');
            } finally {
                button.disabled = false;
            }
        });
        document.getElementById('incoming-invitations-list')?.addEventListener('click', async event => {
            const acceptButton = event.target.closest('[data-accept-invitation]');
            const declineButton = event.target.closest('[data-decline-invitation]');
            const button = acceptButton || declineButton;
            if (!button) return;
            const invitationId = acceptButton?.dataset.acceptInvitation || declineButton?.dataset.declineInvitation;
            const householdName = button.dataset.inviteHouseholdName || '家計簿';
            if (declineButton) {
                const confirmed = await confirmAction({
                    title: `「${householdName}」への招待を辞退しますか？`,
                    message: '辞退するとこの招待は消えます。あとから参加したい場合は、オーナーにもう一度招待してもらってください。',
                    confirmLabel: '辞退する',
                    danger: true
                });
                if (!confirmed) return;
            }
            const actionButtons = button.closest('.access-item-actions')?.querySelectorAll('button') || [button];
            actionButtons.forEach(item => { item.disabled = true; });
            try {
                if (acceptButton) {
                    const result = await window.KakeiboShared.requestJson(`/household/invitations/${encodeURIComponent(invitationId)}/accept`, { method: 'POST' });
                    const joinedId = result?.household?.id || '';
                    const joinedName = result?.household?.name || householdName;
                    if (joinedId && window.KakeiboAuth?.selectHousehold) {
                        await window.KakeiboAuth.selectHousehold(joinedId);
                    } else {
                        await loadHousehold();
                    }
                    notify(`「${joinedName}」に参加しました`);
                } else {
                    await window.KakeiboShared.requestJson(`/household/invitations/${encodeURIComponent(invitationId)}/decline`, { method: 'POST' });
                    await loadIncomingInvitations();
                    notify(`「${householdName}」への招待を辞退しました`);
                }
            } catch (error) {
                notify(error instanceof Error ? error.message : '招待の操作を完了できませんでした', '⚠️');
            } finally {
                actionButtons.forEach(item => { item.disabled = false; });
            }
        });
        document.getElementById('btn-leave-household')?.addEventListener('click', async event => {
            const button = event.currentTarget;
            const user = window.KakeiboAuth?.getUser?.();
            const householdName = user?.household?.name || 'この家計簿';
            const leftId = user?.household?.id || '';
            const confirmed = await confirmAction({
                title: `「${householdName}」から抜けますか？`,
                message: '抜けると、この家計簿の記録やレシート画像を見られなくなります。もう一度参加するにはオーナーからの再招待が必要です。',
                confirmLabel: '家計簿から抜ける',
                danger: true
            });
            if (!confirmed) return;
            button.disabled = true;
            try {
                const result = await window.KakeiboShared.requestJson('/household/leave', { method: 'POST' });
                if (typeof window.discardPendingDeviceSave === 'function') window.discardPendingDeviceSave();
                if (leftId) window.KakeiboLocalStore?.remove?.(leftId);
                const fallbackId = result?.fallback_household_id || '';
                if (window.KakeiboAuth?.selectHousehold) {
                    await window.KakeiboAuth.selectHousehold(fallbackId);
                } else {
                    await loadHousehold();
                }
                notify(`「${householdName}」から抜けました`);
            } catch (error) {
                notify(error instanceof Error ? error.message : '家計簿から抜けられませんでした', '⚠️');
            } finally {
                button.disabled = false;
            }
        });
        document.getElementById('household-members-list')?.addEventListener('click', async event => {
            const removeButton = event.target.closest('[data-remove-member]');
            const cancelButton = event.target.closest('[data-cancel-invitation]');
            if (!removeButton && !cancelButton) return;
            const confirmed = await confirmAction(removeButton
                ? { title: 'このメンバーを家計簿から外しますか？', message: '外した人は、この家計簿の記録を見られなくなります。', confirmLabel: 'メンバーから外す', danger: true }
                : { title: 'この招待を取り消しますか？', confirmLabel: '招待を取り消す', danger: true });
            if (!confirmed) return;
            const path = removeButton
                ? `/household/members/${encodeURIComponent(removeButton.dataset.removeMember)}`
                : `/household/invitations/${encodeURIComponent(cancelButton.dataset.cancelInvitation)}`;
            try {
                await window.KakeiboShared.requestJson(path, { method: 'DELETE' });
                await loadHousehold();
                notify('アクセス設定を更新しました');
            } catch (error) {
                notify(error instanceof Error ? error.message : 'アクセス設定を更新できませんでした', '⚠️');
            }
        });
        document.getElementById('platform-admin-card')?.addEventListener('click', async event => {
            const approve = event.target.closest('[data-approve-user]');
            const ban = event.target.closest('[data-ban-user]');
            const unban = event.target.closest('[data-unban-user]');
            if (!approve && !ban && !unban) return;
            const subject = approve?.dataset.approveUser || ban?.dataset.banUser || unban?.dataset.unbanUser;
            const action = approve ? 'approve' : ban ? 'ban' : 'unban';
            if (ban && !await confirmAction({ title: 'このアカウントを利用停止にしますか？', message: 'すぐにログインできなくなります。あとからBAN解除で戻せます。', confirmLabel: '利用停止にする', danger: true })) return;
            const path = action === 'approve'
                ? `/admin/signup-requests/${encodeURIComponent(subject)}/approve`
                : `/admin/users/${encodeURIComponent(subject)}/${action}`;
            event.target.disabled = true;
            try {
                await window.KakeiboShared.requestJson(path, { method: 'POST' });
                await loadAdmin({ force: true });
                notify(action === 'approve' ? '利用申請を承認しました' : action === 'ban' ? 'アカウントをBANしました' : 'BANを解除しました');
            } catch (error) {
                notify(error instanceof Error ? error.message : '管理者操作を完了できませんでした', '⚠️');
            } finally {
                event.target.disabled = false;
            }
        });
    }

    window.KakeiboAccess = { load, loadAdmin, loadIncomingInvitations };
    document.addEventListener('DOMContentLoaded', initialize);
    window.addEventListener('kakeibo:authenticated', () => {
        adminUsersLoadedAt = 0;
        loadAdminRequests({ announce: true });
        loadIncomingInvitations({ announce: true });
    });
    window.addEventListener('kakeibo:household-changed', () => {
        if (typeof window.clearInMemoryData === 'function') window.clearInMemoryData();
        if (typeof window.loadSharedData === 'function') window.loadSharedData({ force: true });
        load();
    });
    const resetAccessState = () => {
        adminUsersLoadedAt = 0;
        updateAdminBadge(0);
        renderIncomingInvitations({ invitations: [] });
        const leaveSection = document.getElementById('household-leave-section');
        if (leaveSection) leaveSection.hidden = true;
    };
    window.addEventListener('kakeibo:signed-out', resetAccessState);
    window.addEventListener('kakeibo:access-lost', resetAccessState);
})();
