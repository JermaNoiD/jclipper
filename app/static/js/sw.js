// Minimal service worker (keeps the app installable). It caches nothing: static
// assets are versioned by content hash (?v=...), so the normal HTTP cache handles
// them and a deploy can never leave stale scripts behind. Activation also clears
// any cache left by the previous worker.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k)))).then(() => self.clients.claim())
  );
});
