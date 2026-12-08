// The version is injected by Django when this file is served.
// In development, it will fallback to 'RSApp-dev'.
const CACHE_VERSION = "__VERSION__";
const CACHE_NAME = typeof CACHE_VERSION !== 'undefined' ? CACHE_VERSION : 'RSApp-dev';

// ============================================================
// 1. CORE ASSETS — Pre-cached during install
// These are the essential JS/CSS files needed to render the UI.
// ============================================================
const CORE_ASSETS = [
    '/',
    '/dashboard/',              // Critical dashboard page
    '/epa_shop/dashboard/',     // Critical dashboard page
    '/epa_shop/pos/',           // Critical POS page
    '/epa_shop/orders/create/', // Order creation page
    '/epa_shop/pending-sync/',  // Pending sync page
    
    // Static Files (CSS/JS)
    '/static/vendor/bootstrap/bootstrap.min.css',
    '/static/vendor/bootstrap/bootstrap.bundle.min.js',
    '/static/vendor/fontawesome/css/all.min.css',
    '/static/vendor/chartjs/chart.umd.min.js',
    '/static/js/offline_outbox.js', // Outbox engine
    
    // Icons
    '/static/images/icon-192.png',
    '/static/images/icon-512.png',
];

// ============================================================
// 2. INSTALL — Pre-cache core assets
// ============================================================
self.addEventListener('install', (e) => {
    self.skipWaiting();
    e.waitUntil(
        caches.open(CACHE_NAME).then((cache) => {
            return Promise.all(
                CORE_ASSETS.map((url) =>
                    cache.add(url).catch((err) => {
                        console.warn('[SW] Failed to cache core asset:', url, err);
                    })
                )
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
    // Only handle GET requests
    if (e.request.method !== 'GET') return;

    const url = new URL(e.request.url);

    // --- A. SKIP CACHING FOR THESE URLs ---
    // Never cache APIs, auth, admin, or dynamic data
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

    // --- B. STATIC ASSETS (Cache First) ---
    // CSS, JS, Images, Fonts never change without a version bump, so load from cache instantly.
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

    // --- C. HTML PAGES & EVERYTHING ELSE (Network First, Fallback to Cache) ---
    // This allows the user to load any page they've visited before, even offline.
    e.respondWith(
        fetch(e.request)
            .then((response) => {
                // Only cache successful HTML pages (200 OK)
                if (response.ok && e.request.headers.get('accept')?.includes('text/html')) {
                    const clone = response.clone();
                    caches.open(CACHE_NAME).then((cache) => cache.put(e.request, clone));
                }
                return response;
            })
            .catch(async () => { // <--- CRITICAL: Added 'async' here
                // Network failed! Try the cache.
                const cachedResponse = await caches.match(e.request);
                if (cachedResponse) {
                    return cachedResponse;
                }
                
                // If they are offline and requesting an HTML page that isn't cached,
                // send them to the cached Dashboard or POS as a fallback.
                if (e.request.headers.get('accept')?.includes('text/html')) {
                    const fallback = await caches.match('/dashboard/') || await caches.match('/epa_shop/pos/');
                    if (fallback) return fallback;
                }
                
                // Final fallback if absolutely nothing is cached
                return new Response('Offline. Page not cached.', { 
                    status: 503, 
                    statusText: 'Offline',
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