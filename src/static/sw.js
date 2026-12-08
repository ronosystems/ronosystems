// The version is injected by Django when this file is served.
// In development, it will fallback to 'RSApp-dev'.
const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

// ============================================================
// 1. CORE ASSETS — Pre-cached during install
// ============================================================
const CORE_ASSETS = [
    '/',
    '/offline/',                // Django-rendered offline fallback page
    '/epa_shop/pos/',
    '/epa_shop/orders/create/',
    '/epa_shop/pending-sync/',
    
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
                    // Fetch first, then put in cache to avoid silent failures on redirects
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
        return; // Let the network handle it directly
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
                // Lazy cache HTML pages when visited online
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
                
                // If that page isn't cached, fallback to the offline page
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    console.log('[SW] Page not cached, falling back to offline page:', e.request.url);
                    const offlinePage = await caches.match('/offline/');
                    if (offlinePage) return offlinePage;
                }
                
                // Absolute final fallback
                return new Response('You are offline and this page is not cached.', { 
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