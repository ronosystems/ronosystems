const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

// ⚠️ Only pre-cache PUBLIC, STATIC assets.
// Do NOT pre-cache protected routes (they 302 → /accounts/login/ and would
// cache the login page under the protected URL, trapping users in a login loop).
const CORE_ASSETS = [
    '/',
    '/offline/',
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
                    const response = await fetch(url, { redirect: 'manual' });
                    // ⚠️ Only store non-redirected, OK responses.
                    // If the server 302s (login redirect), SKIP caching.
                    if (response.ok && !response.redirected && response.type !== 'opaqueredirect') {
                        await cache.put(url, response);
                    } else {
                        console.warn('[SW] Skipped caching redirected/error URL:', url, response.status);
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

    // 1. Skip APIs, auth, and anything that shouldn't be cached
    if (
        url.pathname.startsWith('/api/') ||
        url.pathname.startsWith('/admin/') ||
        url.pathname.includes('/pos/search/') ||
        url.pathname.includes('/pos/api/') ||
        url.pathname.includes('/pos/pending/') ||
        url.pathname.includes('/mpesa/') ||
        url.pathname.includes('/accounts/') ||
        url.pathname.includes('/auth/') ||
        url.pathname.includes('/manifest.json') ||
        url.pathname.includes('/sw.js')
    ) {
        return;
    }

    // 2. Static Assets (Cache First, only store OK non-redirected)
    if (url.pathname.startsWith('/static/')) {
        e.respondWith(
            caches.match(e.request).then((cached) => {
                return cached || fetch(e.request).then((response) => {
                    if (response.ok && !response.redirected) {
                        const clone = response.clone();
                        caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                    }
                    return response;
                });
            })
        );
        return;
    }

    // 3. HTML Pages (Network First, fallback to cache on network failure)
    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // ⚠️ Only cache a page if it's a real HTML 200, not a login redirect
                if (response.ok && !response.redirected &&
                    e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => {
                // Network failed — try exact cache match
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }

                // HTML fallback to /offline/
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    const offlinePage = await caches.match('/offline/');
                    if (offlinePage) return offlinePage;
                }

                return new Response(
                    '<h1>You are offline</h1><p>Please reconnect to continue.</p>',
                    { status: 503, headers: { 'Content-Type': 'text/html' } }
                );
            })
    );
});

// MESSAGE — Allow page to skip waiting
self.addEventListener('message', (event) => {
    if (event.data === 'SKIP_WAITING') {
        self.skipWaiting();
    }
});

// PUSH NOTIFICATIONS
self.addEventListener('push', (event) => {
    let data = { title: 'New Notification', body: 'You have a new message!' };
    if (event.data) {
        try { data = event.data.json(); }
        catch (e) { data = { title: 'New Notification', body: event.data.text() }; }
    }
    const options = {
        body: data.body,
        icon: '/static/images/icon-192.png',
        badge: '/static/images/icon-192.png',
        vibrate: [100, 50, 100],
        data: { url: data.url || '/' },
    };
    event.waitUntil(self.registration.showNotification(data.title, options));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    event.waitUntil(clients.openWindow(event.notification.data.url));
});