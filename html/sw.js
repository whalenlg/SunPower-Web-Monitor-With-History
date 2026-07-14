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

// Fetch — network first for API calls, cache first for shell
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);

  // Always go network-first for API endpoints (live data)
  const isApi = ['/devices', '/history', '/weather', '/accumulated',
                 '/alerts', '/settings', '/import_pge'].some(p => url.pathname.startsWith(p));

  if (isApi) {
    // Network only for live data — don't cache
    event.respondWith(fetch(event.request));
    return;
  }

  // Cache-first for dashboard shell
  event.respondWith(
    caches.match(event.request).then(cached => {
      if (cached) return cached;
      return fetch(event.request).then(response => {
        if (response && response.status === 200) {
          const clone = response.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(event.request, clone));
        }
        return response;
      });
    })
  );
});
