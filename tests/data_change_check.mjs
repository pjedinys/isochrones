// Nové sestavení dat během otevřené stránky: po volání, které stahovalo, engine zjistí změnu verze
// (meta.json), zahodí data v paměti a skončí chybou DataChanged. Další volání načte data znovu.
// Použití: node tests/data_change_check.mjs <site> '<json>'
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import * as E from "../engine/engine.js";
const [, , siteDir, json] = process.argv;
const P = JSON.parse(json);
let newBuilt = null;
E.configure({
  data: "data/", fetch: async (url) => {
    const f = String(url).split("?")[0];
    const buf = await readFile(join(siteDir, f));
    if (newBuilt && f.endsWith("meta.json")) {
      const m = JSON.parse(buf.toString("utf-8"));
      m.built = newBuilt;
      return new Response(JSON.stringify(m));
    }
    return new Response(buf);
  },
});
const q = (p) => ({ mode: "walk", minutes: 15, lat: p[0], lon: p[1] });
const out = [];
async function step(label, fn) {
  try { const r = await fn(); out.push(`${label}: ok ${r.a.nt.length}`); } catch (e) { out.push(`${label}: ${e.name || "Error"} ${e.message}`); }
}
await step("A", () => E.compute(q(P.a)));
newBuilt = "nove-sestaveni";
await step("A bez stahování", () => E.compute(q(P.a)));
await step("B se stahováním", () => E.compute(q(P.b)));
await step("B znovu", () => E.compute(q(P.b)));
await step("A znovu", () => E.compute(q(P.a)));
process.stdout.write(JSON.stringify(out));
