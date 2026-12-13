// Jízdy trasy MHD z engine/engine.js: počet bodů čáry proti počtu zastávek (po tvarech je jich víc).
// Použití: node tests/shape_route_check.mjs <site> '<json>'
import { engineFor } from "./engine_node.mjs";
const [, , siteDir, json] = process.argv;
const E = engineFor(siteDir);
const q = JSON.parse(json);
const r = await E.route(q, q.to);
const out = [];
for (const o of r.options) for (const l of o.legs) if (l.route) {
  out.push({ name: l.route.name, type: l.route.type, stops: l.stops, points: l.line.length });
}
process.stdout.write(JSON.stringify(out));
