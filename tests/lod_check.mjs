// Jádro sítě (LOD) musí dát v uzlech jádra přesně stejné časy jako plný detail.
// Použití: node tests/lod_check.mjs <site-dir> '<json se seznamem dotazů>'
// Pro každý dotaz spočítá výsledek s detailem jen u výchozího bodu (jádro jinde) a s plným
// detailem ("view": "all") a porovná časy v uzlech se stejnými souřadnicemi.
import { readFile } from "node:fs/promises";
import { join } from "node:path";

const [, , siteDir, queriesJson] = process.argv;
const queries = JSON.parse(queriesJson);
globalThis.self = {};
globalThis.fetch = async (url) => new Response(await readFile(join(siteDir, String(url).split("?")[0])));
const src = await readFile(new URL("../web/worker.js", import.meta.url), "utf8");
const engine = new Function(src.replace('"use strict";', "") + "; return { compute };")();

const out = [];
for (const q of queries) {
  const coarse = await engine.compute({ ...q, view: null }, () => {});
  const full = await engine.compute({ ...q, view: "all" }, () => {});
  const key = (r, i) => Math.round(r.a.nx[i] + r.origin[0]) + "," + Math.round(r.a.ny[i] + r.origin[1]);
  // souřadnice -> čas; místa s víc uzly (most nad silnicí) se vynechají
  const tf = new Map(), dup = new Set();
  for (let i = 0; i < full.a.nt.length; i++) {
    if (full.a.nt[i] === 65535) continue;
    const k = key(full, i);
    if (tf.has(k)) dup.add(k); else tf.set(k, full.a.nt[i]);
  }
  const seenC = new Map();
  for (let i = 0; i < coarse.a.nt.length; i++) { const k = key(coarse, i); seenC.set(k, (seenC.get(k) || 0) + 1); }
  for (const [k, c] of seenC) if (c > 1) dup.add(k);
  let common = 0, diff = 0, missing = 0, maxd = 0;
  for (let i = 0; i < coarse.a.nt.length; i++) {
    if (coarse.a.nt[i] === 65535) continue;
    if (dup.has(key(coarse, i))) continue;
    const t = tf.get(key(coarse, i));
    if (t === undefined) { missing++; continue; }
    common++;
    const d = Math.abs(t - coarse.a.nt[i]);
    if (d > 1) diff++;
    maxd = Math.max(maxd, d);
  }
  let reachedFull = 0, reachedCoarse = 0;
  for (const t of full.a.nt) if (t !== 65535) reachedFull++;
  for (const t of coarse.a.nt) if (t !== 65535) reachedCoarse++;
  out.push({ common, diff, missing, maxd, reachedFull, reachedCoarse, coarseNodes: coarse.meta.lod ? coarse.meta.lod.coarse : 0,
             kbCoarse: coarse.meta.kb_loaded, segCoarse: coarse.meta.segments, segFull: full.meta.segments });
}
process.stdout.write(JSON.stringify(out));
