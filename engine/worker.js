/* Izochrony - engine ve Web Workeru (modul): new Worker("engine/worker.js", { type: "module" }).
 *
 * Výpočty tak neblokují stránku. Obvykle se nepoužívá přímo, ale přes engine/client.js.
 * Data: složka ../data/ vedle složky engine/ (jako v site/), jiná adresa zprávou "configure".
 *
 * Zprávy (stránka -> worker), každá s číslem id:
 *   { cmd: "configure", data }                              adresa dat (před prvním výpočtem)
 *   { cmd: "meta", id }                                     -> meta.json
 *   { cmd: "compute", id, q, channel, low, partial }        izochrona
 *   { cmd: "route", id, q, target, channel, low }           trasa
 *   { cmd: "combine", id, results, op }                     spojení výsledků ("any" | "all")
 *   { cmd: "prefetch", id, what, date }                     načtení dat dopředu
 *   { cmd: "warmup", id, q }                                zahřátí malým výpočtem (nízká priorita)
 * Odpovědi: { id, progress } (text), { id, partial } (průběžná izochrona), { id, result }, { id, error }.
 * Výpočty jdou za sebou. Novější dotaz téhož kanálu (channel) starší, který ještě nezačal, přeskočí
 * (error "superseded") - dotaz s low: true přeskočí i jakýkoli novější dotaz bez low.
 */
import * as E from "./engine.js";

E.configure({ data: new URL("../data/", import.meta.url).href });

const latestOf = new Map();   // kanál -> poslední id
let mainSeq = 0;              // počet dotazů bez low (low dotaz se přeskočí, když přibude další)
const send = (msg, transfer) => self.postMessage(msg, transfer || []);
const errText = (e) => (e instanceof E.Superseded ? "superseded" : e instanceof E.DataChanged ? "data-changed"
  : String((e && e.message) || e));

self.onmessage = async (ev) => {
  const d = ev.data, id = d.id;
  try {
    switch (d.cmd) {
      case "configure":
        E.configure({ data: d.data });
        return;
      case "meta":
        send({ id, result: await E.loadMeta() });
        return;
      case "prefetch":
        await E.prefetch(d.what, d.date);
        send({ id, result: true });
        return;
      case "warmup": {   // nízká priorita: přeskočí ho jakýkoli dotaz, který přišel po něm
        const seq0 = mainSeq;
        send({ id, result: await E.warmup(d.q, { skipIf: () => seq0 !== mainSeq }) });
        return;
      }
      case "combine": {   // mimo frontu: nepoužívá pole sítí
        const r = await E.combine(d.results, d.op);
        send({ id, result: r }, E.transferables(r));
        return;
      }
      case "compute":
      case "route": {
        const chan = d.channel ?? "default", low = !!d.low;
        latestOf.set(chan, id);
        if (!low) mainSeq++;
        const seq0 = mainSeq;
        const skipIf = () => latestOf.get(chan) !== id || (low && seq0 !== mainSeq);
        const onProgress = (text) => send({ id, progress: text });
        if (d.cmd === "route") {
          send({ id, result: await E.route(d.q, d.target, { onProgress, skipIf }) });
        } else {
          const onPartial = d.partial ? (p) => send({ id, partial: p }, E.transferables(p)) : null;
          const r = await E.compute(d.q, { onProgress, onPartial, skipIf });
          send({ id, result: r }, E.transferables(r));
        }
        return;
      }
      default:
        throw new Error(`Neznámý příkaz ${d.cmd}`);
    }
  } catch (e) {
    if (id !== undefined) send({ id, error: errText(e) });
  }
};
