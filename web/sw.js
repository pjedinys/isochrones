/* Service worker: trvalá mezipaměť dat sítě a jízdních řádů.
 *
 * Datové soubory se načítají s ?v=<verze sestavení> (engine/engine.js: dataUrl), takže jsou pro
 * danou URL neměnné -> cache-first bez dotazu na síť. Při první URL nové verze se záznamy
 * starých verzí smažou. meta.json, index.html a engine/*.js jdou vždy ze sítě, aby se nové
 * sestavení projevilo hned.
 */
"use strict";
const CACHE = "izochrony-data";
let seenVersion = null;

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin || e.request.method !== "GET") return;
  const v = url.searchParams.get("v");
  if (!v || !url.pathname.includes("/data/")) return;
  e.respondWith(cacheFirst(e.request, v));
});

async function cacheFirst(req, v) {
  const cache = await caches.open(CACHE);
  if (seenVersion !== v) {
    seenVersion = v;
    pruneOld(cache, v);   // bez čekání
  }
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok) cache.put(req, res.clone());
  return res;
}

async function pruneOld(cache, v) {
  for (const req of await cache.keys()) {
    if (new URL(req.url).searchParams.get("v") !== v) await cache.delete(req);
  }
}
