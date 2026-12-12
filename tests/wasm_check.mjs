// Pěší odchod MHD s WebAssembly SIMD a v čistém JS musí dát bit po bitu totéž.
// Použití: node tests/wasm_check.mjs <site-dir> wasm|js '<json se seznamem dotazů>'
import { createHash } from "node:crypto";
import { engineFor } from "./engine_node.mjs";

const [, , siteDir, how, queriesJson] = process.argv;
if (how === "js") globalThis.IZOCHRONY_NO_WASM = true;   // engine se ptá až při prvním výpočtu
const E = engineFor(siteDir);
const out = [];
for (const q of JSON.parse(queriesJson)) {
  const r = await E.compute(q), h = createHash("sha1");
  for (const f of ["nx", "ny", "nt", "ea", "eb", "ew", "eh", "ec"]) h.update(new Uint8Array(r.a[f].buffer, r.a[f].byteOffset, r.a[f].byteLength));
  out.push({ hash: h.digest("hex"), simd: !!r.meta.egress_simd });
}
console.log(JSON.stringify(out));
