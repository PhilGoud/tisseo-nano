const CACHE_NAME = 'tisseo-nano-v26';
const ASSETS = [
    '/',
    '/style.css',
    '/script.js',
    '/logo.png',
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
        fetch(event.request).catch(() => caches.match(event.request))
    );
});