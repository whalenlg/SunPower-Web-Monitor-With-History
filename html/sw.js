// Solar Dashboard Service Worker
// Caches the dashboard shell for offline access

const CACHE_NAME = 'solar-dashboard-v1';
const SHELL_URLS = [
  '/solar_dashboard.html',
  'https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js',
];

// Install — cache shell assets
self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(cache => {
      return cache.addAll(SHELL_URLS).catch(() => {
        // Non-fatal if CDN unavailable at install time
      });
    })
  );
  self.skipWaiting();
});

// Activate — clean up old caches
self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys
        .filter(k => k !== CACHE_NAME)
        .map(k => caches.delete(k))
      )
    )
  );
  self.clients.claim();
});

// Fetch — only handle requests to our own origin
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // Only handle http/https requests to our own proxy origin
  // Pass through everything else (chrome-extension, PVS direct, etc.)
  if (!event.request.url.startsWith(self.location.origin)) {
    return;  // let browser handle it natively
  }

  // Never cache API endpoints — always network
  const isApi = ['/devices', '/history', '/weather', '/accumulated',
                 '/alerts', '/settings', '/import_pge', '/accumulated'].some(
                   p => url.pathname.startsWith(p));
  if (isApi) {
    event.respondWith(fetch(event.request));
    return;
  }

  // Cache-first for dashboard shell files only
  if (url.pathname === '/solar_dashboard.html' ||
      url.pathname === '/manifest.json' ||
      url.pathname.endsWith('.png')) {
    event.respondWith(
      caches.match(event.request).then(cached => {
        // Always fetch fresh, update cache in background
        const fetchPromise = fetch(event.request).then(response => {
          if (response && response.status === 200 &&
              event.request.url.startsWith('http')) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then(cache => cache.put(event.request, clone));
          }
          return response;
        }).catch(() => cached);  // fall back to cache if offline
        return fetchPromise;
      })
    );
    return;
  }

  // All other requests — network only
  event.respondWith(fetch(event.request));
});
