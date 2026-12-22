/**
 * RonoSystems Offline Outbox - FULL POS EDITION (v2.9 - Complete Version Chain)
 *
 * Responsibilities:
 *  - Queue sales/orders in IndexedDB when the network is down
 *  - Assign a local receipt number (e.g., DEV-123456-SALE-1)
 *  - Flush the queue to the server via Session-authenticated API
 *  - Cache products, customers, branches, and receipt settings for offline usage
 *  - Store cashier PINs for multi-cashier offline login (Manager preload)
 *  - Maintain a local history of sales (Today's Sales) and Drafts (Held Carts)
 *  - Trigger UI updates on sync status change
 *
 * FIXES IN v2.9:
 *  - THE ACTUAL BUG: Dexie requires EVERY schema version to be registered
 *    in ascending order via db.version(n).stores(...). Previously only the
 *    target version was registered, so when the browser had an older DB
 *    (e.g. v5) and the code opened at v8, Dexie could not compute a valid
 *    migration path and IDBFactory.open() received an invalid version →
 *    "Value is outside the 'unsigned long long' value range".
 *  - All known versions (4,5,6,7,8) are now registered in order.
 *  - dbReady resolves to db.verno (the actual opened version).
 *  - getInstalledVersion() validates and floors the read version.
 *
 * FIXES IN v2.8:
 *  - IndexedDB version strictly validated as positive integer.
 *
 * FIXES IN v2.7:
 *  - DB VERSION is dynamic and never opens lower than the installed version.
 *
 * FIXES IN v2.6:
 *  - DB SCHEMA migration: v7 drops cashiers (old PK pin_hash), v8 recreates
 *    cashiers with new PK user_id.
 */

