// Izochrona "do bodu" (obrácený výpočet) proti dopřednému výpočtu.
// Použití: node tests/rev_check.mjs <site-dir> '<json dotazů>'
// Auto/kolo/chůze: obrácený výpočet z cíle D dá čas T(u) z uzlu u do D. Dopředný Dijkstra z téhož
// uzlu u musí dát do uzlů, na které se D přichytí (+ dojití do D), přesně totéž.
// MHD (okno 0, příjezd A): z místa u s odjezdem A - T(u) se do cíle dojede nejpozději v A
// (dopředný výpočet smí být rychlejší – z bodu se přichytí na víc uzlů).
import { readFile } from "node:fs/promises";
import { join } from "node:path";

const [, , siteDir, queriesJson] = process.argv;
const queries = JSON.parse(queriesJson);
globalThis.self = {};
globalThis.fetch = async (url) => new Response(await readFile(join(siteDir, String(url).split("?")[0])));
const src = await readFile(new URL("../web/worker.js", import.meta.url), "utf8");
const E = new Function(src.replace('"use strict";', "") +
  "; return { compute, getMode, dijkstra, resetDist, originSources, toMerc, loadMeta };")();
const R = 6378137;
const toWgs = (x, y) => [x / R * 180 / Math.PI, (2 * Math.atan(Math.exp(y / R)) - Math.PI / 2) * 180 / Math.PI];

const out = [];
for (const q of queries) {
  const rev = await E.compute({ ...q, arrive: true, view: "all" }, () => {});
  const nReal = rev.a.nt.length - (rev.meta.draw_only_nodes || 0);
  // u MHD s autem/kolem jsou ve výsledku dvě sítě: kontroluje se pěší část (bod na rychlostní silnici,
  // kde se nedá začít, by dopředný výpočet z bodu nespravedlivě znevýhodnil)
  const first = q.mode === "transit" && rev.parts.length > 1 ? rev.parts[0].nodes : 0;
  const cand = [];
  for (let i = first; i < nReal; i++) if (rev.a.nt[i] !== 65535 && rev.a.nt[i] > 120) cand.push(i);
  const n = q.samples || 12, step = Math.max(1, Math.floor(cand.length / n));
  let checked = 0, bad = 0, maxd = 0;
  if (q.mode !== "transit") {
    const M = await E.getMode(q.mode);
    const id = new Map();   // souřadnice -> uzel (jen jednoznačné; most nad silnicí má dva uzly)
    M.tiles.forEach(T => { if (T) for (let i = 0; i < T.n; i++) { const k = T.x[i] + "," + T.y[i]; id.set(k, id.has(k) ? -1 : T.start + i); } });
    const [mx, my] = E.toMerc(q.lon, q.lat);
    const [dn, dt] = E.originSources(M, mx, my, q.lat);
    for (let k = 0; k < cand.length && checked < n; k += step) {
      const i = cand[k], u = id.get(Math.round(rev.a.nx[i] + rev.origin[0]) + "," + Math.round(rev.a.ny[i] + rev.origin[1]));
      if (u === undefined || u < 0) continue;
      const vis = E.dijkstra(M, [u], [0], q.minutes * 60 * 1.5);
      let t = Infinity;
      for (let j = 0; j < dn.length; j++) t = Math.min(t, M.dist[dn[j]] + dt[j]);
      E.resetDist(M, vis);
      checked++;
      const d = t - rev.a.nt[i];   // nt je zaokrouhlené nahoru
      maxd = Math.max(maxd, Math.abs(d));
      if (d > 0.01 || d < -1.01) { bad++; process.stderr.write(`${q.mode} T=${rev.a.nt[i]} fwd=${t.toFixed(2)}\n`); }
    }
  } else {
    for (let k = 0; k < cand.length && checked < n; k += step) {
      const i = cand[k], T = rev.a.nt[i];
      const [lon, lat] = toWgs(rev.a.nx[i] + rev.origin[0], rev.a.ny[i] + rev.origin[1]);
      const f = await E.compute({ ...q, lat, lon, arrive: false, depS: q.depS - T, windowS: 0, minutes: q.minutes + 5, probes: [[q.lat, q.lon]] }, () => {});
      const ft = f.meta.probes[0] * 60;
      checked++;
      maxd = Math.max(maxd, ft - T);
      if (ft - T > 90) { bad++; process.stderr.write(`transit T=${T} fwd=${ft.toFixed(0)}\n`); }
    }
  }
  out.push({ mode: q.mode, reached: cand.length, checked, bad, maxd: Math.round(maxd * 10) / 10 });
}
process.stdout.write(JSON.stringify(out));
