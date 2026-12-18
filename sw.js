// lowNetworkTimeout : bascule vite sur le cache en cas de réseau lent ou instable
function fetchWithTimeout(request, timeoutMs = 3500) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return fetch(request, { signal: controller.signal, cache: request.mode === 'navigate' ? 'no-store' : 'default' })
    .finally(() => clearTimeout(timer));
}

const CACHE_NAME = 'tousteo-v32';
const ASSETS = [
    '/',
    '/style.css?v=v1797468807',
    '/script.js?v=v1797468807',
    '/logo.webp',
    '/manifest.json',
  '/home-logo.webp'
];

self.addEventListener('install', (event) => {
    self.skipWaiting();
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => cache.addAll(ASSETS))
    );
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys().then((keys) =>
            Promise.all(
                keys
                    .filter((key) => key.startsWith('tousteo-') && key !== CACHE_NAME)
                    .map((key) => caches.delete(key))
            )
        ).then(() => self.clients.claim())
    );
});

self.addEventListener('fetch', (event) => {
    event.respondWith(
        fetchWithTimeout(event.request, event.request.mode === 'navigate' ? 3500 : 5000)
            .catch(() => caches.match(event.request))
    );
});