(function () {
    if (typeof Dexie === 'undefined') {
        console.error('[Outbox] Dexie.js is not loaded. Offline mode disabled.');
        return;
    }

    // ==========================================
    // 0. CRYPTO POLYFILLS (For non-HTTPS/Localhost)
    // ==========================================

    function generateUUID() {
        if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
            try {
                return crypto.randomUUID();
            } catch (e) {
                // Fall through to polyfill
            }
        }
        return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function(c) {
            const r = Math.random() * 16 | 0, v = c === 'x' ? r : (r & 0x3 | 0x8);
            return v.toString(16);
        });
    }

    async function verifyPbkdf2(pin, djangoHash) {
        if (!djangoHash) return false;
        const parts = djangoHash.split('$');
        if (parts.length !== 4 || parts[0] !== 'pbkdf2_sha256') return false;

        const iterations = parseInt(parts[1], 10);
        const salt = parts[2];
        const originalHash = parts[3];

        try {
            const enc = new TextEncoder();
            const passwordBuffer = enc.encode(pin);
            const saltBuffer = enc.encode(salt);

            if (!crypto || !crypto.subtle) {
                console.warn('[Outbox] crypto.subtle is not available.');
                return false;
            }

            const baseKey = await crypto.subtle.importKey(
                'raw', passwordBuffer, { name: 'PBKDF2' }, false, ['deriveBits']
            );

            const derivedBits = await crypto.subtle.deriveBits(
                { name: 'PBKDF2', salt: saltBuffer, iterations: iterations, hash: 'SHA-256' },
                baseKey,
                256
            );

            const hashArray = Array.from(new Uint8Array(derivedBits));
            const derivedHashBase64 = btoa(String.fromCharCode.apply(null, hashArray));
            return derivedHashBase64 === originalHash;
        } catch (e) {
            console.error('[Outbox] PBKDF2 hashing error:', e);
            return false;
        }
    }

    function getCsrfToken() {
        let cookieValue = null;
        if (document.cookie && document.cookie !== '') {
            const cookies = document.cookie.split(';');
            for (let i = 0; i < cookies.length; i++) {
                const cookie = cookies[i].trim();
                if (cookie.substring(0, 10) === ('csrftoken=')) {
                    cookieValue = decodeURIComponent(cookie.substring(10));
                    break;
                }
            }
        }
        return cookieValue;
    }

    function getPosCompanyId() {
        if (window.POS_COMPANY_ID) return window.POS_COMPANY_ID;
        const el = document.getElementById('posContainer');
        if (el && el.dataset.companyId) return el.dataset.companyId;
        const lockEl = document.getElementById('lockScreen');
        if (lockEl && lockEl.dataset.companyId) return lockEl.dataset.companyId;
        return null;
    }

    // ==========================================
    // 1. DYNAMIC DB SETUP & SCHEMA REGISTRY
    // ==========================================
    const DB_NAME = 'rono_offline';

    // Requested version comes from the template (Django setting).
    // This must only ever INCREASE when the schema changes.
    const _rawRequested = window.OFFLINE_DB_VERSION;
    const requestedVersion = (function () {
        const n = parseInt(_rawRequested, 10);
        if (!Number.isFinite(n) || n < 1) return 8;
        return Math.floor(n);
    })();

    (function warnOnVersionRegression() {
        try {
            const last = parseInt(localStorage.getItem('offline_db_last_version') || '0', 10);
            if (last && requestedVersion < last) {
                console.warn('[Outbox] OFFLINE_DB_VERSION decreased from', last, 'to', requestedVersion);
            }
            localStorage.setItem('offline_db_last_version', String(Math.max(last || 0, requestedVersion)));
        } catch (e) { /* ignore */ }
    })();

    // Schemas keyed by version. Every known version MUST be registered on
    // the Dexie instance in ascending order (see initDatabase below).
    const schemas = {
        4: {
            outbox: '++id, client_uuid, status, created_at, type',
            meta: 'key',
            products: 'product_code'
        },
        5: {
            outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id',
            meta: 'key',
            products: 'product_code',
            cashiers: 'pin_hash, user_id, name, is_active'
        },
        6: {
            outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id, local_receipt_number',
            meta: 'key',
            products: 'product_code, name, category',
            cashiers: 'pin_hash, user_id, name, is_active',
            customers: 'phone, name, email, loyalty_points',
            local_sales: '++id, receipt_number, sale_date, total, payment_method, customer_phone, sync_status',
            drafts: '++id, draft_id, customer_name, customer_phone, created_at',
            branches: 'id, name',
            price_checks: '++id, query, result, timestamp'
        },
        // v7: Drop old cashiers table (old PK pin_hash) so v8 can recreate it.
        7: {
            outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id, local_receipt_number',
            meta: 'key',
            products: 'product_code, name, category',
            cashiers: null,
            customers: 'phone, name, email, loyalty_points',
            local_sales: '++id, receipt_number, sale_date, total, payment_method, customer_phone, sync_status',
            drafts: '++id, draft_id, customer_name, customer_phone, created_at',
            branches: 'id, name',
            price_checks: '++id, query, result, timestamp'
        },
        // v8: Recreate cashiers with new PK user_id.
        8: {
            outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id, local_receipt_number',
            meta: 'key',
            products: 'product_code, name, category',
            cashiers: 'user_id, pin_hash, name, is_active',
            customers: 'phone, name, email, loyalty_points',
            local_sales: '++id, receipt_number, sale_date, total, payment_method, customer_phone, sync_status',
            drafts: '++id, draft_id, customer_name, customer_phone, created_at',
            branches: 'id, name',
            price_checks: '++id, query, result, timestamp'
        }
    };

    const knownVersions = Object.keys(schemas).map(Number).sort((a, b) => a - b);
    const maxKnownSchemaVersion = knownVersions[knownVersions.length - 1];

    // Read the currently installed IndexedDB version WITHOUT opening via Dexie.
    // Returns a validated positive integer or 0.
    function getInstalledVersion(dbName) {
        return new Promise((resolve) => {
            try {
                if (!window.indexedDB) { resolve(0); return; }
                const req = indexedDB.open(dbName);
                req.onupgradeneeded = () => {
                    try { req.transaction.abort(); } catch (e) {}
                };
                req.onsuccess = () => {
                    let safe = 0;
                    try {
                        const v = req.result && req.result.version;
                        const n = Number(v);
                        if (Number.isFinite(n) && n > 0) safe = Math.floor(n);
                    } catch (e) { safe = 0; }
                    try { req.result.close(); } catch (e) {}
                    resolve(safe);
                };
                req.onerror = () => resolve(0);
                req.onblocked = () => resolve(0);
            } catch (e) { resolve(0); }
        });
    }

    // Build a fresh Dexie instance configured with EVERY known version in
    // ascending order. Dexie uses the full chain to compute migrations.
    function buildDexie() {
        const instance = new Dexie(DB_NAME);
        for (const v of knownVersions) {
            instance.version(v).stores(schemas[v]);
        }
        return instance;
    }

    // Initialize the DB once, with the full version chain registered.
    let _dbReadyResolve, _dbReadyReject;
    const dbReady = new Promise((resolve, reject) => {
        _dbReadyResolve = resolve;
        _dbReadyReject = reject;
    });

    let db = buildDexie();
    // Ensure the top-level `db` reference matches what's used everywhere.
    // (Public API closures reference `db` directly.)

    (async function initDatabase() {
        try {
            const installed = await getInstalledVersion(DB_NAME);
            const targetVersion = Math.max(installed, requestedVersion, 1);
            const safeTarget = Math.min(Math.floor(targetVersion), Number.MAX_SAFE_INTEGER);

            console.log('[Outbox] DB versions:', {
                installed,
                requested: requestedVersion,
                target: safeTarget,
                known: knownVersions
            });

            // Dexie will open at the highest registered version, which must be
            // >= installed (otherwise VersionError). Our registered chain ends at
            // maxKnownSchemaVersion; if `safeTarget` > maxKnownSchemaVersion we
            // open at maxKnownSchemaVersion (graceful fallback).
            const effectiveTop = Math.max(maxKnownSchemaVersion, installed);
            if (!knownVersions.includes(effectiveTop)) {
                // Installed version is newer than anything we know — register a
                // synthetic version at effectiveTop using the highest known schema.
                db.close();
                db = new Dexie(DB_NAME);
                for (const v of knownVersions) {
                    db.version(v).stores(schemas[v]);
                }
                db.version(effectiveTop).stores(schemas[maxKnownSchemaVersion]);
            }

            await db.open();

            console.log('[Outbox] DB ready at version', db.verno);
            _dbReadyResolve(db.verno);
        } catch (err) {
            console.error('[Outbox] DB init failed:', err);
            _dbReadyReject(err);
        }
    })();

    const getDeviceId = async () => {
        await dbReady;
        let deviceId = await db.meta.get('device_id');
        if (!deviceId) {
            const rand = Math.floor(100000 + Math.random() * 900000);
            deviceId = { key: 'device_id', value: 'DEV-' + rand };
            await db.meta.put(deviceId);
        }
        return deviceId.value;
    };

    const getNextLocalCounter = async (prefix = 'SALE') => {
        await dbReady;
        const counterKey = prefix === 'ORD' ? 'local_counter_ord' : 'local_counter_sale';
        let counter = await db.meta.get(counterKey);
        let next = counter ? counter.value + 1 : 1;
        await db.meta.put({ key: counterKey, value: next });
        return next;
    };

    // ==========================================
    // 2. PUBLIC API
    // ==========================================
    window.OfflineOutbox = {

        get db() { return db; },

        // Expose the init promise so callers can await if needed
        ready: dbReady,

        cacheProducts: async function (products) {
            await dbReady;
            try {
                await db.products.clear();
                await db.products.bulkPut(products);
                console.log(`[Outbox] Cached ${products.length} products for offline use.`);
            } catch (err) {
                console.error('[Outbox] Failed to cache products:', err);
            }
        },

        getCachedProducts: async function () {
            await dbReady;
            return await db.products.toArray();
        },

        searchProducts: async function (query) {
            await dbReady;
            const q = String(query || '').toLowerCase();
            return await db.products.filter(p =>
                (p.name && p.name.toLowerCase().includes(q)) ||
                (p.product_code && p.product_code.toLowerCase().includes(q))
            ).toArray();
        },

        cacheCustomers: async function (customers) {
            await dbReady;
            try {
                await db.customers.clear();
                await db.customers.bulkPut(customers);
                console.log(`[Outbox] Cached ${customers.length} customers.`);
            } catch (err) {
                console.error('[Outbox] Failed to cache customers:', err);
            }
        },

        getCachedCustomers: async function () {
            await dbReady;
            return await db.customers.toArray();
        },

        getCustomerByPhone: async function (phone) {
            await dbReady;
            return await db.customers.get(phone);
        },

        cacheBranches: async function (branches) {
            await dbReady;
            try {
                await db.branches.clear();
                await db.branches.bulkPut(branches);
            } catch (err) {
                console.error('[Outbox] Failed to cache branches:', err);
            }
        },

        getCachedBranches: async function () {
            await dbReady;
            return await db.branches.toArray();
        },

        cacheReceiptSettings: async function (settings) {
            await dbReady;
            try {
                if (!settings || typeof settings !== 'object') return;
                await db.meta.put({
                    key: 'receipt_settings',
                    value: settings,
                    cached_at: new Date().toISOString()
                });
            } catch (err) {
                console.error('[Outbox] Failed to cache receipt settings:', err);
            }
        },

        getCachedReceiptSettings: async function () {
            await dbReady;
            try {
                const record = await db.meta.get('receipt_settings');
                return record ? record.value : null;
            } catch (err) {
                return null;
            }
        },

        registerCashier: async function (cashier) {
            await dbReady;
            try {
                let pinHash = cashier.pin_hash;
                if (!pinHash) {
                    console.warn('[Outbox] registerCashier: No pin_hash provided. Offline login might fail until preload.');
                    return null;
                }

                await db.cashiers.put({
                    user_id: cashier.user_id,
                    pin_hash: pinHash,
                    name: cashier.name,
                    role: cashier.role || 'company_cashier',
                    branch_id: cashier.branch_id || null,
                    branch_name: cashier.branch_name || null,
                    company_id: cashier.company_id || getPosCompanyId(),
                    is_active: true,
                    created_at: new Date().toISOString()
                });
                return pinHash;
            } catch (err) {
                console.error('[Outbox] Failed to register cashier:', err);
                throw err;
            }
        },

        saveAllCashiers: async function (cashiers) {
            await dbReady;
            try {
                if (!cashiers || cashiers.length === 0) {
                    return 0;
                }
                await db.cashiers.clear();
                const rows = cashiers.map(c => ({
                    user_id: c.user_id,
                    pin_hash: c.pin_hash,
                    name: c.name,
                    role: c.role || 'company_cashier',
                    branch_id: c.branch_id || null,
                    branch_name: c.branch_name || null,
                    company_id: c.company_id || null,
                    is_active: true,
                    created_at: new Date().toISOString()
                }));
                await db.cashiers.bulkPut(rows);
                await db.meta.put({ key: 'cashiers_preloaded_at', value: new Date().toISOString() });
                await db.meta.put({ key: 'cashiers_preloaded_count', value: rows.length });
                return rows.length;
            } catch (err) {
                console.error('[Outbox] saveAllCashiers failed:', err);
                throw err;
            }
        },

        getAllCashiers: async function () {
            await dbReady;
            return await db.cashiers.toArray();
        },

        getPreloadedAt: async function () {
            await dbReady;
            try {
                const rec = await db.meta.get('cashiers_preloaded_at');
                return rec ? rec.value : null;
            } catch (e) { return null; }
        },

        verifyPin: async function (pin, companyId) {
            await dbReady;
            try {
                const digits = String(pin || '').replace(/\D/g, '');
                if (digits.length !== 4) return null;

                const allCashiers = await db.cashiers.toArray();
                if (allCashiers.length === 0) return null;

                for (const cashier of allCashiers) {
                    if (!cashier.is_active || !cashier.pin_hash) continue;

                    const isMatch = await verifyPbkdf2(digits, cashier.pin_hash);
                    if (isMatch) {
                        await db.meta.put({ key: 'active_cashier_id', value: cashier.user_id });
                        return cashier;
                    }
                }
                return null;
            } catch (err) {
                console.error('[Outbox] Failed to verify PIN:', err);
                return null;
            }
        },

        getActiveCashier: async function () {
            await dbReady;
            try {
                const meta = await db.meta.get('active_cashier_id');
                if (!meta || !meta.value) return null;
                return await db.cashiers.get(meta.value);
            } catch (err) {
                return null;
            }
        },

        lockTerminal: async function () {
            await dbReady;
            try {
                await db.meta.delete('active_cashier_id');
                return true;
            } catch (err) {
                return false;
            }
        },

        saveLocalSale: async function (saleData) {
            await dbReady;
            try {
                if (!saleData.sale_date) {
                    saleData.sale_date = new Date().toISOString();
                }

                let safeTotal = parseFloat(saleData.total);
                if (isNaN(safeTotal)) {
                    safeTotal = 0;
                }

                if (safeTotal === 0 && saleData.items && saleData.items.length > 0) {
                    safeTotal = saleData.items.reduce((sum, item) => sum + (parseFloat(item.price) * parseInt(item.quantity)), 0);
                }

                let safeReceipt = saleData.receipt_number || ('LOCAL-' + Date.now());
                const id = await db.local_sales.add({
                    receipt_number: safeReceipt,
                    sale_date: saleData.sale_date,
                    total: safeTotal,
                    payment_method: saleData.payment_method || 'cash',
                    customer_name: saleData.customer_name || 'Walk-in',
                    customer_phone: saleData.customer_phone || '',
                    sync_status: saleData.sync_status || 'synced',
                    payload: saleData.items || [],
                    cashier_name: saleData.cashier_name || 'Unknown'
                });
                return id;
            } catch (err) {
                console.error('[Outbox] Failed to save local sale:', err);
            }
        },

        markLocalSaleSynced: async function (localReceiptNumber) {
            await dbReady;
            try {
                const sale = await db.local_sales.where('receipt_number').equals(localReceiptNumber).first();
                if (sale) {
                    await db.local_sales.update(sale.id, { sync_status: 'synced' });
                }
            } catch (err) {
                console.error('[Outbox] Failed to mark sale synced:', err);
            }
        },

        getTodaySales: async function () {
            await dbReady;
            try {
                const today = new Date().toISOString().split('T')[0];
                return await db.local_sales
                    .where('sale_date')
                    .startsWithIgnoreCase(today)
                    .reverse()
                    .toArray();
            } catch (err) {
                console.error('[Outbox] Failed to get today sales:', err);
                return [];
            }
        },

        saveDraft: async function (draftData) {
            await dbReady;
            try {
                const draftId = draftData.draft_id || generateUUID();
                await db.drafts.put({
                    draft_id: draftId,
                    customer_name: draftData.customer_name || 'Walk-in',
                    customer_phone: draftData.customer_phone || '',
                    created_at: new Date().toISOString(),
                    payload: draftData.cart
                });
                return draftId;
            } catch (err) {
                console.error('[Outbox] Failed to save draft:', err);
                throw err;
            }
        },

        getDrafts: async function () {
            await dbReady;
            return await db.drafts.reverse().toArray();
        },

        deleteDraft: async function (draftId) {
            await dbReady;
            await db.drafts.where('draft_id').equals(draftId).delete();
        },

        queueSale: async function (payload, type = 'sale') {
            await dbReady;
            const deviceId = await getDeviceId();
            const prefix = type === 'order' ? 'ORD' : 'SALE';
            const counter = await getNextLocalCounter(prefix);
            const localReceipt = `${deviceId}-${prefix}-${counter}`;
            const clientUuid = generateUUID();

            const activeCashier = await window.OfflineOutbox.getActiveCashier();
            const cashierPinId = activeCashier ? activeCashier.pin_hash : null;
            const cashierName = activeCashier ? activeCashier.name : 'Unknown';
            const cashierUserId = activeCashier ? activeCashier.user_id : (payload.cashier_user_id || null);
            const companyId = activeCashier ? activeCashier.company_id : (payload.company_id || getPosCompanyId());

            let safeTotal = parseFloat(payload.total);
            if (isNaN(safeTotal) || safeTotal === 0) {
                if (payload.items && payload.items.length > 0) {
                    safeTotal = payload.items.reduce((sum, item) => sum + (parseFloat(item.price) * parseInt(item.quantity)), 0);
                }
            }
            if (isNaN(safeTotal)) safeTotal = 0;

            const record = {
                client_uuid: clientUuid,
                local_receipt_number: localReceipt,
                payload: payload,
                type: type,
                cashier_pin_id: cashierPinId,
                cashier_name: cashierName,
                cashier_user_id: cashierUserId,
                company_id: companyId,
                status: 'pending',
                created_at: new Date().toISOString(),
                retries: 0
            };

            const id = await db.outbox.add(record);

            await window.OfflineOutbox.saveLocalSale({
                receipt_number: localReceipt,
                sale_date: new Date().toISOString(),
                total: safeTotal,
                payment_method: payload.payment_method || 'cash',
                customer_name: payload.customer_name || 'Walk-in',
                customer_phone: payload.customer_phone || '',
                cashier_name: cashierName,
                sync_status: 'pending',
                items: payload.items
            });

            window.OfflineOutbox.flushOutbox();

            return {
                id: id,
                client_uuid: clientUuid,
                local_receipt_number: localReceipt,
                cashier_name: cashierName
            };
        },

        flushOutbox: async function () {
            await dbReady;
            if (!navigator.onLine) return;

            const pending = await db.outbox.where('status').equals('pending').toArray();
            if (pending.length === 0) return;

            const csrfToken = getCsrfToken();

            for (const item of pending) {
                try {
                    const endpoint = item.type === 'order'
                        ? '/api/epa_shop/orders/sync/'
                        : '/api/epa_shop/sales/sync/';

                    let syncPayload = {
                        client_uuid: item.client_uuid,
                        local_receipt_number: item.local_receipt_number,
                        sale_date: item.created_at,
                        branch_id: item.payload.branch_id,
                        customer_name: item.payload.customer_name || 'Walk-in Customer',
                        customer_phone: item.payload.customer_phone || '',
                        customer_email: item.payload.customer_email || '',
                        payment_method: item.payload.payment_method || 'cash',
                        payment_reference: item.payload.payment_reference || null,
                        cashier_pin_id: item.cashier_pin_id || null,
                        cashier_name: item.cashier_name || null,
                        cashier_user_id: item.cashier_user_id || item.payload.cashier_user_id || null,
                        company_id: item.company_id || item.payload.company_id || null,
                        items: item.payload.items.map(i => ({
                            product_kind: i.product_kind || 'accessory',
                            product_code: i.product_code,
                            unit_identifier: i.unit_identifier || null,
                            quantity: parseInt(i.quantity, 10),
                            price: parseFloat(i.price)
                        }))
                    };

                    if (item.type === 'order') {
                        syncPayload.payment_mode = item.payload.payment_mode || 'now';
                    } else {
                        syncPayload.payment_status = item.payload.payment_status || 'paid';
                    }

                    const res = await fetch(endpoint, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-CSRFToken': csrfToken
                        },
                        body: JSON.stringify(syncPayload)
                    });

                    if (res.ok) {
                        const data = await res.json();
                        await db.outbox.update(item.id, {
                            status: 'synced',
                            server_sale_id: data.id,
                            server_sale_number: data.company_sale_id,
                            synced_at: new Date().toISOString()
                        });

                        await window.OfflineOutbox.markLocalSaleSynced(item.local_receipt_number);

                        document.dispatchEvent(new CustomEvent('outbox:synced', {
                            detail: { local: item.local_receipt_number, server: data.company_sale_id }
                        }));
                    } else if (res.status >= 400 && res.status < 500) {
                        const errText = await res.text();
                        await db.outbox.update(item.id, {
                            status: 'failed',
                            error: errText
                        });
                    } else {
                        await db.outbox.update(item.id, {
                            retries: item.retries + 1
                        });
                    }
                } catch (err) {
                    console.error('[Outbox] Flush error:', err);
                    await db.outbox.update(item.id, {
                        retries: item.retries + 1
                    });
                }
            }

            document.dispatchEvent(new Event('outbox:updated'));
        },

        getPendingCount: async function () {
            await dbReady;
            return await db.outbox.where('status').equals('pending').count();
        },

        cleanupOldRecords: async function (daysToKeep = 7) {
            await dbReady;
            try {
                const cutoff = new Date();
                cutoff.setDate(cutoff.getDate() - daysToKeep);
                const cutoffStr = cutoff.toISOString();

                await db.outbox
                    .where('status').equals('synced')
                    .and(item => item.synced_at < cutoffStr)
                    .delete();

                await db.local_sales
                    .where('sync_status').equals('synced')
                    .and(item => item.sale_date < cutoffStr)
                    .delete();

            } catch (err) {
                console.error('[Outbox] Cleanup failed:', err);
            }
        }
    };

    // ==========================================
    // 3. AUTO-FLUSH TRIGGERS
    // ==========================================
    window.addEventListener('online', () => {
        window.OfflineOutbox.flushOutbox();
    });

    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
            window.OfflineOutbox.flushOutbox();
        }
    });

    setInterval(() => {
        window.OfflineOutbox.flushOutbox();
    }, 60000);

    setInterval(() => {
        window.OfflineOutbox.cleanupOldRecords(7);
    }, 24 * 60 * 60 * 1000);

    // ==========================================
    // 4. DEBUG EXPORTS
    // ==========================================
    window.OfflineOutbox._generateUUID = generateUUID;
    window.OfflineOutbox._verifyPbkdf2 = verifyPbkdf2;
    window.OfflineOutbox._getDeviceId = getDeviceId;
    window.OfflineOutbox._getPosCompanyId = getPosCompanyId;
    window.OfflineOutbox._dbReady = dbReady;
    window.OfflineOutbox._getInstalledVersion = getInstalledVersion;
    window.OfflineOutbox._buildDexie = buildDexie;

})();