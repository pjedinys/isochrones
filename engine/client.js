/* Izochrony - klient pro hlavní vlákno stránky. Výpočty běží ve Web Workeru (engine/worker.js).
 *
 *   import { IsochroneEngine } from "./engine/client.js";
 *   const engine = new IsochroneEngine();                       // data: ../data/ vedle engine/
 *   const iso = await engine.compute({ lat: 50.087, lon: 14.421, mode: "walk", minutes: 15 });
 *
 * workers > 1: víc workerů, každý kanál (výpočet, vrstva) zůstává u jednoho z nich, takže různé
 * kanály počítají souběžně (porovnání A x B). Každý worker má vlastní data v paměti.
 * Popis dotazů a výsledků: engine/DOCS.md.
 */
export class IsochroneEngine {
  /** worker: adresa engine/worker.js (výchozí vedle tohoto souboru), data: adresa složky s daty,
   *  workers: nejvýš kolik workerů (spouštějí se, až je potřeba další kanál). */
  constructor({ worker, data, workers = 1 } = {}) {
    this._url = worker || new URL("./worker.js", import.meta.url);
    this._data = data ? new URL(data, globalThis.location?.href).href : null;
    this._max = Math.max(1, workers | 0);
    this._ws = [];               // { w, busy }
    this._aff = new Map();       // kanál -> index workeru
    this._id = 0;
    this._pending = new Map();   // id -> { resolve, reject, onProgress, onPartial, wi }
    this._spawn();
  }

  /** První worker (kvůli zpětné kompatibilitě). */
  get worker() { return this._ws[0].w; }

  _spawn() {
    const wi = this._ws.length, w = new Worker(this._url, { type: "module" });
    w.onmessage = (ev) => this._receive(ev.data);
    w.onerror = (ev) => {   // worker se nespustil (chybná adresa, syntaxe) - odmítnout jeho dotazy
      const err = new Error(ev.message || "Engine (Web Worker) se nepodařilo spustit");
      for (const [id, p] of this._pending) if (p.wi === wi) { p.reject(err); this._pending.delete(id); }
    };
    if (this._data) w.postMessage({ cmd: "configure", data: this._data });
    this._ws.push({ w, busy: 0 });
    return wi;
  }

  // worker pro kanál: už přidělený - nový kanál dostane worker, kterému ještě žádný kanál nepatří,
  // jinak nový (do počtu workers), jinak nejméně vytížený
  _pick(key) {
    if (this._aff.has(key)) return this._aff.get(key);
    const owned = new Set(this._aff.values());
    let wi = this._ws.findIndex((_, i) => !owned.has(i));
    if (wi < 0) wi = this._ws.length < this._max ? this._spawn() : this._idlest();
    this._aff.set(key, wi);
    return wi;
  }
  _idlest() {
    let best = 0;
    for (let i = 1; i < this._ws.length; i++) if (this._ws[i].busy < this._ws[best].busy) best = i;
    return best;
  }

  _receive({ id, progress, partial, result, error }) {
    const p = this._pending.get(id);
    if (!p) return;
    if (progress !== undefined) { if (p.onProgress) p.onProgress(progress); return; }
    if (partial !== undefined) { if (p.onPartial) p.onPartial(partial); return; }
    this._pending.delete(id);
    this._ws[p.wi].busy--;
    if (error === "data-changed" && this.onDataChanged) this.onDataChanged();   // nové sestavení dat na serveru
    if (error !== undefined) p.reject(new Error(error)); else p.resolve(result);
  }

  _call(wi, msg, handlers = {}) {
    const id = ++this._id;
    return new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject, wi, ...handlers });
      this._ws[wi].busy++;
      this._ws[wi].w.postMessage({ ...msg, id });
    });
  }

  /** Obsah meta.json: módy, parametry, dny s jízdními řády. */
  meta() { return this._call(0, { cmd: "meta" }); }

  /** Izochrona. channel: novější dotaz téhož kanálu starší (dosud nezačatý) přeskočí - Promise pak
   *  skončí chybou "superseded" (isSuperseded). low: přeskočí ho i jakýkoli novější dotaz téhož workeru.
   *  onPartial(výsledek): okolí bodu dřív, než se dotáhnou data pro celý dosah. */
  compute(query, { channel = "default", low = false, onProgress, onPartial } = {}) {
    return this._call(this._pick(channel), { cmd: "compute", q: query, channel, low, partial: !!onPartial },
                      { onProgress, onPartial });
  }

  /** Trasa z bodu dotazu do target [lat, lon] (při query.arrive z target do bodu). near: kanál výpočtu,
   *  u jehož workeru se má trasa počítat (má už načtená data okolí). */
  route(query, target, { channel = "route", low = false, near, onProgress } = {}) {
    const wi = near !== undefined && this._aff.has(near) ? this._aff.get(near) : this._pick(channel);
    return this._call(wi, { cmd: "route", q: query, target, channel, low }, { onProgress });
  }

  /** Spojení výsledků compute: "any" (aspoň jedním, nejrychlejší čas) nebo "all" (všemi, nejpomalejší). */
  combine(results, op = "any") {
    const plain = results.map(r => ({ origin: r.origin, budget: r.budget, meta: r.meta, parts: r.parts, a: r.a }));
    return this._call(this._idlest(), { cmd: "combine", results: plain, op });
  }

  /** Načtení dat dopředu ve všech spuštěných workerech: "transit" (zastávky, jízdní řád dne, pěší síť),
   *  nebo mód "walk" | "bike" | "car". */
  prefetch(what = "transit", date = null) {
    return Promise.all(this._ws.map((_, wi) => this._call(wi, { cmd: "prefetch", what, date })));
  }

  /** Zahřátí spuštěných workerů malým výpočtem na pozadí: query jako u compute (nanejvýš 10 min).
   *  Přeskočí ho jakýkoli dotaz, který přijde dřív, než začne. */
  warmup(query) {
    return Promise.all(this._ws.map((_, wi) => this._call(wi, { cmd: "warmup", q: query }).catch(() => false)));
  }

  /** Ukončí workery - nevyřízené dotazy skončí chybou. */
  terminate() {
    for (const x of this._ws) x.w.terminate();
    for (const p of this._pending.values()) p.reject(new Error("terminated"));
    this._pending.clear();
  }
}

/** Dotaz přeskočený novějším (není to chyba výpočtu). */
export const isSuperseded = (e) => !!e && e.message === "superseded";
