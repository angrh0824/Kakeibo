// 家計簿の記録とレシート写真をこの端末に保存する。
// 次に開いたときにすぐ表示でき、サーバーからは「前回から変わった分」だけを受け取れば済む。
// 保存できない環境（プライベートブラウズなど）では何もせず、アプリは毎回サーバーから読む。
// ここに保存したものは、ログアウトしたとき・利用できなくなったときにアプリが消す。
(() => {
    'use strict';

    const DB_NAME = 'kakeibo-local-v1';
    const STORE = 'households';
    const SCHEMA = 1;
    let opening = null;

    function open() {
        if (opening) return opening;
        const attempt = new Promise(resolve => {
            try {
                if (!window.indexedDB) {
                    resolve(null);
                    return;
                }
                const request = window.indexedDB.open(DB_NAME, 1);
                request.onupgradeneeded = () => {
                    const db = request.result;
                    if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, { keyPath: 'householdId' });
                };
                request.onsuccess = () => {
                    const db = request.result;
                    // 別のタブが保存形式を更新しようとしたら、こちらは閉じて譲る。
                    db.onversionchange = () => {
                        db.close();
                        if (opening === attempt) opening = null;
                    };
                    db.onclose = () => {
                        if (opening === attempt) opening = null;
                    };
                    resolve(db);
                };
                request.onerror = () => resolve(null);
                request.onblocked = () => resolve(null);
            } catch (_) {
                resolve(null);
            }
        });
        opening = attempt;
        // 開けなかったときは、次の呼び出しでもう一度試す。
        attempt.then(db => {
            if (!db && opening === attempt) opening = null;
        });
        return attempt;
    }

    // 1回の読み書きを行う。失敗しても例外にせず { ok: false } を返す（保存は「できれば行う」処理のため）。
    async function run(mode, work) {
        const db = await open();
        if (!db) return { ok: false };
        return new Promise(resolve => {
            let request = null;
            try {
                const transaction = db.transaction(STORE, mode);
                transaction.oncomplete = () => resolve({ ok: true, value: request ? request.result : undefined });
                transaction.onerror = () => resolve({ ok: false });
                transaction.onabort = () => resolve({ ok: false });
                request = work(transaction.objectStore(STORE)) || null;
            } catch (_) {
                resolve({ ok: false });
            }
        });
    }

    // 保存してある記録を返す。別のアカウントが保存したもの、形式が違うものは使わない。
    async function load(householdId, subject) {
        if (!householdId || !subject) return null;
        const result = await run('readonly', store => store.get(String(householdId)));
        const record = result.ok ? result.value : null;
        if (!record || record.schema !== SCHEMA) return null;
        if (record.subject !== String(subject)) return null;
        if (!Array.isArray(record.receipts) || typeof record.cursor !== 'string' || !record.cursor) return null;
        return record;
    }

    // settings は予算・カテゴリ・固定費。記録と一緒に残しておくと、次に開いたときの最初の表示が完全になる。
    async function save({ householdId, subject, cursor, receipts, fullSyncAt, settings }) {
        if (!householdId || !subject || !cursor || !Array.isArray(receipts)) return false;
        // 呼ばれた時点の内容で保存する（書き込みは少し後になるので、その間に呼び出し側が一覧を書き換えても影響を受けない）。
        const record = {
            householdId: String(householdId),
            subject: String(subject),
            schema: SCHEMA,
            cursor: String(cursor),
            receipts: receipts.slice(),
            settings: settings && typeof settings === 'object' ? settings : null,
            fullSyncAt: Number(fullSyncAt) || 0,
            savedAt: Date.now()
        };
        const result = await run('readwrite', store => store.put(record));
        return result.ok;
    }

    async function remove(householdId) {
        if (!householdId) return false;
        imageErasures += 1;
        dropImages(url => imageKeyParts(url)?.householdId === String(householdId));
        return (await run('readwrite', store => store.delete(String(householdId)))).ok;
    }

    // 残してよい記録だけを残す。別のアカウントが保存した記録と、もう参加していない家計簿の記録を消す
    // （同じ端末で別の人がログインしたときや、家計簿から外れたあとに、前の記録を残さない）。
    async function prune({ subject, householdIds } = {}) {
        if (!subject) return false;
        const keep = String(subject);
        const allowed = Array.isArray(householdIds) && householdIds.length
            ? new Set(householdIds.map(String))
            : null;
        dropImages(url => {
            const parts = imageKeyParts(url);
            return !parts || parts.subject !== keep || Boolean(allowed && !allowed.has(parts.householdId));
        });
        return (await run('readwrite', store => {
            const walk = store.openCursor();
            walk.onsuccess = () => {
                const cursor = walk.result;
                if (!cursor) return;
                const record = cursor.value || {};
                if (record.subject !== keep || (allowed && !allowed.has(String(record.householdId)))) cursor.delete();
                cursor.continue();
            };
            return null;
        })).ok;
    }

    // ログアウトしたときに、この端末に残した記録と写真をすべて消す。
    async function clear() {
        imageErasures += 1;
        const [records] = await Promise.all([
            run('readwrite', store => store.clear()),
            clearImages()
        ]);
        return records.ok;
    }

    // ===== レシート写真 =====
    // 保存した写真は後から変わらないので、一度受け取ったらこの端末に残し、同じ写真を何度も受け取らない。
    // ブラウザー自体のキャッシュと違い、ログアウトしたときにアプリから消せる。
    const IMAGE_CACHE = 'kakeibo-receipt-images-v1';
    const IMAGE_PATH = '/__receipt-image/';
    // 残す枚数の上限（超えた分は古いものから消す）。一覧用の小さい写真は多めに、原寸は少なめに。
    const IMAGE_LIMITS = { thumb: 1200, full: 80 };
    const IMAGE_TRIM_EVERY = 40;
    let imagesStored = 0;
    // 写真を消す操作（ログアウト・家計簿から外れた・記録の削除）のたびに増やす。
    // 写真の受け取りを始めたときの値と違っていたら、その写真は保存しない（消したあとに書き戻さないため）。
    // 別のアカウントや外れた家計簿の分をまとめて消す prune は数えない。そのときは、アプリが画面の記録ごと作り直して
    // 受け取り途中の写真を捨てるので、ここで数えると、開いた直後に受け取った写真まで保存されなくなる。
    let imageErasures = 0;

    function imageStamp() {
        return imageErasures;
    }

    function openImages() {
        // 安全でない接続やプライベートブラウズでは使えないことがある。そのときは保存しないだけ。
        return window.caches.open(IMAGE_CACHE);
    }

    function imageKey({ subject, householdId, objectName, thumb }) {
        const path = [subject, householdId, objectName].map(part => encodeURIComponent(String(part))).join('/');
        return `${window.location.origin}${IMAGE_PATH}${path}?size=${thumb ? 'thumb' : 'full'}`;
    }

    function imageKeyParts(url) {
        try {
            const parsed = new URL(url);
            if (!parsed.pathname.startsWith(IMAGE_PATH)) return null;
            const [subject, householdId, objectName] = parsed.pathname.slice(IMAGE_PATH.length).split('/').map(decodeURIComponent);
            if (!subject || !householdId || !objectName) return null;
            return { subject, householdId, objectName, size: parsed.searchParams.get('size') || 'full' };
        } catch (_) {
            return null;
        }
    }

    function validImageTarget(target) {
        return Boolean(target && target.subject && target.householdId && target.objectName);
    }

    async function getImage(target) {
        if (!validImageTarget(target)) return null;
        try {
            const response = await (await openImages()).match(imageKey(target));
            if (!response) return null;
            const blob = await response.blob();
            return blob.size ? blob : null;
        } catch (_) {
            return null;
        }
    }

    // stamp は、写真の受け取りを始めたときの imageStamp() の値。その後に写真を消す操作があったら保存しない。
    async function putImage(target, blob, stamp) {
        if (!validImageTarget(target) || !(blob instanceof Blob) || !blob.size) return false;
        const erasedSince = () => stamp !== undefined && stamp !== imageErasures;
        if (erasedSince()) return false;
        try {
            const cache = await openImages();
            if (erasedSince()) return false;
            await cache.put(imageKey(target), new Response(blob, { headers: { 'Content-Type': blob.type || 'image/jpeg' } }));
            imagesStored += 1;
            // 枚数の整理は、開いてから最初の1枚を保存したときと、その後は一定の枚数ごとに行う
            // （少しずつしか開かない使い方でも、上限を超えたままにしない）。
            if (imagesStored === 1 || imagesStored % IMAGE_TRIM_EVERY === 0) trimImages();
            return true;
        } catch (_) {
            // 端末の空きが足りないときなど。古い写真を減らして、次の機会に保存できるようにする。
            trimImages();
            return false;
        }
    }

    // 記録を消したときに、その写真（一覧用と原寸）を消す。
    async function removeImage(target) {
        if (!validImageTarget(target)) return false;
        imageErasures += 1;
        try {
            const cache = await openImages();
            await Promise.all([true, false].map(thumb => cache.delete(imageKey({ ...target, thumb }))));
            return true;
        } catch (_) {
            return false;
        }
    }

    // 条件に合う写真を消す。
    async function dropImages(shouldDrop) {
        try {
            const cache = await openImages();
            const requests = await cache.keys();
            await Promise.all(requests.filter(request => shouldDrop(request.url)).map(request => cache.delete(request)));
            return true;
        } catch (_) {
            return false;
        }
    }

    // 枚数が上限を超えていたら、古いものから消す（一覧は保存した順に並んでいる）。
    async function trimImages() {
        try {
            const cache = await openImages();
            const requests = await cache.keys();
            for (const size of Object.keys(IMAGE_LIMITS)) {
                const matching = requests.filter(request => request.url.endsWith(`?size=${size}`));
                const excess = matching.slice(0, Math.max(0, matching.length - IMAGE_LIMITS[size]));
                await Promise.all(excess.map(request => cache.delete(request)));
            }
            return true;
        } catch (_) {
            return false;
        }
    }

    async function clearImages() {
        try {
            return await window.caches.delete(IMAGE_CACHE);
        } catch (_) {
            return false;
        }
    }

    window.KakeiboLocalStore = { load, save, remove, prune, clear, getImage, putImage, removeImage, imageStamp };
})();
