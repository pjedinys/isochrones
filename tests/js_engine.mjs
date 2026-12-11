// Spustí výpočet z web/worker.js v Node nad exportovanými daty (site/) a vypíše JSON.
// Použití: node tests/js_engine.mjs <site-dir> '<json se seznamem dotazů>'
// Volá ho tests/test_js_engine.py, který výsledek srovná s Python referencí.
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
  const r = await engine.compute(q, () => {});
  let reached = 0;
  const nReal = r.a.nt.length - (r.meta.draw_only_nodes || 0);   // osa ulice je jen pro kreslení
  for (let i = 0; i < nReal; i++) if (r.a.nt[i] !== 65535) reached++;
  out.push({ reached, segments: r.meta.segments, probes: r.meta.probes, stops_reached: r.meta.stops_reached ?? null });
}
process.stdout.write(JSON.stringify(out));
