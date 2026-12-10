/**
 * RonoSystems Offline Outbox - FULL POS EDITION
 *
 * Responsibilities:
 *  - Queue sales/orders in IndexedDB when the network is down
 *  - Assign a local receipt number (e.g., DEV-123456-SALE-1)
 *  - Flush the queue to the server via Session-authenticated API
 *  - Cache products, customers, branches, and receipt settings for offline usage
 *  - Store cashier PINs for multi-cashier offline login
 *  - Maintain a local history of sales (Today's Sales) and Drafts (Held Carts)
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

    // Read the dynamic version injected by Django (fallback to 6 if missing)
    const dbVersion = parseInt(window.OFFLINE_DB_VERSION || 6, 10);

    // SCHEMA REGISTRY
    // You must define the schema for EVERY version to ensure safe migrations.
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
            // v6 - Full POS Upgrade
            outbox: '++id, client_uuid, status, created_at, type, cashier_pin_id, local_receipt_number',
            meta: 'key',
            products: 'product_code, name, category', // Added indexes for faster search
            cashiers: 'pin_hash, user_id, name, is_active',
            customers: 'phone, name, email, loyalty_points', // NEW: Customer Directory
            local_sales: '++id, receipt_number, sale_date, total, payment_method, customer_phone, sync_status', // NEW: Today's Sales Cache
            drafts: '++id, draft_id, customer_name, customer_phone, created_at', // NEW: Held Carts
            branches: 'id, name', // NEW: Branch Cache
            price_checks: '++id, query, result, timestamp' // NEW: Recent Price Checks
        }
    };

    // Apply the schema dynamically
    db.version(dbVersion).stores(schemas[dbVersion] || schemas[6]);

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

        searchProducts: async function (query) {
            // Simple local search
            const q = query.toLowerCase();
            return await db.products.filter(p => 
                (p.name && p.name.toLowerCase().includes(q)) || 
                (p.product_code && p.product_code.toLowerCase().includes(q))
            ).toArray();
        },

        // ==========================================
        // CUSTOMERS (NEW)
        // ==========================================
        cacheCustomers: async function (customers) {
            try {
                await db.customers.clear();
                await db.customers.bulkPut(customers);
                console.log(`[Outbox] Cached ${customers.length} customers.`);
            } catch (err) {
                console.error('[Outbox] Failed to cache customers:', err);
            }
        },

        getCachedCustomers: async function () {
            return await db.customers.toArray();
        },

        getCustomerByPhone: async function (phone) {
            return await db.customers.get(phone);
        },

        // ==========================================
        // BRANCHES (NEW)
        // ==========================================
        cacheBranches: async function (branches) {
            try {
                await db.branches.clear();
                await db.branches.bulkPut(branches);
            } catch (err) {
                console.error('[Outbox] Failed to cache branches:', err);
            }
        },

        getCachedBranches: async function () {
            return await db.branches.toArray();
        },

        // ==========================================
        // RECEIPT SETTINGS
        // ==========================================
        cacheReceiptSettings: async function (settings) {
            try {
                if (!settings || typeof settings !== 'object') return;
                await db.meta.put({
                    key: 'receipt_settings',
                    value: settings,
                    cached_at: new Date().toISOString()
                });
                console.log('[Outbox] Receipt settings cached.');
            } catch (err) {
                console.error('[Outbox] Failed to cache receipt settings:', err);
            }
        },

        getCachedReceiptSettings: async function () {
            try {
                const record = await db.meta.get('receipt_settings');
                return record ? record.value : null;
            } catch (err) {
                return null;
            }
        },

        // ==========================================
        // CASHIER PIN MANAGEMENT
        // ==========================================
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

        verifyPin: async function (pin) {
            try {
                const pinHash = await sha256(pin);
                const cashier = await db.cashiers.get(pinHash);
                if (cashier && cashier.is_active) {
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

        getActiveCashier: async function () {
            try {
                const meta = await db.meta.get('active_cashier_pin');
                if (!meta || !meta.value) return null;
                return await db.cashiers.get(meta.value);
            } catch (err) {
                return null;
            }
        },

        lockTerminal: async function () {
            try {
                await db.meta.delete('active_cashier_pin');
                return true;
            } catch (err) {
                return false;
            }
        },

        // ==========================================
        // LOCAL SALES (For Today's Sales Tab)
        // ==========================================
        
        /**
         * Saves a completed sale to the local database.
         * Call this EVERY time a sale is completed (online or offline).
         */
        saveLocalSale: async function (saleData) {
            try {
                // Ensure sale_date is a string for indexing
                if (!saleData.sale_date) {
                    saleData.sale_date = new Date().toISOString();
                }
                
                // Add to local_sales table
                const id = await db.local_sales.add({
                    receipt_number: saleData.receipt_number,
                    sale_date: saleData.sale_date,
                    total: parseFloat(saleData.total),
                    payment_method: saleData.payment_method || 'cash',
                    customer_name: saleData.customer_name || 'Walk-in',
                    customer_phone: saleData.customer_phone || '',
                    sync_status: saleData.sync_status || 'synced', // 'synced' or 'pending'
                    payload: saleData.items || [],
                    cashier_name: saleData.cashier_name || 'Unknown'
                });
                return id;
            } catch (err) {
                console.error('[Outbox] Failed to save local sale:', err);
            }
        },

        /**
         * Updates the sync status of a local sale when it gets pushed to the server.
         */
        markLocalSaleSynced: async function (localReceiptNumber) {
            try {
                const sale = await db.local_sales.where('receipt_number').equals(localReceiptNumber).first();
                if (sale) {
                    await db.local_sales.update(sale.id, { sync_status: 'synced' });
                }
            } catch (err) {
                console.error('[Outbox] Failed to mark sale synced:', err);
            }
        },

        /**
         * Retrieves all sales for a specific date (defaults to today).
         * Used by the "Today's Sales" tab.
         */
        getTodaySales: async function () {
            try {
                const today = new Date().toISOString().split('T')[0]; // YYYY-MM-DD
                // Use startWith to match any time on that day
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

        // ==========================================
        // DRAFTS / HELD CARTS
        // ==========================================
        saveDraft: async function (draftData) {
            try {
                const draftId = draftData.draft_id || crypto.randomUUID();
                await db.drafts.put({
                    draft_id: draftId,
                    customer_name: draftData.customer_name || 'Walk-in',
                    customer_phone: draftData.customer_phone || '',
                    created_at: new Date().toISOString(),
                    payload: draftData.cart // The full cart array
                });
                return draftId;
            } catch (err) {
                console.error('[Outbox] Failed to save draft:', err);
                throw err;
            }
        },

        getDrafts: async function () {
            return await db.drafts.reverse().toArray();
        },

        deleteDraft: async function (draftId) {
            await db.drafts.where('draft_id').equals(draftId).delete();
        },

        // ==========================================
        // SALES / ORDERS (OUTBOX)
        // ==========================================
        queueSale: async function (payload, type = 'sale') {
            const deviceId = await getDeviceId();
            const prefix = type === 'order' ? 'ORD' : 'SALE';
            const counter = await getNextLocalCounter(prefix);
            const localReceipt = `${deviceId}-${prefix}-${counter}`;
            const clientUuid = crypto.randomUUID();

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
            
            // Also save to local_sales immediately so it shows in "Today's Sales"
            // even before it syncs to the server.
            await window.OfflineOutbox.saveLocalSale({
                receipt_number: localReceipt,
                sale_date: new Date().toISOString(),
                total: payload.total || 0,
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
                        
                        // Update the local_sales table to mark it as synced
                        await window.OfflineOutbox.markLocalSaleSynced(item.local_receipt_number);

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
        // CLEANUP (Prevent DB from growing forever)
        // ==========================================
        cleanupOldRecords: async function (daysToKeep = 7) {
            try {
                const cutoff = new Date();
                cutoff.setDate(cutoff.getDate() - daysToKeep);
                const cutoffStr = cutoff.toISOString();

                // Delete synced outbox records older than X days
                await db.outbox
                    .where('status').equals('synced')
                    .and(item => item.synced_at < cutoffStr)
                    .delete();

                // Delete synced local sales older than X days
                await db.local_sales
                    .where('sync_status').equals('synced')
                    .and(item => item.sale_date < cutoffStr)
                    .delete();

                console.log(`[Outbox] Cleaned up records older than ${daysToKeep} days.`);
            } catch (err) {
                console.error('[Outbox] Cleanup failed:', err);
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

    // Flush every 60 seconds
    setInterval(() => {
        window.OfflineOutbox.flushOutbox();
    }, 60000);

    // Run cleanup once a day
    setInterval(() => {
        window.OfflineOutbox.cleanupOldRecords(7);
    }, 24 * 60 * 60 * 1000);

    // ==========================================
    // 4. DEBUG EXPORTS
    // ==========================================
    window.OfflineOutbox._sha256 = sha256;
    window.OfflineOutbox._getDeviceId = getDeviceId;

})();