// The version is injected by Django when this file is served.
const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

const CORE_ASSETS = [
    '/',
    '/offline/',
    '/epa_shop/pos/',
    '/epa_shop/orders/create/',
    '/epa_shop/pending-sync/',
    '/static/vendor/bootstrap/bootstrap.min.css',
    '/static/vendor/bootstrap/bootstrap.bundle.min.js',
    '/static/vendor/fontawesome/css/all.min.css',
    '/static/vendor/chartjs/chart.umd.min.js',
    '/static/js/offline_outbox.js',
    '/static/images/icon-192.png',
    '/static/images/icon-512.png',
];

// ============================================================
// INSTALL — The most robust caching possible
// ============================================================
self.addEventListener('install', (e) => {
    self.skipWaiting();
    e.waitUntil(
        caches.open(CACHE_NAME).then(async (cache) => {
            console.log('[SW] Starting pre-cache...');
            
            // We use a for-loop instead of Promise.all to ensure one failure doesn't break everything
            for (const url of CORE_ASSETS) {
                try {
                    const response = await fetch(url, { 
                        cache: 'no-cache',
                        redirect: 'follow'
                    });
                    
                    if (response.ok || response.type === 'opaque') {
                        await cache.put(url, response);
                        console.log('[SW] Cached:', url);
                    } else {
                        console.warn('[SW] Failed to cache (bad status):', url, response.status);
                    }
                } catch (err) {
                    console.warn('[SW] Failed to cache (network error):', url, err);
                }
            }
            console.log('[SW] Pre-caching finished.');
        })
    );
});

// ============================================================
// ACTIVATE — Clean up old caches
// ============================================================
self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
            )
        ).then(() => self.clients.claim())
    );
});

// ============================================================
// FETCH — Smart Caching
// ============================================================
self.addEventListener('fetch', (e) => {
    if (e.request.method !== 'GET') return;
    const url = new URL(e.request.url);

    // Skip API and Auth routes
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname.startsWith('/admin/') ||
        url.pathname.includes('/pos/search/') ||
        url.pathname.includes('/mpesa/') ||
        url.pathname.includes('/accounts/') ||
        url.pathname.includes('/auth/') ||
        url.pathname.includes('/manifest.json') ||
        url.pathname.includes('/sw.js')
    ) {
        return;
    }

    // Static Assets (Cache First)
    if (url.pathname.startsWith('/static/')) {
        e.respondWith(
            caches.match(e.request).then((cached) => {
                return cached || fetch(e.request).then((response) => {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                    return response;
                });
            })
        );
        return;
    }

    // HTML Pages (Network First, Fallback to Cache)
    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // Cache successful HTML pages
                if (response.ok && e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => {
                // 1. Try to get the exact page from cache
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }
                
                // 2. Fallback to the offline page
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    const offlinePage = await caches.match('/offline/');
                    if (offlinePage) return offlinePage;
                }
                
                // 3. Final fallback
                return new Response('Offline', { status: 503 });
            })
    );
});

// ============================================================
// 5. MESSAGE — Allow page to skip waiting
// ============================================================
self.addEventListener('message', (event) => {
    if (event.data === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});

// ============================================================
// 6. PUSH NOTIFICATIONS (Optional)
// ============================================================
self.addEventListener('push', (event) => {
    let data = { title: 'New Notification', body: 'You have a new message!' };
    
    if (event.data) {
        try {
            data = event.data.json();
        } catch (e) {
            data = { title: 'New Notification', body: event.data.text() };
        }
    }

    const options = {
        body: data.body,
        icon: '/static/images/icon-192.png',
        badge: '/static/images/icon-192.png',
        vibrate: [100, 50, 100],
        data: {
            url: data.url || '/'
        }
    };

    event.waitUntil(
        self.registration.showNotification(data.title, options)
    );
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    event.waitUntil(
        clients.openWindow(event.notification.data.url)
    );
});