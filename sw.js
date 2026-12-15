// lowNetworkTimeout : bascule vite sur le cache en cas de réseau lent ou instable
function fetchWithTimeout(request, timeoutMs = 3500) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return fetch(request, { signal: controller.signal, cache: request.mode === 'navigate' ? 'no-store' : 'default' })
    .finally(() => clearTimeout(timer));
}

const CACHE_NAME = 'tisseo-nano-v29';
const ASSETS = [
    '/',
    '/style.css',
    '/script.js',
    '/logo.webp',
    '/manifest.json'
];

// Installation et mise en cache des fichiers statiques
self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(CACHE_NAME).then((cache) => {
            return cache.addAll(ASSETS);
        })
    );
});

// Stratégie "Network first" : on tente d'abord le réseau (pour avoir les bus en temps réel), 
// sinon on se rabat sur le cache.
self.addEventListener('fetch', (event) => {
    event.respondWith(
        fetchWithTimeout(event.request, event.request.mode === 'navigate' ? 3500 : 5000)
            .catch(() => caches.match(event.request))
    );
});
