/* clinic-face-ai PWA service worker.
   Caches only the app shell (HTML/CSS/JS/icons). API calls are never
   cached: patient photos and Hormouz results must always go live. */
const CACHE = "clinic-face-ai-v2";
const SHELL = [
  "/",
  "/manifest.json",
  "/static/style.css",
  "/static/app.js",
  "/static/vendor/jquery.min.js",
  "/static/sample.jpg",
  "/static/icons/icon.svg",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/apple-touch-icon.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      // Cache each shell file on its own: cache.addAll() rejects as a
      // whole when one file is missing, which used to leave the app
      // with no offline shell at all.
      .then((cache) => Promise.allSettled(SHELL.map((url) => cache.add(url))))
      .then(() => self.skipWaiting())
      .catch(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  // Live API only — never cache analysis/simulate/health or photos.
  if (url.pathname.startsWith("/api/")) return;

  if (request.mode === "navigate") {
    // Network first for the page itself, cache fallback when offline.
    event.respondWith(
      fetch(request)
        .then((response) => {
          const copy = response.clone();
          caches.open(CACHE).then((cache) => cache.put("/", copy));
          return response;
        })
        .catch(() => caches.match("/"))
    );
    return;
  }

  // Static assets: cache first, then network and refresh the cache.
  event.respondWith(
    caches.match(request).then((cached) => {
      const network = fetch(request)
        .then((response) => {
          if (response && response.ok) {
            const copy = response.clone();
            caches.open(CACHE).then((cache) => cache.put(request, copy));
          }
          return response;
        })
        .catch(() => cached);
      return cached || network;
    })
  );
});
