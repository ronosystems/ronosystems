const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

const CORE_ASSETS = [
    '/',
    '/static/offline.html', // <-- NEW: Add the offline fallback page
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

self.addEventListener('install', (e) => {
    self.skipWaiting();
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => {
            return Promise.all(
                CORE_ASSETS.map((url) => {
                    return fetch(url).then(response => {
                        if (response.ok) {
                            cache.put(url, response.clone());
                        }
                    }).catch(err => console.warn('[SW] Could not pre-cache:', url));
                })
            );
        })
    );
});

self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
            )
        ).then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (e) => {
    if (e.request.method !== 'GET') return;
    const url = new URL(e.request.url);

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

    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // Lazy cache HTML pages (like the Dashboard) when visited online
                if (response.ok && e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => {
                // 1. Try to find the exact page in the cache
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }
                
                // 2. If it's the dashboard and it's not cached, show the offline.html page
                if (e.request.url.includes('/dashboard/')) {
                    const offlinePage = await caches.match('/static/offline.html');
                    if (offlinePage) return offlinePage;
                }
                
                // 3. Fallback to POS for other missing HTML pages
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    const fallback = await caches.match('/epa_shop/pos/');
                    if (fallback) return fallback;
                }
                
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
// 6. PUSH NOTIFICATIONS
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