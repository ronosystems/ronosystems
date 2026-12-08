/**
 * RonoSystems Offline Outbox
 * 
 * Responsibilities:
 *  - Queue sales/orders in IndexedDB when the network is down
 *  - Assign a local receipt number (e.g., DEV-123456-SALE-1)
 *  - Flush the queue to the server via Session-authenticated API
 *  - Cache products for offline POS usage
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

    // ==========================================
    // 1. DB SETUP
    // ==========================================
    const db = new Dexie('rono_offline');
    // NOTE: Bumped to version 3 to fix the schema diff warning when adding 'type'
    db.version(3).stores({
        outbox: '++id, client_uuid, status, created_at, type',
        meta: 'key',
        products: 'product_code'
    });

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

        /**
         * Queues a sale or order.
         * @param {Object} payload - The exact JSON you would send to the server.
         * @param {string} type - 'sale' or 'order'
         * @returns {Promise<Object>} The offline metadata (uuid, local receipt)
         */
        queueSale: async function (payload, type = 'sale') {
            const deviceId = await getDeviceId();
            
            // Use 'ORD' for orders and 'SALE' for sales in the receipt number
            const prefix = type === 'order' ? 'ORD' : 'SALE';
            const counter = await getNextLocalCounter(prefix);
            const localReceipt = `${deviceId}-${prefix}-${counter}`;
            
            const clientUuid = crypto.randomUUID();

            const record = {
                client_uuid: clientUuid,
                local_receipt_number: localReceipt,
                payload: payload,
                type: type,
                status: 'pending',
                created_at: new Date().toISOString(),
                retries: 0
            };

            const id = await db.outbox.add(record);
            
            // Fire and forget a sync attempt in the background
            window.OfflineOutbox.flushOutbox();

            return {
                id: id,
                client_uuid: clientUuid,
                local_receipt_number: localReceipt
            };
        },

        flushOutbox: async function () {
            if (!navigator.onLine) return;

            const pending = await db.outbox.where('status').equals('pending').toArray();
            if (pending.length === 0) return;

            console.log(`[Outbox] Flushing ${pending.length} pending records...`);

            const csrfToken = getCsrfToken();

            for (const item of pending) {
                try {
                    // Route to the correct endpoint based on the type
                    const endpoint = item.type === 'order' 
                        ? '/api/epa_shop/orders/sync/' 
                        : '/api/epa_shop/sales/sync/';
                    
                    // Build base payload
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
                        items: item.payload.items.map(i => ({
                            product_kind: i.product_kind || 'accessory',
                            product_code: i.product_code,
                            unit_identifier: i.unit_identifier || null,
                            quantity: parseInt(i.quantity, 10),
                            price: parseFloat(i.price)
                        }))
                    };

                    // Add specific fields based on type
                    if (item.type === 'order') {
                        syncPayload.payment_mode = item.payload.payment_mode || 'now';
                    } else {
                        syncPayload.payment_status = item.payload.payment_status || 'paid';
                    }

                    const res = await fetch(endpoint, {
                        method: 'POST',
                        credentials: 'same-origin', // Send session cookie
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
                        // Permanent failure (e.g., product deleted, validation error)
                        const errText = await res.text();
                        await db.outbox.update(item.id, {
                            status: 'failed',
                            error: errText
                        });
                        console.error(`[Outbox] Failed permanently: ${item.local_receipt_number}`, errText);
                    } else {
                        // Server error (500) - retry later
                        await db.outbox.update(item.id, {
                            retries: item.retries + 1
                        });
                    }
                } catch (err) {
                    // Network error — retry later
                    await db.outbox.update(item.id, {
                        retries: item.retries + 1
                    });
                }
            }

            // Notify UI of the updated pending count
            document.dispatchEvent(new Event('outbox:updated'));
        },

        getPendingCount: async function () {
            return await db.outbox.where('status').equals('pending').count();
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

    // Fallback: try every 60 seconds while the tab is open
    setInterval(() => {
        window.OfflineOutbox.flushOutbox();
    }, 60000);

})();