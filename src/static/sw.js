const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

const CORE_ASSETS = [
    '/',
    '/offline/',
    '/offline-price-checker/', 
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
        caches.open(CACHE_NAME).then(async (cache) => {
            for (const url of CORE_ASSETS) {
                try {
                    // Fetch with redirect follow to capture the final HTML
                    const response = await fetch(url, { redirect: 'follow' });
                    if (response.ok) {
                        await cache.put(url, response);
                    }
                } catch (err) {
                    console.warn('[SW] Failed to cache:', url, err);
                }
            }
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

    // 1. Skip APIs and Auth
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname.startsWith('/admin/') ||
        url.pathname.includes('/pos/search/') ||
        url.pathname.includes('/pos/api/') || // <-- ADD THIS LINE
        url.pathname.includes('/pos/pending/') || // <-- ADD THIS LINE
        url.pathname.includes('/mpesa/') ||
        url.pathname.includes('/accounts/') ||
        url.pathname.includes('/auth/') ||
        url.pathname.includes('/manifest.json') ||
        url.pathname.includes('/sw.js')
    ) {
        return;
    }

    // 2. Static Assets (Cache First)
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

    // 3. HTML Pages (Network First, Fallback to Cache)
    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // Cache the successful HTML page immediately
                if (response.ok && e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => {
                // NETWORK FAILED! Try the cache.
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }
                
                // If the requested page isn't cached, fall back to the offline page
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    console.log('[SW] Page not cached, falling back to offline page:', e.request.url);
                    
                    // Try /offline/ first
                    const offlinePage = await caches.match('/offline/');
                    if (offlinePage) {
                        return offlinePage;
                    }
                    
                    // If /offline/ is missing for some reason, try the POS
                    const posPage = await caches.match('/epa_shop/pos/');
                    if (posPage) {
                        return posPage;
                    }
                }
                
                // Absolute fallback (will only happen if the cache is completely broken)
                return new Response('<h1>You are offline</h1><p>Please go to the POS.</p>', { 
                    status: 503, 
                    headers: { 'Content-Type': 'text/html' }
                });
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