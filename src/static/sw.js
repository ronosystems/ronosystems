// The version is injected by Django when this file is served.
// In development, it will fallback to 'RSApp-dev'.
const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

// ============================================================
// 1. CORE ASSETS — Pre-cached during install
// ============================================================
const CORE_ASSETS = [
    '/',
    '/dashboard/',
    '/epa_shop/dashboard/',
    '/epa_shop/pos/',
    '/epa_shop/orders/create/',
    '/epa_shop/pending-sync/',
    '/epa_shop/sales/',
    '/epa_shop/sales/single/',
    '/epa_shop/orders/',
    // '/losses/',  <-- UNCOMMENT IF THIS IS THE CORRECT RETURNS URL
    
    // Static Files (CSS/JS)
    '/static/vendor/bootstrap/bootstrap.min.css',
    '/static/vendor/bootstrap/bootstrap.bundle.min.js',
    '/static/vendor/fontawesome/css/all.min.css',
    '/static/vendor/chartjs/chart.umd.min.js',
    '/static/js/offline_outbox.js', 
    
    // Icons
    '/static/images/icon-192.png',
    '/static/images/icon-512.png',
];

// ============================================================
// 2. INSTALL — Pre-cache core assets robustly
// ============================================================
self.addEventListener('install', (e) => {
    self.skipWaiting();
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => {
            console.log('[SW] Pre-caching core assets...');
            return Promise.all(
                CORE_ASSETS.map((url) => {
                    // Use fetch + put instead of cache.add to prevent failures on redirects
                    return fetch(url).then(response => {
                        if (response.ok) {
                            cache.put(url, response.clone());
                        } else {
                            console.warn('[SW] Bad response for:', url, response.status);
                        }
                    }).catch(err => {
                        console.warn('[SW] Could not pre-cache:', url, err);
                    });
                })
            );
        })
    );
});

// ============================================================
// 3. ACTIVATE — Clean up old caches
// ============================================================
self.addEventListener('activate', (e) => {
    e.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys
                    .filter((key) => key !== CACHE_NAME)
                    .map((key) => caches.delete(key))
            )
        ).then(() => self.clients.claim())
    );
});

// ============================================================
// 4. FETCH — Smart Caching
// ============================================================
self.addEventListener('fetch', (e) => {
    if (e.request.method !== 'GET') return;
    const url = new URL(e.request.url);

    // A. Skip APIs and Auth
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname.startsWith('/admin/') ||
        url.pathname.includes('/pos/search/') ||
        url.pathname.includes('/pos/pending/') ||
        url.pathname.includes('/mpesa/') ||
        url.pathname.includes('/accounts/') ||
        url.pathname.includes('/auth/') ||
        url.pathname.includes('/manifest.json') ||
        url.pathname.includes('/sw.js')
    ) {
        return;
    }

    // B. Static Assets (Cache First)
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

    // C. HTML Pages (Network First, Fallback to Cache)
    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // Cache successful HTML pages (200 OK)
                if (response.ok && e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => {
                // Network failed! Try the cache.
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }
                
                // If that specific page isn't cached, fallback to the dashboard or POS
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    console.log('[SW] Page not cached, falling back to shell:', e.request.url);
                    const fallback = await caches.match('/dashboard/') || 
                                     await caches.match('/epa_shop/pos/') || 
                                     await caches.match('/');
                    if (fallback) return fallback;
                }
                
                return new Response('Offline', { 
                    status: 503, 
                    headers: { 'Content-Type': 'text/plain' }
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