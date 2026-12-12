// Trasy z web/worker.js: čas trasy autem/kolem/pěšky = čas v cíli podle výpočtu izochrony (probe),
// trasa MHD končí v cíli a její úseky jdou časově po sobě; varianty spojů jsou různé a seřazené.
// Do bodu (arrive): trasa z cíle do bodu izochrony s příjezdem nejpozději v depS.
// Použití: node tests/route_check.mjs <site> '<json>'
import { readFile } from "node:fs/promises";
import { join } from "node:path";
const [, , siteDir, queriesJson] = process.argv;
globalThis.self = {};
globalThis.fetch = async (url) => new Response(await readFile(join(siteDir, String(url).split("?")[0])));
const src = await readFile(new URL("../web/worker.js", import.meta.url), "utf8");
const E = new Function(src.replace('"use strict";', "") + "; return { compute, route };")();
const out = [];
for (const q of JSON.parse(queriesJson)) {
  const iso = q.nav ? null : await E.compute({ ...q, view: "all", probes: [q.to] }, () => {});
  const r = await E.route(q, q.to, () => {});
  const probe = iso ? iso.meta.probes[0] * 60 : null;
  let route = r.total, ordered = true, distinct = true, inTime = true;
  if (r.options) {
    // první varianta = odjezd přesně v depS (z bodu: příjezd − depS; do bodu: depS − odjezd)
    route = q.arrive ? q.depS - r.options[0].depart : r.options[0].arrive - q.depS;
    r.options.forEach((o, i) => {
      let prevEnd = -Infinity;
      for (const l of o.legs) if (l.route) { if (l.t0 < prevEnd - 1) ordered = false; prevEnd = l.t1; }
      if (q.arrive ? o.arrive > q.depS + 1 : o.depart < q.depS - 1) inTime = false;
      const p = r.options[i - 1];
      if (p && (q.arrive ? o.depart >= p.depart : o.arrive <= p.arrive)) distinct = false;
    });
  }
  out.push({ mode: q.mode, arrive: !!q.arrive, route: Math.round(route), probe: probe === null ? null : Math.round(probe),
             legs: r.legs.length, options: r.options ? r.options.length : 0, ordered, distinct, inTime,
             rides: r.legs.filter(l => l.route).map(l => l.route.name).join(" ") });
}
process.stdout.write(JSON.stringify(out));
