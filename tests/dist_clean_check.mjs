// Po každém veřejném volání (compute, route) musí být pole časů všech sítí zase prázdná (INF) a pole
// předchůdců -1. Zbytek z předchozího výpočtu by další Dijkstra vzal jako hotový čas: trasa pak vede
// rovnou čarou a s nesmyslným časem. Pořadí volání jako v aplikaci: dva body MHD, trasa, časy ostatních
// způsobů (trasy pěšky, kolem, autem), znovu izochrona a trasa MHD.
// Použití: node tests/dist_clean_check.mjs <site> '<json>'
import { engineFor } from "./engine_node.mjs";
const [, , siteDir, json] = process.argv;
const E = engineFor(siteDir);
const P = JSON.parse(json);
const dirty = [];

async function check(label) {
  for (const m of ["walk", "bike", "car"]) {
    let M;
    try { M = await E.getMode(m); } catch (e) { continue; }
    let n = 0, p = 0;
    for (let i = 0; i < M.dist.length; i++) if (M.dist[i] !== Infinity) n++;
    for (const k of ["pred", "predRev", "slotOf"]) if (M[k]) for (let i = 0; i < M[k].length; i++) if (M[k][i] !== -1) p++;
    if (n || p) dirty.push(`${label}: ${m} dist ${n}, pred/slot ${p}`);
  }
}

const base = { mode: "transit", minutes: P.minutes, date: P.date, depS: P.depS };
const A = { ...base, lat: P.a[0], lon: P.a[1] }, B = { ...base, lat: P.b[0], lon: P.b[1] };
const steps = [
  ["izochrona A", () => E.compute(A)],
  ["izochrona B", () => E.compute(B)],
  ["trasa MHD A", () => E.route(A, P.to)],
  ...["walk", "bike", "car"].map(m => [`trasa ${m}`, () => E.route({ ...A, mode: m, minutes: 60, nav: true, from: P.a }, P.to)]),
  ["izochrona A znovu", () => E.compute(A)],
  ["trasa MHD A znovu", () => E.route(A, P.to)],
];
const routes = [];
for (const [label, fn] of steps) {
  const r = await fn();
  await check(label);
  if (label.startsWith("trasa MHD")) {
    const w = r.legs[0];
    routes.push({ label, total: r.total, first: `${w.mode || w.route?.name} ${Math.round(w.dur / 60)} min -> ${w.to}`, points: w.line.length });
  }
}
process.stdout.write(JSON.stringify({ dirty, routes }));
