// Trasy z web/worker.js: čas trasy autem/kolem/pěšky = čas v cíli podle výpočtu izochrony (probe),
// trasa MHD končí v cíli a její úseky jdou časově po sobě. Použití: node tests/route_check.mjs <site> '<json>'
import { readFile } from "node:fs/promises";
import { join } from "node:path";
const [, , siteDir, queriesJson] = process.argv;
globalThis.self = {};
globalThis.fetch = async (url) => new Response(await readFile(join(siteDir, String(url).split("?")[0])));
const src = await readFile(new URL("../web/worker.js", import.meta.url), "utf8");
const E = new Function(src.replace('"use strict";', "") + "; return { compute, route };")();
const out = [];
for (const q of JSON.parse(queriesJson)) {
  const iso = await E.compute({ ...q, view: "all", probes: [q.to] }, () => {});
  const r = await E.route({ ...q, alt: "mid" }, q.to, () => {});
  const probe = iso.meta.probes[0] * 60;
  let ordered = true, prevEnd = -Infinity;
  for (const l of r.legs) if (l.route) { if (l.t0 < prevEnd - 1) ordered = false; prevEnd = l.t1; }
  out.push({ mode: q.mode, route: Math.round(r.total), probe: Math.round(probe), legs: r.legs.length, ordered,
             rides: r.legs.filter(l => l.route).map(l => l.route.name).join(" ") });
}
process.stdout.write(JSON.stringify(out));
