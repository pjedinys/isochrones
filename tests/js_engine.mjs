// Spustí výpočet z engine/engine.js v Node nad exportovanými daty (site/) a vypíše JSON.
// Použití: node tests/js_engine.mjs <site-dir> '<json se seznamem dotazů>'
// Volá ho tests/test_js_engine.py, který výsledek srovná s Python referencí.
import { engineFor } from "./engine_node.mjs";

const [, , siteDir, queriesJson] = process.argv;
const E = engineFor(siteDir);
const queries = JSON.parse(queriesJson);

const out = [];
for (const q of queries) {
  const r = await E.compute(q);
  let reached = 0;
  const nReal = r.a.nt.length - (r.meta.draw_only_nodes || 0);   // osa ulice je jen pro kreslení
  for (let i = 0; i < nReal; i++) if (r.a.nt[i] !== 65535) reached++;
  out.push({ reached, segments: r.meta.segments, probes: r.meta.probes, stops_reached: r.meta.stops_reached ?? null });
}
process.stdout.write(JSON.stringify(out));
