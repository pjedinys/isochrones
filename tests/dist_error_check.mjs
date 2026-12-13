// Chyba uprostřed výpočtu (stahování dlaždice selže) nesmí v enginu nechat rozpracovaná pole časů:
// po selhání musí být dist všech sítí INF a pred -1, jinak další výpočet v tomtéž workeru (a tedy
// i v aplikaci) vezme zbytky jako hotové časy. Selže každé stažení po prvních `failAfter` souborech.
// Použití: node tests/dist_error_check.mjs <site> '<json>'
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import * as E from "../engine/engine.js";
const [, , siteDir, json] = process.argv;
const P = JSON.parse(json);
let ok = 0;
E.configure({
  data: "data/", fetch: async (url) => {
    const f = String(url).split("?")[0];
    if (/\.bin\.gz$/.test(f) && !/stops|names|tt-/.test(f) && ok++ >= P.failAfter) return new Response("", { status: 404 });
    return new Response(await readFile(join(siteDir, f)));
  },
});
let err = null;
try {
  if (P.route) await E.route(P.q, P.route); else await E.compute(P.q);
} catch (e) { err = String(e.message || e); }
const dirty = [];
for (const m of ["walk", "bike", "car"]) {
  let M;
  try { M = await E.internals.getMode(m); } catch (e) { continue; }
  let n = 0, p = 0;
  for (let i = 0; i < M.dist.length; i++) if (M.dist[i] !== Infinity) n++;
  for (const k of ["pred", "predRev", "slotOf"]) if (M[k]) for (let i = 0; i < M[k].length; i++) if (M[k][i] !== -1) p++;
  if (n || p) dirty.push(`${m} dist ${n}, pred/slot ${p}`);
}
process.stdout.write(JSON.stringify({ failAfter: P.failAfter, err, dirty }));
