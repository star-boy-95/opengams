// The build prepends a content version and the static asset list.
const prefix = 'opengams:' + self.registration.scope + ':';
const name = prefix + version;
self.addEventListener('install', event => {
  event.waitUntil(caches.open(name).then(cache => cache.addAll(files)));
});
self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith(prefix) && key !== name) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (!url.href.startsWith(self.registration.scope)) return;
  const path = url.pathname.slice(new URL(self.registration.scope).pathname.length) || 'index.html';
  event.respondWith((async () => {
    if (!files.includes(path)) return Response.error();
    return (await (await caches.open(name)).match(path)) || Response.error();
  })());
});
