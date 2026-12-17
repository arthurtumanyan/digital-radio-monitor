/* Digital Radio Monitor service worker: offline app shell, never caches live data.
   - /api/*, audio files and range requests always go to the network (recordings and status must be live)
   - navigations: network first, cached shell when offline
   - css/js/icons: stale-while-revalidate
   Bump VERSION to invalidate old caches. */
const VERSION = 'digital-radio-monitor-v4';
const SHELL = ['/', '/css/app.css', '/js/app.js', '/js/player.js', '/js/dsp.js', '/js/live.js', '/manifest.webmanifest',
               '/icons/icon-192.png', '/icons/icon-512.png', '/favicon.ico'];

self.addEventListener('install', function (e) {
  e.waitUntil(
    caches.open(VERSION)
      .then(function (c) { return Promise.allSettled(SHELL.map(function (u) { return c.add(u); })); })
      .then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener('activate', function (e) {
  e.waitUntil(
    caches.keys()
      .then(function (keys) { return Promise.all(keys.filter(function (k) { return k !== VERSION; }).map(function (k) { return caches.delete(k); })); })
      .then(function () { return self.clients.claim(); })
  );
});

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.indexOf('/api/') === 0 || /\.(mp3|wav)$/i.test(url.pathname) || req.headers.has('range')) return;

  if (req.mode === 'navigate') {
    e.respondWith(
      fetch(req)
        .then(function (res) {
          var copy = res.clone();
          caches.open(VERSION).then(function (c) { c.put('/', copy); });
          return res;
        })
        .catch(function () { return caches.match('/'); })
    );
    return;
  }

  e.respondWith(
    caches.open(VERSION).then(function (c) {
      return c.match(req).then(function (hit) {
        var net = fetch(req).then(function (res) {
          if (res && res.ok) c.put(req, res.clone());
          return res;
        }).catch(function () { return hit; });
        return hit || net;
      });
    })
  );
});
