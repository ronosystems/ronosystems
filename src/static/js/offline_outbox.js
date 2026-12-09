/**
 * RonoSystems Offline Outbox
 *
 * Responsibilities:
 *  - Queue sales/orders in IndexedDB when the network is down
 *  - Assign a local receipt number (e.g., DEV-123456-SALE-1)
 *  - Flush the queue to the server via Session-authenticated API
 *  - Cache products for offline POS usage
 *  - Cache receipt settings so offline receipts match the online template
 *  - Store cashier PINs for multi-cashier offline login
 *  - Trigger UI updates on sync status change
 */

(function () {
    if (typeof Dexie === 'undefined') {
        console.error('[Outbox] Dexie.js is not loaded. Offline mode disabled.');
        return;
    }

    // Helper to get CSRF token from cookies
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

    // Helper: SHA-256 hash (for PIN)
    async function sha256(message) {
        const msgBuffer = new TextEncoder().encode(message);
        const hashBuffer = await crypto.subtle.digest('SHA-256', msgBuffer);
        const hashArray = Array.from(new Uint8Array(hashBuffer));
        return hashArray.map(b => b.toString(16).padStart(2, '0')).join('');
    }

    // ==========================================
    // 1. DYNAMIC DB SETUP & SCHEMA REGISTRY
    // ==========================================
    const db = new Dexie('rono_offline');

    // Read the dynamic version injected by Django (fallback to 5 if missing)
    const dbVersion = parseInt(window.OFFLINE_DB_VERSION || 5, 10);

    // SCHEMA REGISTRY
    // When you upgrade to v6, add the 6: { ... } block below.
    // Dexie requires you to define the schema for EVERY version to ensure safe migrations.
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
        }
        // Example future upgrade:
        // 6: {
        //     outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id, local_receipt_number',
        //     meta: 'key',
        //     products: 'product_code',
        //     cashiers: 'pin_hash, user_id, name, is_active',
        //     shifts: '++id, cashier_id, start_time'
        // }
    };

    // Apply the schema dynamically
    db.version(dbVersion).stores(schemas[dbVersion] || schemas[5]);

    const getDeviceId = async () => {
        let deviceId = await db.meta.get('device_id');
        if (!deviceId) {
            const rand = Math.floor(100000 + Math.random() * 900000);
            deviceId = { key: 'device_id', value: 'DEV-' + rand };
            await db.meta.put(deviceId);
        }
        return deviceId.value;
    };

    const getNextLocalCounter = async (prefix = 'SALE') => {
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

        // Expose the DB instance so other pages (like pending-sync.html) can use it
        db: db,

        // ==========================================
        // PRODUCTS
        // ==========================================
        cacheProducts: async function (products) {
            try {
                await db.products.clear();
                await db.products.bulkPut(products);
                console.log(`[Outbox] Cached ${products.length} products for offline use.`);
            } catch (err) {
                console.error('[Outbox] Failed to cache products:', err);
            }
        },

        getCachedProducts: async function () {
            return await db.products.toArray();
        },

        // ==========================================
        // RECEIPT SETTINGS (drives offline receipt layout)
        // ==========================================
        cacheReceiptSettings: async function (settings) {
            try {
                if (!settings || typeof settings !== 'object') {
                    console.warn('[Outbox] cacheReceiptSettings called with invalid data.');
                    return;
                }
                await db.meta.put({
                    key: 'receipt_settings',
                    value: settings,
                    cached_at: new Date().toISOString()
                });
                console.log('[Outbox] Receipt settings cached.');
            } catch (err) {
                console.error('[Outbox] Failed to cache receipt settings:', err);
                throw err;
            }
        },

        getCachedReceiptSettings: async function () {
            try {
                const record = await db.meta.get('receipt_settings');
                return record ? record.value : null;
            } catch (err) {
                console.error('[Outbox] Failed to read cached receipt settings:', err);
                return null;
            }
        },

        // ==========================================
        // CASHIER PIN MANAGEMENT
        // ==========================================

        /**
         * Register a cashier's PIN.
         * Called after login (online) and after PIN setup.
         */
        registerCashier: async function (cashier) {
            try {
                const pinHash = await sha256(cashier.pin);
                await db.cashiers.put({
                    pin_hash: pinHash,
                    user_id: cashier.user_id,
                    name: cashier.name,
                    role: cashier.role || 'company_cashier',
                    branch_id: cashier.branch_id || null,
                    is_active: true,
                    created_at: new Date().toISOString()
                });
                console.log(`[Outbox] Registered cashier: ${cashier.name}`);
                return pinHash;
            } catch (err) {
                console.error('[Outbox] Failed to register cashier:', err);
                throw err;
            }
        },

        /**
         * Verify a PIN. Returns the cashier record if valid, null otherwise.
         */
        verifyPin: async function (pin) {
            try {
                const pinHash = await sha256(pin);
                const cashier = await db.cashiers.get(pinHash);
                if (cashier && cashier.is_active) {
                    // Store the active cashier's PIN hash in meta
                    await db.meta.put({ key: 'active_cashier_pin', value: pinHash });
                    console.log(`[Outbox] Unlocked by: ${cashier.name}`);
                    return cashier;
                }
                return null;
            } catch (err) {
                console.error('[Outbox] Failed to verify PIN:', err);
                return null;
            }
        },

        /**
         * Get the currently unlocked cashier.
         */
        getActiveCashier: async function () {
            try {
                const meta = await db.meta.get('active_cashier_pin');
                if (!meta || !meta.value) return null;
                return await db.cashiers.get(meta.value);
            } catch (err) {
                console.error('[Outbox] Failed to get active cashier:', err);
                return null;
            }
        },

        /**
         * Lock the terminal (clear the active cashier).
         */
        lockTerminal: async function () {
            try {
                await db.meta.delete('active_cashier_pin');
                console.log('[Outbox] Terminal locked');
                return true;
            } catch (err) {
                console.error('[Outbox] Failed to lock terminal:', err);
                return false;
            }
        },

        /**
         * List all registered cashiers (for admin view).
         */
        listCashiers: async function () {
            return await db.cashiers.where('is_active').equals(1).toArray();
        },

        /**
         * Deactivate a cashier (when they leave the company).
         */
        deactivateCashier: async function (pinHash) {
            const cashier = await db.cashiers.get(pinHash);
            if (cashier) {
                cashier.is_active = false;
                await db.cashiers.put(cashier);
                return true;
            }
            return false;
        },

        // ==========================================
        // SALES / ORDERS
        // ==========================================

        /**
         * Queues a sale or order with the active cashier's PIN attached.
         */
        queueSale: async function (payload, type = 'sale') {
            const deviceId = await getDeviceId();
            const prefix = type === 'order' ? 'ORD' : 'SALE';
            const counter = await getNextLocalCounter(prefix);
            const localReceipt = `${deviceId}-${prefix}-${counter}`;
            const clientUuid = crypto.randomUUID();

            // Get the active cashier's PIN hash (attribution)
            const activeCashier = await window.OfflineOutbox.getActiveCashier();
            const cashierPinId = activeCashier ? activeCashier.pin_hash : null;
            const cashierName = activeCashier ? activeCashier.name : 'Unknown';

            const record = {
                client_uuid: clientUuid,
                local_receipt_number: localReceipt,
                payload: payload,
                type: type,
                cashier_pin_id: cashierPinId,
                cashier_name: cashierName,
                status: 'pending',
                created_at: new Date().toISOString(),
                retries: 0
            };

            const id = await db.outbox.add(record);
            window.OfflineOutbox.flushOutbox();

            return {
                id: id,
                client_uuid: clientUuid,
                local_receipt_number: localReceipt,
                cashier_name: cashierName
            };
        },

        // ==========================================
        // SYNC
        // ==========================================
        flushOutbox: async function () {
            if (!navigator.onLine) return;

            const pending = await db.outbox.where('status').equals('pending').toArray();
            if (pending.length === 0) return;

            console.log(`[Outbox] Flushing ${pending.length} pending records...`);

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
                        // Attach cashier PIN for attribution
                        cashier_pin_id: item.cashier_pin_id || null,
                        cashier_name: item.cashier_name || null,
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
                        console.log(`[Outbox] Synced ${item.local_receipt_number} -> ${data.company_sale_id}`);

                        document.dispatchEvent(new CustomEvent('outbox:synced', {
                            detail: { local: item.local_receipt_number, server: data.company_sale_id }
                        }));
                    } else if (res.status >= 400 && res.status < 500) {
                        const errText = await res.text();
                        await db.outbox.update(item.id, {
                            status: 'failed',
                            error: errText
                        });
                        console.error(`[Outbox] Failed permanently: ${item.local_receipt_number}`, errText);
                    } else {
                        await db.outbox.update(item.id, {
                            retries: item.retries + 1
                        });
                    }
                } catch (err) {
                    await db.outbox.update(item.id, {
                        retries: item.retries + 1
                    });
                }
            }

            document.dispatchEvent(new Event('outbox:updated'));
        },

        getPendingCount: async function () {
            return await db.outbox.where('status').equals('pending').count();
        },

        // ==========================================
        // SYNCED-SALE LOOKUPS (for re-print of official receipt)
        // ==========================================

        /**
         * Look up a synced sale by its offline receipt number.
         * Returns { status, server_sale_id, server_sale_number, ... } or null.
         */
        getSyncedSaleByLocalReceipt: async function (localReceipt) {
            try {
                const record = await db.outbox
                    .where('local_receipt_number').equals(localReceipt)
                    .first();
                if (!record) return null;
                return {
                    status: record.status,
                    local_receipt_number: record.local_receipt_number,
                    server_sale_id: record.server_sale_id || null,
                    server_sale_number: record.server_sale_number || null,
                    cashier_name: record.cashier_name || null,
                    created_at: record.created_at || null,
                    synced_at: record.synced_at || null
                };
            } catch (err) {
                console.error('[Outbox] Lookup failed:', err);
                return null;
            }
        },

        /**
         * List the most recent synced offline sales.
         * Used by the Pending/Offline Sales tab to show re-printable receipts.
         */
        listSyncedOfflineSales: async function (limit = 50) {
            try {
                const rows = await db.outbox
                    .where('status').equals('synced')
                    .reverse()
                    .limit(limit)
                    .toArray();
                return rows.map(r => ({
                    local_receipt_number: r.local_receipt_number,
                    server_sale_id: r.server_sale_id || null,
                    server_sale_number: r.server_sale_number || null,
                    cashier_name: r.cashier_name || null,
                    created_at: r.created_at || null,
                    synced_at: r.synced_at || null,
                    total: ((r.payload && r.payload.items) || []).reduce(
                        (sum, i) => sum + (parseFloat(i.price) * parseInt(i.quantity, 10)),
                        0
                    )
                }));
            } catch (err) {
                console.error('[Outbox] listSyncedOfflineSales failed:', err);
                return [];
            }
        }
    };

    // ==========================================
    // 3. AUTO-FLUSH TRIGGERS
    // ==========================================
    window.addEventListener('online', () => {
        console.log('[Outbox] Network restored. Flushing...');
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

    // ==========================================
    // 4. DEBUG EXPORTS (optional, handy in DevTools)
    // ==========================================
    window.OfflineOutbox._sha256 = sha256;
    window.OfflineOutbox._getDeviceId = getDeviceId;

})();