// Spojení výpočtů na různých sítích (auto A + MHD B): čas auta pokračuje pěšky i do vedlejších ulic pěší
// sítě, ne jen do uzlů 40 m od silnice. Vypíše počet uzlů B zrychlených autem A, porušení
// "aspoň jednoho" <= vlastní čas a "všech najednou" >= vlastní čas a dobu spojení.
// Použití: node tests/combine_mixed_check.mjs <site> '<json>'
import { engineFor } from "./engine_node.mjs";
const [, , siteDir, json] = process.argv;
const E = engineFor(siteDir);
const P = JSON.parse(json);
const rA = await E.compute(P.a), rB = await E.compute(P.b);
const own = [...rA.a.nt, ...rB.a.nt], nA = rA.a.nt.length;
const out = {};
for (const op of ["any", "all"]) {
  const t0 = performance.now();
  const c = await E.combine([rA, rB], op);
  const ms = Math.round(performance.now() - t0);
  let bad = 0;
  for (let k = 0; k < own.length; k++) {
    if (own[k] === 65535) continue;
    if (op === "any" ? c.a.nt[k] > own[k] + 1 : c.a.nt[k] !== 65535 && c.a.nt[k] + 1 < own[k]) bad++;
  }
  out[op] = { ms, bad };
  if (op === "any") {
    let n = 0, faster = 0;
    for (let i = 0; i < rB.a.nt.length; i++) {
      if (rB.a.nt[i] === 65535) continue;
      n++;
      if (c.a.nt[nA + i] + 60 < rB.a.nt[i]) faster++;
    }
    Object.assign(out[op], { walkNodesB: n, fasterViaA: faster });
  } else {
    let n = 0;
    for (const v of c.a.nt) if (v !== 65535 && v <= c.budget) n++;
    out[op].reached = n;
  }
}
process.stdout.write(JSON.stringify(out));
