/* AvGas Map Offline-Ready PWA Service Worker (v4.11.0) */
'use strict';

const CACHE_VERSION = '4.11.0';
const SHELL_CACHE = `avgas-shell-v${CACHE_VERSION}`;
const DATA_CACHE = `avgas-data-v${CACHE_VERSION}`;
const EXPECTED_CACHES = [SHELL_CACHE, DATA_CACHE];

const PRECACHE_URLS = [
  '/',
  `/manifest.webmanifest?v=${CACHE_VERSION}`,
  '/static/vendor/leaflet/leaflet.css?v=1.9.4',
  '/static/vendor/leaflet/leaflet.js?v=1.9.4',
  `/static/css/style.css?v=${CACHE_VERSION}`,
  `/static/js/duo_init.js?v=${CACHE_VERSION}`,
  `/static/js/app.js?v=${CACHE_VERSION}`,
  `/static/js/duo_layout.js?v=${CACHE_VERSION}`,
  '/static/data/us-state-borders.json',
  '/static/data/ca-province-borders.json',
  `/static/icons/icon-192.png?v=${CACHE_VERSION}`,
  `/static/icons/icon-512.png?v=${CACHE_VERSION}`,
  `/static/icons/favicon-32.png?v=${CACHE_VERSION}`,
  `/static/icons/apple-touch-icon.png?v=${CACHE_VERSION}`,
];

const NETWORK_ONLY_PREFIXES = [
  '/api/auth/',
  '/api/account',
  '/api/admin/',
  '/api/feedback',
  '/api/health',
  '/api/route/',
  '/admin',
  '/fbo/',
];

const NETWORK_ONLY_EXACT = new Set([
  '/sw.js',
  '/static/js/admin_fbos.js',
  '/static/js/fbo_update.js',
]);

function isNetworkOnlyPath(pathname) {
  if (NETWORK_ONLY_EXACT.has(pathname)) return true;
  return NETWORK_ONLY_PREFIXES.some((prefix) => pathname === prefix || pathname.startsWith(prefix));
}

async function notifyClientsOfflineCached() {
  try {
    const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: false });
    for (const client of clients) {
      client.postMessage({ type: 'OFFLINE_CACHED_DATA' });
    }
  } catch (_err) {
    // Ignore client messaging errors
  }
}

function isLocalDevOrigin() {
  const host = (self.location && self.location.hostname) || '';
  return host === '127.0.0.1' || host === 'localhost';
}

self.addEventListener('install', (event) => {
  if (isLocalDevOrigin()) {
    event.waitUntil(
      caches.keys().then((keys) => Promise.all(keys.map((k) => caches.delete(k)))).then(() => self.skipWaiting())
    );
    return;
  }
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) =>
        Promise.allSettled(
          PRECACHE_URLS.map((url) =>
            cache.add(new Request(url, { cache: 'reload' })).catch(() => null)
          )
        )
      )
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => !EXPECTED_CACHES.includes(key))
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  if (isLocalDevOrigin()) return;

  const url = new URL(req.url);
  // Never intercept/cache cross-origin requests (e.g. Cloudflare Turnstile at challenges.cloudflare.com)
  if (url.origin !== self.location.origin) return;
  if (isNetworkOnlyPath(url.pathname)) return;

  // 1. Stale-while-revalidate for nationwide public airport fuel catalog (/api/airports)
  if (url.pathname === '/api/airports' && !url.search) {
    event.respondWith(
      caches.open(DATA_CACHE).then(async (cache) => {
        const cacheKey = new Request('/api/airports', { credentials: 'omit' });
        const cached = await cache.match(cacheKey);
        const networkPromise = fetch(req)
          .then((netRes) => {
            if (netRes && netRes.ok && netRes.status === 200) {
              cache.put(cacheKey, netRes.clone()).catch(() => {});
            }
            return netRes;
          })
          .catch(() => {
            if (cached) {
              notifyClientsOfflineCached();
            }
            return null;
          });

        if (cached) {
          event.waitUntil(networkPromise);
          return cached;
        }
        const liveRes = await networkPromise;
        if (liveRes) return liveRes;
        return new Response(
          JSON.stringify({ status: 'offline', airports: [] }),
          { status: 503, headers: { 'Content-Type': 'application/json; charset=utf-8' } }
        );
      })
    );
    return;
  }

  // 2. Network-first with offline cache fallback for main HTML shell navigation
  if (req.mode === 'navigate' && url.pathname === '/') {
    event.respondWith(
      fetch(req)
        .then((netRes) => {
          if (netRes && netRes.ok && netRes.status === 200) {
            const copy = netRes.clone();
            caches.open(SHELL_CACHE).then((c) => c.put('/', copy).catch(() => {}));
          }
          return netRes;
        })
        .catch(async () => {
          const cached = await caches.match('/');
          if (cached) {
            notifyClientsOfflineCached();
            return cached;
          }
          return new Response('Offline — please reconnect to load AvGas Map.', {
            status: 503,
            headers: { 'Content-Type': 'text/plain; charset=utf-8' },
          });
        })
    );
    return;
  }

  // 3. Cache-first with network fallback for static assets & web manifest
  if (url.pathname.startsWith('/static/') || url.pathname === '/manifest.webmanifest') {
    event.respondWith(
      caches.open(SHELL_CACHE).then(async (cache) => {
        const cached = await cache.match(req);
        if (cached) return cached;
        try {
          const netRes = await fetch(req);
          if (netRes && netRes.ok && netRes.status === 200) {
            cache.put(req, netRes.clone()).catch(() => {});
          }
          return netRes;
        } catch (_err) {
          return new Response('', { status: 503 });
        }
      })
    );
  }
});
