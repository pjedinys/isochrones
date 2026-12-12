// Časy výpočtu MHD v Node nad exportovanými daty (site/).
// Použití: node tests/bench_transit.mjs <site-dir> '<json se seznamem dotazů>'
import { engineFor } from "./engine_node.mjs";

const [, , siteDir, queriesJson] = process.argv;
const E = engineFor(siteDir);
const queries = JSON.parse(queriesJson);
for (const q of queries) {
  for (let rep = 0; rep < (q.reps || 2); rep++) {
    const t = performance.now();
    const r = await E.compute(q);
    let reached = 0;
    for (const v of r.a.nt) if (v !== 65535) reached++;
    const m = r.meta;
    console.log(JSON.stringify({ name: q.name, rep, wall: Math.round(performance.now() - t), reached, segments: m.segments,
      access: m.access, accv: m.access_stops_vehicle, err: m.access_error, stops: m.stops_reached, K: m.n_departures, src: m.egress_sources, raptor: m.ms_raptor, egress: m.ms_egress, compute: m.ms_compute, load: m.ms_load }));
  }
}
