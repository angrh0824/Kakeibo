(() => {
    'use strict';

    const TARGET_ORIGIN = 'https://kakeibo.er2-0.workers.dev/';
    const STORAGE_KEYS = [
        'kakeibo.googleIdToken.v1',
        'kakeibo.googleUser.v2',
        'kakeibo.lastLogin.v1',
        'kakeibo.activeHousehold.v1',
        'kakeibo.appData.v1',
        'kakeibo.appData.v1.pre-import'
    ];
    const SETTINGS_PREFIX = 'kakeibo.settings.v1.';

    function clearStorage(storage) {
        try {
            if (!storage) return;
            STORAGE_KEYS.forEach(key => storage.removeItem(key));
            const keysToRemove = [];
            for (let i = 0; i < storage.length; i += 1) {
                const key = storage.key(i);
                if (key && key.startsWith(SETTINGS_PREFIX)) keysToRemove.push(key);
            }
            keysToRemove.forEach(key => storage.removeItem(key));
        } catch (_) {
            /* Storage cleanup is best-effort and must not block redirecting. */
        }
    }

    clearStorage(window.localStorage);
    clearStorage(window.sessionStorage);

    try {
        window.indexedDB?.deleteDatabase?.('kakeibo-local-v1');
    } catch (_) {
        /* Ignore IndexedDB errors. */
    }

    try {
        window.caches?.delete?.('kakeibo-receipt-images-v1');
    } catch (_) {
        /* Ignore Cache Storage errors. */
    }

    const target = TARGET_ORIGIN + (window.location.search || '') + (window.location.hash || '');
    const link = document.getElementById('redirect-link');
    if (link) link.href = target;
    window.location.replace(target);
})();
