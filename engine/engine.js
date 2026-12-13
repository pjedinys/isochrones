/* Izochrony - výpočetní engine (ES modul, bez závislostí).
 *
 * Izochrony (kam se z bodu dostanete za čas, i "odkud do bodu"), trasy a navigace pěšky, na kole,
 * autem a MHD (range RAPTOR) nad dlaždicovými daty, která připraví `python -m izochrony export`.
 * Běží v prohlížeči (Web Worker: engine/worker.js + engine/client.js) i v Node 18+.
 * Veřejné API je na konci souboru (configure, loadMeta, compute, route, combine, prefetch),
 * popis dotazů, výsledků a formátů dat je v engine/DOCS.md.
 *
 * Algoritmy jsou přepisem Python verze (izochrony/graph.py, raptor.py, transit.py,
 * isochrone.py: _emit_edges) - ta slouží jako reference v testech shody (tests/).
 */

const R = 6378137;
const INF = Infinity;
const INF32 = 1 << 30;
const NONE16 = 65535;
let META = null;
const MODES = {};       // mode -> graf (dlaždice načtené podle potřeby)
let STOPS = null;       // zastávky MHD + pěší přestupy
const TT = new Map();   // datum -> jízdní řád dne

// ---------------------------------------------------------------- pomocné
const toMerc = (lon, lat) => [R * lon * Math.PI / 180, R * Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360))];
const scaleAt = (lat) => 1 / Math.cos(lat * Math.PI / 180);   // jednotek 3857 na 1 m

// stažená data a čas čekání na ně za právě běžící výpočet ({bytes, ms}) - předčtení na pozadí
// předává null, aby se mu nepřičítalo (běží souběžně s výpočtem)
let ACC = null;
let VER = "";                       // verze dat (meta.built): součást URL -> neměnné soubory
let GEN = 0;                        // generace dat v paměti (dropData ji zvýší, pozdní načtení se zahodí)
let LOADED = false;                 // od poslední kontroly verze se něco stahovalo
let BASE = "data/";                 // adresa složky s daty (configure)
let FETCH = (...a) => fetch(...a);  // v Node / testech vlastní čtení souborů (configure)
const dataUrl = (path) => BASE + path + (VER ? `?v=${encodeURIComponent(VER)}` : "");
async function loadMeta() {
  if (!META) {
    const r = await fetchOk(BASE + "meta.json", { cache: "no-cache" });
    META = await r.json(); VER = META.built;
  }
  return META;
}
// Stahování: nanejvýš 12 souběžně (víc najednou GitHub Pages občas odmítne - 503) a přechodné chyby
// (5xx, 429, výpadek sítě) se zkusí znovu po 0,25 / 0,75 / 2,25 s - 404 apod. se opakováním nespraví.
const NET_MAX = 12, netWait = [];
let netActive = 0;
async function netSlot() {
  if (netActive < NET_MAX) { netActive++; return; }
  await new Promise(r => netWait.push(r));   // místo předá uvolněné stahování (netFree)
}
function netFree() { const next = netWait.shift(); if (next) next(); else netActive--; }
async function fetchOk(url, init) {
  let last;
  for (let a = 0; a < 4; a++) {
    if (a) await new Promise(res => setTimeout(res, 250 * 3 ** (a - 1)));
    await netSlot();
    let r;
    try { r = await FETCH(url, init); } catch (e) { last = e; continue; } finally { netFree(); }
    if (r.ok) return r;
    last = new Error(`Nelze načíst ${url} (${r.status})`);
    if (r.status < 500 && r.status !== 429) break;
  }
  throw last;
}
async function fetchBin(url, acc = ACC) {
  const r = await fetchOk(url);
  let buf = await r.arrayBuffer();
  LOADED = true;
  if (acc) acc.bytes += buf.byteLength;
  const h = new Uint8Array(buf, 0, 2);
  if (h[0] === 0x1f && h[1] === 0x8b) {   // .gz bez Content-Encoding -> rozbalit tady
    buf = await new Response(new Blob([buf]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer();
  }
  return buf;
}

class Reader {
  constructor(buf, magic) {
    this.buf = buf; this.dv = new DataView(buf); this.off = 4;
    const m = String.fromCharCode(...new Uint8Array(buf, 0, 4));
    if (m !== magic) throw new Error(`Špatný formát dat (${m}, čekáno ${magic}) - obnovte stránku`);
  }
  u32() { const v = this.dv.getUint32(this.off, true); this.off += 4; return v; }
  arr(T, n) {   // každé pole je zarovnané na 4 B (izochrony/export.py: _pad)
    const a = new T(this.buf, this.off, n);
    this.off += Math.ceil(n * T.BYTES_PER_ELEMENT / 4) * 4;
    return a;
  }
  planes(T, n) {   // pole uložené po bajtových rovinách (export.py: _planes)
    const k = T.BYTES_PER_ELEMENT, src = new Uint8Array(this.buf, this.off, n * k), out = new T(n);
    const ob = new Uint8Array(out.buffer);
    for (let b = 0; b < k; b++) { const o = b * n; for (let i = 0; i < n; i++) ob[i * k + b] = src[o + i]; }
    this.off += Math.ceil(n * k / 4) * 4;
    return out;
  }
  coords(n, base, packed) {   // souřadnice: buď přímo, nebo rozdíly od rohu obálky v rovinách
    if (!packed) return this.arr(Int32Array, n);
    const d = this.planes(Int32Array, n);
    let v = base;
    for (let i = 0; i < n; i++) { v += d[i]; d[i] = v; }
    return d;
  }
}

class Heap {   // binární halda (čas, uzel)
  constructor() { this.k = new Float64Array(1 << 16); this.v = new Int32Array(1 << 16); this.n = 0; }
  push(key, val) {
    if (this.n === this.k.length) {
      const k = new Float64Array(this.n * 2); k.set(this.k); this.k = k;
      const v = new Int32Array(this.n * 2); v.set(this.v); this.v = v;
    }
    let i = this.n++;
    const K = this.k, V = this.v;
    while (i > 0) {
      const p = (i - 1) >> 1;
      if (K[p] <= key) break;
      K[i] = K[p]; V[i] = V[p]; i = p;
    }
    K[i] = key; V[i] = val;
  }
  pop() {   // vrací uzel - klíč je v this.top
    const K = this.k, V = this.v;
    this.top = K[0];
    const out = V[0], key = K[--this.n], val = V[this.n];
    let i = 0;
    for (;;) {
      let c = 2 * i + 1;
      if (c >= this.n) break;
      if (c + 1 < this.n && K[c + 1] < K[c]) c++;
      if (K[c] >= key) break;
      K[i] = K[c]; V[i] = V[c]; i = c;
    }
    K[i] = key; V[i] = val;
    return out;
  }
}

// Monotónní fronta s celočíselnými klíči (Dial): kruh kbelíků po jedné jednotce, vybírá se nejmenší
// neprázdný kbelík. Klíč nového prvku nesmí být menší než poslední vybraný a rozsah klíčů ve frontě
// musí být menší než počet kbelíků (2^18 = 7,3 h v desetinách sekundy).
class Buckets {
  constructor(bits = 18) {
    this.size = 1 << bits; this.mask = this.size - 1; this.head = new Int32Array(this.size).fill(-1);
    this.val = new Int32Array(1 << 16); this.nxt = new Int32Array(1 << 16);
    this.n = 0; this.used = 0; this.free = -1; this.cur = 0; this.top = 0;
  }
  clear() {   // prázdná fronta má všechny kbelíky prázdné (pop je vyprazdňuje)
    if (this.n) { this.head.fill(-1); this.n = 0; }
    this.used = 0; this.free = -1;
  }
  push(key, v) {
    let i = this.free;
    if (i >= 0) this.free = this.nxt[i];
    else {
      if (this.used === this.val.length) {
        const a = new Int32Array(this.used * 2); a.set(this.val); this.val = a;
        const b = new Int32Array(this.used * 2); b.set(this.nxt); this.nxt = b;
      }
      i = this.used++;
    }
    if (this.n === 0 || key < this.cur) this.cur = key;
    const b = key & this.mask;
    this.val[i] = v; this.nxt[i] = this.head[b]; this.head[b] = i; this.n++;
  }
  pop() {   // vrací hodnotu, klíč je v this.top
    const H = this.head, m = this.mask;
    let c = this.cur;
    while (H[c & m] < 0) c++;
    const b = c & m, i = H[b];
    H[b] = this.nxt[i]; this.nxt[i] = this.free; this.free = i; this.n--;
    this.cur = c; this.top = c;
    if (this.fk) this.ftop = this.fk[i];
    return this.val[i];
  }
  // přesný klíč (sekundy, float) v kbelíku po 0,1 s: uvnitř kbelíku libovolné pořadí, takže Dijkstra
  // je label-correcting (zlepšený uzel se rozvine znovu) - výsledek přesný, pořadí přibližné
  pushF(t, v) {
    if (!this.fk || this.fk.length < this.val.length) { const f = new Float64Array(this.val.length); if (this.fk) f.set(this.fk); this.fk = f; }
    const before = this.used, fr = this.free;
    this.push(Math.floor(t * 10), v);
    const i = fr >= 0 ? fr : before;
    if (this.fk.length < this.val.length) { const f = new Float64Array(this.val.length); f.set(this.fk); this.fk = f; }
    this.fk[i] = t;
  }
}

class IntList {
  constructor(cap = 1 << 14) { this.a = new Int32Array(cap); this.n = 0; }
  push(x) {
    if (this.n === this.a.length) { const b = new Int32Array(this.n * 2); b.set(this.a); this.a = b; }
    this.a[this.n++] = x;
  }
  view() { return this.a.subarray(0, this.n); }
}

// ---------------------------------------------------------------- graf po dlaždicích
const MODE_P = {};
async function getMode(mode, acc = ACC) {
  if (MODES[mode]) return MODES[mode];
  if (!MODE_P[mode]) MODE_P[mode] = loadMode(mode).catch(e => { delete MODE_P[mode]; throw e; });
  const t = performance.now(), M = await MODE_P[mode];
  if (acc) acc.ms += performance.now() - t;
  return M;
}
async function loadMode(mode) {
  const gen = GEN, idx = await (await fetchOk(dataUrl(`${mode}/index.json`))).json();
  LOADED = true;
  const nt = idx.tiles.length, starts = new Int32Array(nt);
  for (let i = 0; i < nt; i++) starts[i] = idx.tiles[i][0];
  const M = { mode, n: idx.n, vmax: idx.vmax, index: idx.tiles, starts, tiles: new Array(nt), pending: new Map(),
              dist: new Float32Array(idx.n).fill(INF), heap: new Heap() };
  if (idx.core) {   // jádro sítě (izochrony/core.py): načítá se místo detailu, kde není potřeba
    Object.assign(M, { core: new Array(nt), corePending: new Map(), coreCfg: idx.core, coreLocal: null });
  }
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const t of idx.tiles) { x0 = Math.min(x0, t[2]); y0 = Math.min(y0, t[3]); x1 = Math.max(x1, t[4]); y1 = Math.max(y1, t[5]); }
  M.extent = [x0, y0, x1, y1];
  if (gen === GEN) MODES[mode] = M;
  return M;
}

// Všechny dlaždice (detail, jádro, obrácené) mají stejný tvar objektu: stejná pole ve stejném pořadí.
// Smyčky hledání a sestavení výsledku pak V8 optimalizuje pro jeden tvar - se třemi tvary byly po
// střídání módů až 3x pomalejší (sestavení auta 60 min po MHD 33 ms místo 10 ms).
function adjObj(f) {
  return { start: f.start, n: f.n ?? 0, nc: f.nc ?? 0, core: !!f.core, ids: f.ids ?? null, x: f.x, y: f.y,
           eptr: f.eptr, tgt: f.tgt, ws: f.ws, wd: f.wd ?? null, ef: f.ef ?? null, ex: f.ex, ey: f.ey,
           extSlot: f.extSlot, snap: f.snap ?? null, hide: f.hide ?? null, cls: f.cls ?? null, mid: f.mid ?? null,
           inE: f.inE ?? null, rev: null };
}

function parseTile(buf, start, row) {
  const r = new Reader(buf, "IT02");
  const n = r.u32(), E = r.u32(), nExt = r.u32(), flags = r.u32(), pk = (flags & 64) !== 0;
  const x = r.coords(n, row[2], pk), y = r.coords(n, row[3], pk), deg = r.arr(Uint8Array, n);
  const dt = pk ? r.planes(Int32Array, E) : r.arr(Int32Array, E), w = pk ? r.planes(Uint16Array, E) : r.arr(Uint16Array, E);
  const extE = r.arr(Uint32Array, nExt), ex = r.arr(Int32Array, nExt), ey = r.arr(Int32Array, nExt);
  const snap = flags & 1 ? r.arr(Uint8Array, n) : null;
  const hide = flags & 2 ? r.arr(Uint8Array, (E + 7) >> 3) : null;   // souběžné čáry: nekreslit
  const cls = flags & 4 ? r.arr(Uint8Array, E) : null;                // třída silnice (bity jako v jádru)
  let mid = null;   // osa ulice místo dvou chodníků (jen kreslení): konce, zdroje času, čas úseku
  if (flags & 8) {
    const k = r.u32();
    mid = { k, x1: r.arr(Int32Array, k), y1: r.arr(Int32Array, k), x2: r.arr(Int32Array, k), y2: r.arr(Int32Array, k),
            na1: r.arr(Int32Array, k), nb1: r.arr(Int32Array, k), na2: r.arr(Int32Array, k), nb2: r.arr(Int32Array, k),
            oa1: r.arr(Uint16Array, k), ob1: r.arr(Uint16Array, k), oa2: r.arr(Uint16Array, k), ob2: r.arr(Uint16Array, k),
            t: r.arr(Uint16Array, k) };
  }
  const eptr = new Uint32Array(n + 1), tgt = new Int32Array(E), ws = new Float32Array(E);
  for (let i = 0, e = 0; i < n; i++) {
    eptr[i + 1] = eptr[i] + deg[i];
    for (let k = 0; k < deg[i]; k++, e++) { tgt[e] = start + i + dt[e]; ws[e] = w[e] * 0.1; }
  }
  const extSlot = new Int32Array(E).fill(-1);
  for (let k = 0; k < nExt; k++) extSlot[extE[k]] = k;
  const inE = flags & 16 ? readIn(r) : null;
  return adjObj({ start, n, x, y, eptr, tgt, ws, wd: w, ex, ey, extSlot, snap, hide, cls, mid, inE });
}

// Dlaždice jádra (CT01): uzly jádra s místním indexem, jejich hrany (přímé s třídou silnice,
// zkratky s 0) a souřadnice cílů mimo dlaždici. M.coreLocal[u] = index uzlu v jeho dlaždici jádra.
// vjezdy z jiných dlaždic: zdroj (id), cíl (místní index v dlaždici), čas, souřadnice zdroje
function readIn(r) {
  const k = r.u32();
  return { k, src: r.arr(Int32Array, k), loc: r.arr(Uint16Array, k), w: r.arr(Uint16Array, k),
           x: r.arr(Int32Array, k), y: r.arr(Int32Array, k) };
}

function parseCore(M, buf, start, row) {
  const r = new Reader(buf, "CT01");
  const nc = r.u32(), E = r.u32(), nExt = r.u32(), cflags = r.u32(), pk = (cflags & 2) !== 0;
  const loc = r.arr(Uint16Array, nc), x = r.coords(nc, row[2], pk), y = r.coords(nc, row[3], pk), deg = r.arr(Uint8Array, nc);
  const dt = pk ? r.planes(Int32Array, E) : r.arr(Int32Array, E), w = pk ? r.planes(Uint16Array, E) : r.arr(Uint16Array, E);
  const ef = r.arr(Uint8Array, E);
  const extE = r.arr(Uint32Array, nExt), ex = r.arr(Int32Array, nExt), ey = r.arr(Int32Array, nExt);
  const eptr = new Uint32Array(nc + 1), tgt = new Int32Array(E), ws = new Float32Array(E), ids = new Int32Array(nc);
  if (!M.coreLocal) M.coreLocal = new Int32Array(M.n).fill(-1);
  for (let i = 0, e = 0; i < nc; i++) {
    ids[i] = start + loc[i];
    M.coreLocal[ids[i]] = i;
    eptr[i + 1] = eptr[i] + deg[i];
    for (let k = 0; k < deg[i]; k++, e++) { tgt[e] = start + dt[e]; ws[e] = w[e] * 0.1; }
  }
  const extSlot = new Int32Array(E).fill(-1);
  for (let k = 0; k < nExt; k++) extSlot[extE[k]] = k;
  const inE = cflags & 1 ? readIn(r) : null;
  return adjObj({ start, nc, ids, x, y, eptr, tgt, ws, ef, ex, ey, extSlot, inE, core: true });
}

// Obrácené hrany dlaždice (pro výpočet "do bodu"): hrany u -> v jako v <- u, uvnitř dlaždice z jejích
// hran, z jiných dlaždic z tabulky vjezdů. Stejná pole jako dopředná dlaždice (eptr, tgt, ws, extSlot,
// ex, ey), takže Dijkstra i hranice načtené oblasti fungují beze změny. Staví se při první potřebě.
function revOf(M, O) {
  if (O.rev) return O.rev;
  const isC = !!O.core, n = isC ? O.nc : O.n, end = O.start + (isC ? M.index[tileOf(M, O.start)][1] : O.n);
  const locOf = (v) => (isC ? M.coreLocal[v] : v - O.start);
  const cnt = new Uint32Array(n + 1), inE = O.inE, kIn = inE ? inE.k : 0;
  const srcOf = isC ? O.ids : null;
  for (let u = 0; u < n; u++) for (let e = O.eptr[u]; e < O.eptr[u + 1]; e++) {
    const v = O.tgt[e];
    if (v >= O.start && v < end) { const l = locOf(v); if (l >= 0) cnt[l + 1]++; }
  }
  for (let k = 0; k < kIn; k++) { const l = locOf(O.start + inE.loc[k]); if (l >= 0) cnt[l + 1]++; }
  for (let i = 0; i < n; i++) cnt[i + 1] += cnt[i];
  const E = cnt[n], tgt = new Int32Array(E), ws = new Float32Array(E), extSlot = new Int32Array(E).fill(-1);
  const wd = O.wd ? new Uint16Array(E) : null;   // desetiny sekundy (jen detail dlaždic)
  const fill = cnt.slice(0, n);
  for (let u = 0; u < n; u++) {
    const gu = isC ? srcOf[u] : O.start + u;
    for (let e = O.eptr[u]; e < O.eptr[u + 1]; e++) {
      const v = O.tgt[e];
      if (v < O.start || v >= end) continue;
      const l = locOf(v);
      if (l < 0) continue;
      const j = fill[l]++;
      tgt[j] = gu; ws[j] = O.ws[e];
      if (wd) wd[j] = O.wd[e];
    }
  }
  for (let k = 0; k < kIn; k++) {
    const l = locOf(O.start + inE.loc[k]);
    if (l < 0) continue;
    const j = fill[l]++;
    tgt[j] = inE.src[k]; ws[j] = inE.w[k] * 0.1; extSlot[j] = k;
    if (wd) wd[j] = inE.w[k];
  }
  O.rev = adjObj({ start: O.start, n: O.n, nc: O.nc, ids: O.ids, x: O.x, y: O.y, eptr: cnt, tgt, ws, wd, extSlot,
                   ex: inE ? inE.x : new Int32Array(0), ey: inE ? inE.y : new Int32Array(0), core: isC });
  return O.rev;
}

// dlaždice uzlu (poslední dlaždice se začátkem <= uzel): tabulka po 1024 uzlech dá dlaždici prvního
// uzlu bloku, pak nanejvýš pár kroků dopředu (volá se na každý uzel - binární hledání bylo znát)
const TOB_SH = 10;
function tileTable(M) {
  const s = M.starts, nb = (M.n >>> TOB_SH) + 1, tb = new Int32Array(nb);
  for (let b = 0, i = 0; b < nb; b++) {
    const x = b << TOB_SH;
    while (i + 1 < s.length && s[i + 1] <= x) i++;
    tb[b] = i;
  }
  return (M.tob = tb);
}
function tileOf(M, node) {
  const s = M.starts, tb = M.tob || tileTable(M), n = s.length;
  let i = tb[node >>> TOB_SH] | 0;
  while (i + 1 < n && s[i + 1] <= node) i++;
  return i;
}

// mřížka 20 km -> dlaždice, jejichž obálka buňku zasahuje (tilesNear pak nemusí projít všechny dlaždice,
// u MHD se volá pro každou dosaženou zastávku)
const GRID_C = 20000;
function tileGrid(M) {
  if (M.grid) return M.grid;
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const t of M.index) { x0 = Math.min(x0, t[2]); y0 = Math.min(y0, t[3]); x1 = Math.max(x1, t[4]); y1 = Math.max(y1, t[5]); }
  const nx = Math.max(1, Math.floor((x1 - x0) / GRID_C) + 1), ny = Math.max(1, Math.floor((y1 - y0) / GRID_C) + 1);
  const cells = Array.from({ length: nx * ny }, () => []);
  M.index.forEach((t, i) => {
    for (let gy = Math.floor((t[3] - y0) / GRID_C); gy <= Math.floor((t[5] - y0) / GRID_C); gy++)
      for (let gx = Math.floor((t[2] - x0) / GRID_C); gx <= Math.floor((t[4] - x0) / GRID_C); gx++) cells[gy * nx + gx].push(i);
  });
  return (M.grid = { x0, y0, nx, ny, cells, seen: new Int32Array(M.index.length), stamp: 0 });
}
function tilesNear(M, cx, cy, r) {   // dlaždice, jejichž obálka je do r od bodu (jednotky 3857), vzestupně
  const G = M.grid || tileGrid(M), out = [];
  if (!(r >= 0)) return out;
  const ax = Math.max(0, Math.floor((cx - r - G.x0) / GRID_C)), bx = Math.min(G.nx - 1, Math.floor((cx + r - G.x0) / GRID_C));
  const ay = Math.max(0, Math.floor((cy - r - G.y0) / GRID_C)), by = Math.min(G.ny - 1, Math.floor((cy + r - G.y0) / GRID_C));
  const seen = G.seen, st = ++G.stamp, rr = r * r;
  for (let gy = ay; gy <= by; gy++) for (let gx = ax; gx <= bx; gx++) {
    const c = G.cells[gy * G.nx + gx];
    for (let j = 0; j < c.length; j++) {
      const i = c[j];
      if (seen[i] === st) continue;
      seen[i] = st;
      const t = M.index[i];
      const dx = Math.max(t[2] - cx, 0, cx - t[4]), dy = Math.max(t[3] - cy, 0, cy - t[5]);
      if (dx * dx + dy * dy <= rr) out.push(i);
    }
  }
  return out.length > 1 ? out.sort((p, q) => p - q) : out;
}

// stabilní řazení permutace idx podle key[idx[i]] (nezáporné < 2^bits), LSD radix po 11 bitech - vrací
// seřazené pole - idx, nebo tmp (podle počtu průchodů)
const RADIX_CNT = new Int32Array(2048);
function radixBy(idx, key, bits, tmp) {
  let a = idx, b = tmp;
  const cnt = RADIX_CNT, n = a.length;
  for (let sh = 0; sh < bits; sh += 11) {
    cnt.fill(0);
    for (let i = 0; i < n; i++) cnt[(key[a[i]] >>> sh) & 2047]++;
    for (let k = 0, acc = 0; k < 2048; k++) { const c = cnt[k]; cnt[k] = acc; acc += c; }
    for (let i = 0; i < n; i++) { const v = a[i]; b[cnt[(key[v] >>> sh) & 2047]++] = v; }
    const t = a; a = b; b = t;
  }
  return a;
}

// vzestupné řazení nezáporných celých čísel: LSD radix po 12 bitech (statisíce uzlů výrazně rychleji
// než TypedArray.prototype.sort)
function sortNodes(a) {
  const n = a.length;
  if (n < 4096) return a.sort();
  let mx = 0;
  for (let i = 0; i < n; i++) if (a[i] > mx) mx = a[i];
  let src = a, dst = new Int32Array(n);
  const cnt = new Int32Array(4096);
  for (let sh = 0; sh < 32 && (sh === 0 || mx >>> sh); sh += 12) {
    cnt.fill(0);
    for (let i = 0; i < n; i++) cnt[(src[i] >>> sh) & 4095]++;
    for (let k = 0, acc = 0; k < 4096; k++) { const c = cnt[k]; cnt[k] = acc; acc += c; }
    for (let i = 0; i < n; i++) { const v = src[i]; dst[cnt[(v >>> sh) & 4095]++] = v; }
    const t = src; src = dst; dst = t;
  }
  if (src !== a) a.set(src);
  return a;
}

async function loadMany(M, ids, store, pend, file, parse, acc) {
  const need = ids.filter(i => !store[i]);
  let next = 0;
  const one = async () => {
    while (next < need.length) {
      const i = need[next++];
      if (store[i]) continue;
      let p = pend.get(i);
      if (!p) {
        p = fetchBin(dataUrl(`${M.mode}/${file}${i}.bin.gz`), acc).then(buf => { store[i] = parse(buf, M.index[i][0], M.index[i]); pend.delete(i); });
        pend.set(i, p);
      }
      await p;
    }
  };
  const t = performance.now();
  await Promise.all(Array.from({ length: Math.min(12, need.length) }, one));
  if (need.length && acc) acc.ms += performance.now() - t;
  return need.length;
}
const ensureTiles = (M, ids, acc = ACC) => loadMany(M, ids, M.tiles, M.pending, "t", parseTile, acc);
// jádro jen tam, kde není detail (ten je přesnější a jádro nepotřebuje)
const ensureCore = (M, ids, acc = ACC) =>
  loadMany(M, ids.filter(i => !M.tiles[i]), M.core, M.corePending, "c", (buf, start, row) => parseCore(M, buf, start, row), acc);

// Hrany uzlu u: z detailní dlaždice, jinak (useCore) z dlaždice jádra. Vrací [obj, místní index,
// 0 detail / 1 jádro] do připraveného pole, nebo false (uzel bez načtených hran).
function adjOf(M, u, useCore, out, rev = false) {
  const ti = tileOf(M, u), T = M.tiles[ti];
  if (T) { out[0] = rev ? revOf(M, T) : T; out[1] = u - T.start; out[2] = 0; return true; }
  if (useCore && M.core) {
    const C = M.core[ti];
    if (C) { const l = M.coreLocal[u]; if (l >= 0) { out[0] = rev ? revOf(M, C) : C; out[1] = l; out[2] = 1; return true; } }
  }
  return false;
}

// omezený multi-source Dijkstra - časy zůstanou v M.dist (vrací navštívené uzly).
// M.dist je float32: do haldy se musí dávat už zaokrouhlený čas (Math.fround), jinak
// by uzel, jehož čas se uložením zaokrouhlil dolů, vypadal po vyjmutí jako zastaralý
// a nikdy by se nerozvinul. Kde je jen jádro, jdou hrany z něj: časy do uzlů jádra jsou přesné.
// rev: po obrácených hranách - pred: pole předchůdců (trasy) - stop: Set cílových uzlů - po jejich
// usazení se skončí
function dijkstra(M, srcNodes, srcTimes, limit, useCore = false, rev = false, pred = null, stop = null) {
  if (!stop && limit * 10 < (1 << 18) - 70000) return dijkstraB(M, srcNodes, srcTimes, limit, useCore, rev, pred);
  const dist = M.dist, H = M.heap, vis = new IntList();
  H.n = 0;
  for (let i = 0; i < srcNodes.length; i++) {
    const s = srcNodes[i], t = Math.fround(srcTimes[i]);
    if (t <= limit && t < dist[s]) { if (dist[s] === INF) vis.push(s); dist[s] = t; H.push(t, s); if (pred) pred[s] = -1; }
  }
  let left = stop ? stop.size : 0;
  const core = useCore && !!M.core, cl = M.coreLocal;
  let ts = -1, te = -1, T = null, C = null;
  while (H.n) {
    const u = H.pop(), d = H.top;
    if (d > dist[u]) continue;
    if (stop && stop.has(u) && --left === 0) break;
    if (u < ts || u >= te) {
      const ti = tileOf(M, u);
      ts = M.starts[ti]; te = ts + M.index[ti][1];
      T = M.tiles[ti] || null; C = !T && core ? M.core[ti] || null : null;
      if (rev) { if (T) T = revOf(M, T); else if (C) C = revOf(M, C); }
    }
    let O, li;
    if (T) { O = T; li = u - ts; } else if (C && (li = cl[u]) >= 0) O = C; else continue;
    const tgt = O.tgt, ws = O.ws;
    for (let e = O.eptr[li], e1 = O.eptr[li + 1]; e < e1; e++) {
      const v = tgt[e], nd = Math.fround(d + ws[e]);
      if (nd <= limit && nd < dist[v]) {
        if (dist[v] === INF) vis.push(v);
        dist[v] = nd; H.push(nd, v);
        if (pred) pred[v] = u;
      }
    }
  }
  return vis.view().slice();
}

// Dijkstra s frontou po kbelících 0,1 s (izochrony - trasy se zastavením u cíle používají haldu)
function dijkstraB(M, srcNodes, srcTimes, limit, useCore, rev, pred) {
  const dist = M.dist, Q = M.buckets || (M.buckets = new Buckets()), vis = new IntList();
  Q.clear();
  for (let i = 0; i < srcNodes.length; i++) {
    const s = srcNodes[i], t = Math.fround(srcTimes[i]);
    if (t <= limit && t < dist[s]) { if (dist[s] === INF) vis.push(s); dist[s] = t; Q.pushF(t, s); if (pred) pred[s] = -1; }
  }
  const core = useCore && !!M.core, cl = M.coreLocal;
  let ts = -1, te = -1, T = null, C = null;
  while (Q.n) {
    const u = Q.pop(), d = Q.ftop;
    if (d > dist[u]) continue;
    if (u < ts || u >= te) {
      const ti = tileOf(M, u);
      ts = M.starts[ti]; te = ts + M.index[ti][1];
      T = M.tiles[ti] || null; C = !T && core ? M.core[ti] || null : null;
      if (rev) { if (T) T = revOf(M, T); else if (C) C = revOf(M, C); }
    }
    let O, li;
    if (T) { O = T; li = u - ts; } else if (C && (li = cl[u]) >= 0) O = C; else continue;
    const tgt = O.tgt, ws = O.ws;
    for (let e = O.eptr[li], e1 = O.eptr[li + 1]; e < e1; e++) {
      const v = tgt[e], nd = Math.fround(d + ws[e]);
      if (nd <= limit && nd < dist[v]) {
        if (dist[v] === INF) vis.push(v);
        dist[v] = nd; Q.pushF(nd, v);
        if (pred) pred[v] = u;
      }
    }
  }
  return vis.view().slice();
}

// souřadnice uzlu z načteného detailu, jinak z jádra
function xyOf(M, u) {
  const ti = tileOf(M, u), T = M.tiles[ti];
  if (T) return [T.x[u - T.start], T.y[u - T.start]];
  const C = M.core && M.core[ti], l = M.coreLocal ? M.coreLocal[u] : -1;
  return C && l >= 0 ? [C.x[l], C.y[l]] : null;
}

// je hrana u -> v (resp. v -> u při rev) zkratkou jádra (vede přes vedlejší ulice uvnitř dlaždice)?
function isShortcut(M, u, v, rev) {
  const [a, b] = rev ? [v, u] : [u, v], ti = tileOf(M, a);
  if (M.tiles[ti] || !M.core || !M.core[ti]) return -1;
  const C = M.core[ti], l = M.coreLocal[a];
  for (let e = C.eptr[l]; e < C.eptr[l + 1]; e++) if (C.tgt[e] === b) return C.ef[e] ? -1 : ti;
  return -1;
}

function resetDist(M, nodes) { const d = M.dist; for (let i = 0; i < nodes.length; i++) d[nodes[i]] = INF; }

function nodeXY(M, u) { const T = M.tiles[tileOf(M, u)]; return T ? [T.x[u - T.start], T.y[u - T.start]] : null; }

// nejbližší přichytitelné uzly v okolí bodu (vzdálenosti v metrech na zemi)
function nearest(M, mx, my, lat, k, maxM) {
  const sc = scaleAt(lat), r = maxM * sc, best = [];
  for (const ti of tilesNear(M, mx, my, r)) {
    const T = M.tiles[ti]; if (!T) continue;
    for (let i = 0; i < T.n; i++) {
      if (T.snap && !T.snap[i]) continue;
      const dx = T.x[i] - mx, dy = T.y[i] - my;
      if (Math.abs(dx) > r || Math.abs(dy) > r) continue;
      const d = Math.hypot(dx, dy) / sc;
      if (d > maxM) continue;
      if (best.length < k || d < best[best.length - 1][1]) {
        best.push([T.start + i, d]); best.sort((a, b) => a[1] - b[1]); if (best.length > k) best.pop();
      }
    }
  }
  return best;
}

function originSources(M, mx, my, lat) {
  const P = META.params, v = P.walk_kmh / 3.6;
  let near = nearest(M, mx, my, lat, 4, P.snap_max_m);
  // dál od sítě (les, voda, auto mimo silnice, mimo ČR): nejbližší načtený uzel a chůze k němu, hledá se
  // ve zdvojovaném okruhu (ensureNearest / nearReady předem načte dlaždice, kde nejbližší uzel opravdu leží)
  for (let r = 2 * P.snap_max_m; !near.length && r < 4e6; r *= 2) near = nearest(M, mx, my, lat, 1, r);
  if (!near.length) throw new Error("V okolí bodu není žádná síť.");
  return [Int32Array.from(near, n => n[0]), Float64Array.from(near, n => n[1] * P.offnet_detour / v)];
}

// Nejbližší uzel sítě v libovolné vzdálenosti: dlaždice podle vzdálenosti obálky od bodu, načtou se jen
// ty, kde může ležet bližší uzel než dosud nalezený (obvykle 1-2). Vrací vzdálenost v metrech.
async function ensureNearest(M, mx, my, lat) {
  const order = M.index.map((t, i) => [Math.hypot(Math.max(t[2] - mx, 0, mx - t[4]), Math.max(t[3] - my, 0, my - t[5])), i])
    .sort((a, b) => a[0] - b[0]);
  let best = Infinity;
  for (const [d, i] of order) {
    if (d > best) break;
    await ensureTiles(M, [i]);
    const T = M.tiles[i];
    if (!T) continue;
    for (let j = 0; j < T.n; j++) {
      if (T.snap && !T.snap[j]) continue;
      const e = Math.hypot(T.x[j] - mx, T.y[j] - my);
      if (e < best) best = e;
    }
  }
  return best / scaleAt(lat);
}
async function nearReady(M, x, y, lat) {   // v okolí bodu žádný uzel -> dotáhnout dlaždice s nejbližším
  if (!nearest(M, x, y, lat, 1, META.params.snap_max_m).length) await ensureNearest(M, x, y, lat);
}
// Nejbližší uzel sítě k bodu v libovolné vzdálenosti (načte okolí bodu a dlaždici, kde uzel leží):
// [uzel, metry] nebo null. Bod se nikam nepřesouvá - k času se přičte chůze k síti (originSources).
async function nearestAny(M, mx, my, lat) {
  const P = META.params;
  await ensureTiles(M, tilesNear(M, mx, my, (P.snap_max_m + 200) * scaleAt(lat)));
  let [n] = nearest(M, mx, my, lat, 1, P.snap_max_m);
  if (!n) { const d = await ensureNearest(M, mx, my, lat); if (isFinite(d)) [n] = nearest(M, mx, my, lat, 1, d + 1); }
  return n || null;
}
const toLonLat = (x, y) => [x / 6378137 * 180 / Math.PI, (2 * Math.atan(Math.exp(y / 6378137)) - Math.PI / 2) * 180 / Math.PI];

// ---------------------------------------------------------------- výstup pro kreslení
// Port izochrony/isochrone.py: _emit_edges - každý úsek jednou, od dřív dosaženého konce.
// Kde je jen jádro, kreslí se jeho přímé hrany (silnice), zkratky ne. ec[e] = 1, když úsek
// patří mezi hlavní silnice (kreslí se i v malém měřítku), jinak 0.
function buildResult(M, visited, budget, ox, oy, lat, useCore = false) {
  const dist = M.dist, slotOf = M.slotOf || (M.slotOf = new Int32Array(M.n).fill(-1));
  const core = useCore && !!M.core, drawBit = M.coreCfg ? 1 << M.coreCfg.draw : 0;
  const sorted = sortNodes(Int32Array.from(visited));
  // dosažené uzly v načtených dlaždicích (podle meze rychlosti tam leží všechny dosažené)
  const L = sorted.length, reached = new Int32Array(L), X0 = new Float32Array(L), Y0 = new Float32Array(L);
  const objs = new Array(L), loc = new Int32Array(L), kind = new Uint8Array(L);
  let nR = 0, coarse = 0, eTot = 0;   // eTot: horní mez počtu úseků -> pole úseků předem
  // uzly jsou seřazené -> po dlaždicích za sebou: dlaždice (detail, nebo jádro) se hledá jen při změně
  const starts = M.starts, coreLocal = M.coreLocal;
  let ts = 0, te = -1, TO = null, isCore = 0;
  for (let i = 0; i < L; i++) {
    const u = sorted[i];
    if (!(dist[u] <= budget)) continue;
    if (u < ts || u >= te) {
      const ti = tileOf(M, u), T = M.tiles[ti];
      ts = starts[ti]; te = ti + 1 < starts.length ? starts[ti + 1] : M.n;
      if (T) { TO = T; isCore = 0; if (T.mid) eTot += T.mid.k; }   // osy ulic dlaždice (nanejvýš jednou)
      else if (core && M.core[ti]) { TO = M.core[ti]; isCore = 1; }
      else TO = null;
    }
    if (!TO) continue;
    const li = isCore ? coreLocal[u] : u - TO.start;
    if (li < 0) continue;
    slotOf[u] = nR; reached[nR] = u; objs[nR] = TO; loc[nR] = li; kind[nR] = isCore; coarse += isCore;
    X0[nR] = TO.x[li] - ox; Y0[nR] = TO.y[li] - oy; nR++;
    eTot += TO.eptr[li + 1] - TO.eptr[li];
  }
  const EA0 = new Uint32Array(eTot), EB0 = new Uint32Array(eTot), EW0 = new Uint16Array(eTot);
  const EH0 = new Uint8Array(eTot), EC0 = new Uint8Array(eTot);
  // vzdálené konce částečně dosažených úseků: index v slotOf jako -2 - k (slotOf je jinak -1)
  const fx = [], fy = [], fv = [];
  let m = 0;   // počet úseků
  const nt = new Uint16Array(nR);
  for (let i = 0; i < nR;) {   // po bězích uzlů téže dlaždice: pole dlaždice v lokálních proměnných
    const O = objs[i], isC = kind[i] === 1;
    let iEnd = i + 1;
    while (iEnd < nR && objs[iEnd] === O) iEnd++;
    const eptr = O.eptr, tgt = O.tgt, ws = O.ws, ef = O.ef, hide = isC ? null : O.hide, cls = isC ? null : O.cls;
    for (; i < iEnd; i++) {
      const u = reached[i], li = loc[i], tu = dist[u];
      nt[i] = Math.ceil(tu);
      for (let e = eptr[li], e1 = eptr[li + 1]; e < e1; e++) {
        if (isC && !ef[e]) continue;   // zkratka jádra není úsek silnice
        const v = tgt[e], tv = dist[v], pv = tv <= budget ? slotOf[v] : -1;
        // dřív dosažený je v: úsek vydá v, pokud má opačnou hranu v -> u (jinak jednosměrka)
        if (pv >= 0 && !(tu < tv || (tu === tv && u < v))) {
          const P = objs[pv], pl = loc[pv], pC = kind[pv] === 1, pt = P.tgt, pe = P.eptr, pf = P.ef;
          let back = false;
          for (let k = pe[pl], k1 = pe[pl + 1]; k < k1; k++) if (pt[k] === u && (!pC || pf[k])) { back = true; break; }
          if (back) continue;
        }
        EA0[m] = i;
        EH0[m] = hide && (hide[e >> 3] >> (e & 7)) & 1 ? 1 : 0;
        const w = Math.ceil(ws[e]);
        EW0[m] = w < 1 ? 1 : w > NONE16 - 1 ? NONE16 - 1 : w;   // čas úseku (i pro spojování výpočtů)
        const f = isC ? ef[e] : cls ? cls[e] : -1;
        EC0[m] = f < 0 || !drawBit || (f & drawBit) ? 1 : 0;
        if (pv >= 0) { EB0[m++] = pv; continue; }
        // vzdálený konec (souřadnice z dlaždice, nebo z tabulky cílů mimo dlaždici - sousední
        // dlaždice nemusí být načtená)
        let j = slotOf[v];
        if (j <= -2) j = nR - 2 - j;
        else {
          const k = O.extSlot[e];
          if (k >= 0) { fx.push(O.ex[k]); fy.push(O.ey[k]); }
          else if (!isC) { fx.push(O.x[v - O.start]); fy.push(O.y[v - O.start]); }
          else { const lv = coreLocal[v]; fx.push(O.x[lv]); fy.push(O.y[lv]); }
          slotOf[v] = -1 - fx.length; fv.push(v); j = nR + fx.length - 1;
        }
        EB0[m++] = j;
      }
    }
  }
  for (let i = 0; i < nR; i++) slotOf[reached[i]] = -1;
  for (let k = 0; k < fv.length; k++) slotOf[fv[k]] = -1;
  // osa ulice místo dvou chodníků: konec má čas bližšího chodníku + dojití do osy (zdroj -1 = není)
  const mx = [], my = [], mt = [];
  const tOf = (a, oa, b, ob) => Math.min(a >= 0 ? dist[a] + oa * 0.1 : INF, b >= 0 ? dist[b] + ob * 0.1 : INF);
  const nF = fx.length;
  for (let i = 0; i < nR; i++) {
    const T = objs[i];
    if (kind[i] !== 0 || !T.mid || (i && objs[i - 1] === T)) continue;   // každá dlaždice jednou (běhy)
    const D = T.mid;
    for (let k = 0; k < D.k; k++) {
      const t1 = tOf(D.na1[k], D.oa1[k], D.nb1[k], D.ob1[k]), t2 = tOf(D.na2[k], D.oa2[k], D.nb2[k], D.ob2[k]);
      if (Math.min(t1, t2) > budget) continue;
      const first = t1 <= t2;   // úsek od dřív dosaženého konce
      const ia = nR + nF + mx.length, tb = first ? t2 : t1;
      if (first) { mx.push(D.x1[k], D.x2[k]); my.push(D.y1[k], D.y2[k]); }
      else { mx.push(D.x2[k], D.x1[k]); my.push(D.y2[k], D.y1[k]); }
      mt.push(Math.ceil(first ? t1 : t2), tb <= budget ? Math.ceil(tb) : NONE16);
      EA0[m] = ia; EB0[m] = ia + 1; EH0[m] = 0; EC0[m] = 1;
      EW0[m++] = Math.min(NONE16 - 1, Math.max(1, Math.ceil(D.t[k] / 10)));
    }
  }
  const N = nR + nF + mx.length;
  const X = new Float32Array(N), Y = new Float32Array(N), NT = new Uint16Array(N).fill(NONE16);
  X.set(X0.subarray(0, nR)); Y.set(Y0.subarray(0, nR)); NT.set(nt);
  for (let k = 0; k < nF; k++) { X[nR + k] = fx[k] - ox; Y[nR + k] = fy[k] - oy; }
  for (let k = 0, o = nR + nF; k < mx.length; k++) { X[o + k] = mx[k] - ox; Y[o + k] = my[k] - oy; NT[o + k] = mt[k]; }
  const EA = EA0.slice(0, m), EB = EB0.slice(0, m), EW = EW0.slice(0, m), EH = EH0.slice(0, m), EC = EC0.slice(0, m);
  // dosah naráží na okraj dat (= státní hranice)?
  const mg = 1500 * scaleAt(lat), [x0, y0, x1, y1] = M.extent;
  let clipped = false;
  for (let i = 0; i < nR && !clipped; i++) {
    const x = X[i] + ox, y = Y[i] + oy;
    if (x < x0 + mg || x > x1 - mg || y < y0 + mg || y > y1 - mg) clipped = true;
  }
  return { a: { nx: X, ny: Y, nt: NT, ea: EA, eb: EB, ew: EW, eh: EH, ec: EC }, clipped, segments: EA.length, coarse,
           drawOnly: mx.length };
}

// ---------------------------------------------------------------- tvary jízd (izochrony/shapes.py)
// Úsek mezi dvěma po sobě jdoucími zastávkami spoje po kolejích nebo silnicích. Soubory po buňkách podle
// první zastávky úseku (meta.transit.shapes), načtou se až s trasou. Chybí-li úsek nebo buňka, rovně.
const shapeKind = (t) => t === 0 || (t >= 900 && t < 1000) ? 1 : t === 1 || (t >= 400 && t < 500) ? 2
  : t === 2 || (t >= 100 && t < 200) ? 3 : t === 3 || t === 11 || (t >= 200 && t < 300) || (t >= 700 && t < 900) ? 0 : -1;
const shapeKey = (a, b, k) => (a * 1048576 + b) * 8 + k;
const SHAPES = new Map();   // buňka -> Promise<{ m: klíč -> [začátek, počet], xs, ys } | null>
function shapeCell(c) {
  let p = SHAPES.get(c);
  if (!p) {
    p = fetchBin(dataUrl(`transit/shapes/c${c}.bin.gz`), null).then(buf => {
      const r = new Reader(buf, "SH01"), n = r.u32(), np = r.u32();
      const a = r.planes(Uint32Array, n), b = r.planes(Uint32Array, n), k = r.arr(Uint8Array, n);
      const cnt = r.planes(Uint32Array, n), xs = r.planes(Int32Array, np), ys = r.planes(Int32Array, np);
      for (let i = 1; i < np; i++) { xs[i] += xs[i - 1]; ys[i] += ys[i - 1]; }
      const m = new Map();
      for (let i = 0, o = 0; i < n; o += cnt[i++]) m.set(shapeKey(a[i], b[i], k[i]), [o, cnt[i]]);
      return { m, xs, ys };
    }).catch(() => null);   // bez tvarů: rovně
    SHAPES.set(c, p);
  }
  return p;
}
// čáry jízd (seq = zastávky ve skutečném pořadí, kind = síť) podle tvarů úseků
async function shapeLegs(options, S) {
  const sh = META.transit && META.transit.shapes, legs = [];
  for (const o of options) for (const L of o.legs) if (L.seq) legs.push(L);
  if (sh) {
    const cellOf = (s) => Math.floor((S.sy[s] - sh.y0) / sh.cell) * sh.nx + Math.floor((S.sx[s] - sh.x0) / sh.cell);
    const need = new Set();
    for (const L of legs) if (L.kind >= 0) for (let i = 0; i + 1 < L.seq.length; i++) need.add(cellOf(L.seq[i]));
    const cells = new Map();
    await Promise.all([...need].map(async c => cells.set(c, await shapeCell(c))));
    for (const L of legs) {
      if (L.kind < 0) continue;
      const line = [];
      for (let i = 0; i + 1 < L.seq.length; i++) {
        const a = L.seq[i], b = L.seq[i + 1], C = cells.get(cellOf(a)), e = C && C.m.get(shapeKey(a, b, L.kind));
        if (e) for (let q = line.length ? 1 : 0; q < e[1]; q++) line.push([C.xs[e[0] + q], C.ys[e[0] + q]]);
        else { if (!line.length) line.push([S.sx[a], S.sy[a]]); line.push([S.sx[b], S.sy[b]]); }
      }
      if (line.length > 1) L.line = line;
    }
  }
  for (const L of legs) { delete L.seq; delete L.kind; }
}

// ---------------------------------------------------------------- MHD
// názvy zastávek a linek (popis tras), až na vyžádání
let NAMES_P = null;
function getNames() {
  if (!NAMES_P) NAMES_P = (async () => {
    const r = new Reader(await fetchBin(dataUrl("transit/names.bin.gz")), "NM01");
    const nS = r.u32(), nR = r.u32(), dec = new TextDecoder();
    const str = () => { const k = r.u32(); const v = dec.decode(new Uint8Array(r.buf, r.off, k)); r.off += Math.ceil(k / 4) * 4; return v.split("\n"); };
    const stops = str(), rshort = str(), rtype = r.arr(Uint8Array, nR), rcolor = str();
    return { stops, routes: { short: rshort, type: rtype, color: rcolor } };
  })().catch(e => { NAMES_P = null; throw e; });
  return NAMES_P;
}

let STOPS_P = null;
async function getStops(acc = ACC) {
  if (STOPS) return STOPS;
  if (!STOPS_P) STOPS_P = loadStops(acc).catch(e => { STOPS_P = null; throw e; });
  const t = performance.now(), S = await STOPS_P;
  if (acc) acc.ms += performance.now() - t;
  return S;
}
async function loadStops(acc) {
  const gen = GEN, buf = await fetchBin(dataUrl("transit/stops.bin.gz"), acc);
  const pk = String.fromCharCode(...new Uint8Array(buf, 0, 4)) === "TR04";   // TR04: po bajtových rovinách
  const r = new Reader(buf, pk ? "TR04" : "TR03");
  const n = r.u32(), nfp = r.u32();
  const A = (T, k) => (pk ? r.planes(T, k) : r.arr(T, k));
  const ds = (a) => Float64Array.from(a, v => v * 0.1);
  const cum = (a) => { for (let i = 1; i < a.length; i++) a[i] += a[i - 1]; return a; };   // rozdíly -> hodnoty
  const node = A(Int32Array, n), off = ds(A(Uint16Array, n)), slack = Int32Array.from(A(Uint16Array, n));
  const sx = pk ? cum(A(Int32Array, n)) : A(Int32Array, n), sy = pk ? cum(A(Int32Array, n)) : A(Int32Array, n);
  let fpPtr;
  if (pk) { const len = r.planes(Uint32Array, n); fpPtr = new Uint32Array(n + 1); for (let i = 0; i < n; i++) fpPtr[i + 1] = fpPtr[i] + len[i]; }
  else fpPtr = r.arr(Uint32Array, n + 1);
  STOPS = { n, node, off, slack, sx, sy, fpPtr, fpTo: A(Uint32Array, nfp), fpTime: A(Uint16Array, nfp) };
  // kombinovaná docházka: uzel sítě kola/auta a čas od něj na nástupiště (zamknout, zaparkovat)
  STOPS.acc = {};
  for (const m of ["bike", "car"]) STOPS.acc[m] = { node: A(Int32Array, n), off: ds(A(Uint16Array, n)) };
  const S = STOPS;
  if (gen !== GEN) STOPS = null;   // mezitím nová verze dat: do paměti nepatří
  return S;
}

async function getTT(date, acc = ACC) {
  let p = TT.get(date);
  if (!p) {   // TT drží sliby: souběžné předčtení a výpočet stáhnou den jen jednou
    p = loadTT(date, acc);
    TT.set(date, p);
    p.catch(() => TT.delete(date));
    if (TT.size > 3) TT.delete(TT.keys().next().value);
  }
  const t = performance.now(), tt = await p;
  if (acc) acc.ms += performance.now() - t;
  return tt;
}
async function loadTT(date, acc) {
  const r = new Reader(await fetchBin(dataUrl(`transit/tt-${date.replaceAll("-", "")}.bin.gz`), acc), "TT03");
  const nStops = r.u32(), nPat = r.u32(), nTrips = r.u32(), nSt = r.u32(), fl = r.u32(), wide = fl & 1;
  const tripSt = new Uint32Array(nTrips + 1), arr = new Int32Array(nSt), dep = new Int32Array(nSt);
  let patStopPtr, patStops, patTripPtr, flags, patType = null, patRoute = null;
  const cum = (len) => { const p = new Uint32Array(len.length + 1); for (let i = 0; i < len.length; i++) p[i + 1] = p[i] + len[i]; return p; };
  const tripStarts = () => {
    for (let p = 0; p < nPat; p++) {
      const len = patStopPtr[p + 1] - patStopPtr[p];
      for (let t = patTripPtr[p]; t < patTripPtr[p + 1]; t++) tripSt[t + 1] = tripSt[t] + len;
    }
  };
  if (fl & 8) {   // zhuštěno (export.py): délky, rozdíly, jízdní doby a stání po bajtových rovinách
    patStopPtr = cum(r.planes(Uint32Array, nPat));
    patStops = Uint32Array.from(r.planes(nStops < 65536 ? Uint16Array : Uint32Array, patStopPtr[nPat]));
    patTripPtr = cum(r.planes(Uint32Array, nPat));
    const t0 = r.planes(Int32Array, nTrips), seg = r.planes(Int32Array, nSt), dwell = r.planes(Int32Array, nSt);
    flags = r.arr(Uint8Array, nSt);
    patType = r.arr(Uint8Array, nPat);
    patRoute = r.planes(Uint32Array, nPat);
    tripStarts();
    for (let p = 0; p < nPat; p++) for (let t = patTripPtr[p] + 1; t < patTripPtr[p + 1]; t++) t0[t] += t0[t - 1];
    for (let t = 0; t < nTrips; t++) {
      let prev = t0[t];
      for (let s = tripSt[t]; s < tripSt[t + 1]; s++) { arr[s] = prev + seg[s]; dep[s] = arr[s] + dwell[s]; prev = dep[s]; }
    }
  } else {
    patStopPtr = r.arr(Uint32Array, nPat + 1); patStops = r.arr(Uint32Array, patStopPtr[nPat]);
    patTripPtr = r.arr(Uint32Array, nPat + 1);
    const t0 = r.arr(Int32Array, nTrips);
    const Off = wide ? Uint32Array : Uint16Array;   // dny s dálkovými spoji přes 18 h
    const arrOff = r.arr(Off, nSt), depOff = r.arr(Off, nSt);
    flags = r.arr(Uint8Array, nSt);
    if (fl & 2) patType = r.arr(Uint8Array, nPat);    // route_type vzoru (2 = vlak)
    if (fl & 4) patRoute = r.arr(Uint32Array, nPat);  // linka vzoru (index do názvů)
    tripStarts();
    for (let t = 0; t < nTrips; t++) for (let s = tripSt[t]; s < tripSt[t + 1]; s++) { arr[s] = t0[t] + arrOff[s]; dep[s] = t0[t] + depOff[s]; }
  }
  // zastávka -> (vzor, pozice)
  const spPtr = new Uint32Array(nStops + 1);
  for (let i = 0; i < patStops.length; i++) spPtr[patStops[i] + 1]++;
  for (let s = 0; s < nStops; s++) spPtr[s + 1] += spPtr[s];
  const spPat = new Uint32Array(patStops.length), spPos = new Uint16Array(patStops.length), fill = spPtr.slice(0, nStops);
  for (let p = 0; p < nPat; p++) for (let i = patStopPtr[p]; i < patStopPtr[p + 1]; i++) {
    const s = patStops[i], j = fill[s]++; spPat[j] = p; spPos[j] = i - patStopPtr[p];
  }
  return { nStops, nPat, patStopPtr, patStops, patTripPtr, tripSt, arr, dep, flags, spPtr, spPat, spPos, patType, patRoute };
}

// Jízdní řád s obráceným časem (izochrona "do bodu"): čas t -> -t, zastávky vzoru pozpátku, spoje
// vzoru v opačném pořadí (bez předjíždění zůstane pořadí neklesající), nástup <-> výstup.
// RAPTOR nad ním z času -A počítá nejpozdější odjezd, kterým se do cíle dojede do A.
function reverseTT(tt) {
  if (tt.rev) return tt.rev;
  const { nStops, nPat, patStopPtr, patStops, patTripPtr, tripSt, arr, dep, flags } = tt;
  const rPatStops = new Uint32Array(patStops.length), rTripSt = new Uint32Array(tripSt.length);
  const rArr = new Int32Array(arr.length), rDep = new Int32Array(dep.length), rFlags = new Uint8Array(flags.length);
  for (let p = 0; p < nPat; p++) {
    const ps0 = patStopPtr[p], len = patStopPtr[p + 1] - ps0;
    for (let i = 0; i < len; i++) rPatStops[ps0 + i] = patStops[ps0 + len - 1 - i];
    const t0 = patTripPtr[p], t1 = patTripPtr[p + 1];
    for (let t = t0; t < t1; t++) {
      const src = t1 - 1 - (t - t0), so = tripSt[src], ro = tripSt[t0] + (t - t0) * len;
      rTripSt[t] = ro;
      for (let i = 0; i < len; i++) {
        const a = so + len - 1 - i;
        rArr[ro + i] = -dep[a]; rDep[ro + i] = -arr[a];
        const f = flags[a];
        rFlags[ro + i] = ((f & 1) << 1) | ((f >> 1) & 1);   // nástup <-> výstup
      }
    }
  }
  rTripSt[tripSt.length - 1] = tripSt[tripSt.length - 1];
  const spPtr = tt.spPtr, spPat = tt.spPat, spPos = new Uint16Array(tt.spPos.length);
  for (let j = 0; j < spPat.length; j++) {
    const p = spPat[j], len = patStopPtr[p + 1] - patStopPtr[p];
    spPos[j] = len - 1 - tt.spPos[j];
  }
  tt.rev = { nStops, nPat, patStopPtr, patStops: rPatStops, patTripPtr, tripSt: rTripSt, arr: rArr, dep: rDep,
             flags: rFlags, spPtr, spPat, spPos, patType: tt.patType, patRoute: tt.patRoute };
  return tt.rev;
}

// pěší přestupy obráceně (s2 -> s jako s -> s2), stejná rezerva na přestup
function reverseStops(S) {
  if (S.rev) return S.rev;
  const n = S.n, cnt = new Uint32Array(n + 1);
  for (let s = 0; s < n; s++) for (let j = S.fpPtr[s]; j < S.fpPtr[s + 1]; j++) cnt[S.fpTo[j] + 1]++;
  for (let s = 0; s < n; s++) cnt[s + 1] += cnt[s];
  const to = new Uint32Array(cnt[n]), tm = new Uint16Array(cnt[n]), fill = cnt.slice(0, n);
  for (let s = 0; s < n; s++) for (let j = S.fpPtr[s]; j < S.fpPtr[s + 1]; j++) {
    const k = fill[S.fpTo[j]]++; to[k] = s; tm[k] = S.fpTime[j];
  }
  S.rev = { ...S, fpPtr: cnt, fpTo: to, fpTime: tm };
  return S.rev;
}

// port izochrony/raptor.py: _earliest_trip - lim = hledat jen spoje před lim (dřívější než ten,
// kterým se už jede - pozdější by se stejně nevzal), -1 = žádný
function earliestTrip(tt, p, pos, ready, lim = -1) {
  const lo = tt.patTripPtr[p], hi = lim >= 0 ? lim : tt.patTripPtr[p + 1];
  let a = lo, b = hi;
  while (a < b) { const mid = (a + b) >> 1; if (tt.dep[tt.tripSt[mid] + pos] < ready) a = mid + 1; else b = mid; }
  for (let t = a; t < hi; t++) if (tt.flags[tt.tripSt[t] + pos] & 1) return t;
  return -1;
}

// Odjezdy v okně [depS, depS + windowS): každou minutu, u dlouhého okna řidčeji
// (port izochrony/transit.py: departure_times).
const MAX_DEPARTURES = 30;
function departureTimes(depS, windowS) {
  if (windowS < 60) return [depS];
  const step = 60 * Math.max(1, Math.ceil(windowS / (60 * MAX_DEPARTURES)));
  return Array.from({ length: Math.ceil(windowS / step) }, (_, i) => depS + i * step);
}

// Range RAPTOR - port izochrony/raptor.py: rraptor (popis tam). Odjezdy od posledního
// k prvnímu, štítky kol zůstávají. Vrací rel[i * n + s] = příjezd aspoň jednou jízdou - deps[i]
// (INF32 = nedosaženo, nebo pěšky dřív) a seznam zastávek, které někdy dostaly štítek.
function rraptor(tt, S, deps, budget, accStops, accTimes, R, allow = null) {   // allow[p]: vzor smí (kolo jen vlak)
  const n = tt.nStops, nPat = tt.nPat, K = deps.length;
  const tau = new Int32Array((R + 1) * n).fill(INF32), vtau = new Int32Array((R + 1) * n).fill(INF32);
  const acc = new Int32Array(n).fill(INF32);
  for (let i = 0; i < accStops.length; i++) { const t = Math.round(accTimes[i]); if (t < acc[accStops[i]]) acc[accStops[i]] = t; }
  const out = new Int32Array(K * n).fill(INF32);
  const marked = new Uint8Array(n), newMarked = new Uint8Array(n), fpMarked = new Uint8Array(n), veh = new Int32Array(n);
  // označené zastávky i v seznamech: kolo projde jen je, ne všechny zastávky (pořadí na výsledek nemá vliv)
  const mList = new Int32Array(n), nList = new Int32Array(n), fList = new Int32Array(n);
  let mN = 0;
  const seen = new Uint8Array(n), seenL = new IntList(1 << 12);
  const patFirst = new Int32Array(nPat).fill(INF32), queue = new Int32Array(nPat);
  const { patStopPtr, patStops, tripSt, arr, dep, flags, spPtr, spPat, spPos } = tt;
  const { slack, fpPtr, fpTo, fpTime } = S;
  for (let di = K - 1; di >= 0; di--) {
    const t0 = deps[di], maxTime = t0 + budget;
    for (let i = 0; i < accStops.length; i++) {
      const s = accStops[i];
      if (t0 + acc[s] <= maxTime && !marked[s]) { marked[s] = 1; mList[mN++] = s; }
    }
    for (let k = 1; k <= R; k++) {
      let nq = 0, fN = 0, nN = 0;
      for (let i = 0; i < mN; i++) {
        const s = mList[i];
        marked[s] = 0;
        for (let j = spPtr[s]; j < spPtr[s + 1]; j++) {
          const p = spPat[j], pos = spPos[j];
          if (allow && !allow[p]) continue;
          if (patFirst[p] === INF32) { queue[nq++] = p; patFirst[p] = pos; } else if (pos < patFirst[p]) patFirst[p] = pos;
        }
      }
      mN = 0;
      if (!nq) break;
      const rk = k * n, rp = (k - 1) * n;
      let anyNew = false;
      for (let q = 0; q < nq; q++) {
        const p = queue[q], start = patFirst[p];
        patFirst[p] = INF32;
        const ps0 = patStopPtr[p], len = patStopPtr[p + 1] - ps0;
        let trip = -1;
        for (let pos = start; pos < len; pos++) {
          const s = patStops[ps0 + pos];
          if (trip >= 0) {
            const idx = tripSt[trip] + pos, a = arr[idx];
            if ((flags[idx] & 2) && a < vtau[rk + s] && a <= maxTime && (acc[s] === INF32 || a < t0 + acc[s])) {
              for (let j = k; j <= R; j++) if (a < vtau[j * n + s]) vtau[j * n + s] = a;
              veh[s] = a; anyNew = true;
              if (!fpMarked[s]) { fpMarked[s] = 1; fList[fN++] = s; }
              if (a < tau[rk + s]) {
                for (let j = k; j <= R; j++) if (a < tau[j * n + s]) tau[j * n + s] = a;
                if (!newMarked[s]) { newMarked[s] = 1; nList[nN++] = s; }
                if (!seen[s]) { seen[s] = 1; seenL.push(s); }
              }
            }
          }
          const tp = k === 1 ? (acc[s] < INF32 ? t0 + acc[s] : INF32) : tau[rp + s];
          if (tp < INF32) {
            const ready = tp + (k > 1 ? slack[s] : 0);
            if (trip < 0 || ready <= dep[tripSt[trip] + pos]) {
              const nt = earliestTrip(tt, p, pos, ready, trip);
              if (nt >= 0 && (trip < 0 || nt < trip)) trip = nt;
            }
          }
        }
      }
      if (!anyNew) break;
      for (let i = 0; i < fN; i++) {   // pěší přestupy od příjezdů vozidlem v tomto kole
        const s = fList[i];
        fpMarked[s] = 0;
        const base = veh[s];
        for (let j = fpPtr[s]; j < fpPtr[s + 1]; j++) {
          const s2 = fpTo[j], t = base + fpTime[j];
          if (t < tau[rk + s2] && t <= maxTime && (acc[s2] === INF32 || t < t0 + acc[s2])) {
            for (let jj = k; jj <= R; jj++) if (t < tau[jj * n + s2]) tau[jj * n + s2] = t;
            if (!marked[s2]) { marked[s2] = 1; mList[mN++] = s2; }
            if (!seen[s2]) { seen[s2] = 1; seenL.push(s2); }
          }
        }
      }
      for (let i = 0; i < nN; i++) {
        const s = nList[i];
        newMarked[s] = 0;
        if (!marked[s]) { marked[s] = 1; mList[mN++] = s; }
      }
    }
    for (let i = 0; i < mN; i++) marked[mList[i]] = 0;
    mN = 0;
    const rR = R * n, o = di * n;
    for (let i = 0; i < seenL.n; i++) {
      const s = seenL.a[i], a = tau[rR + s];
      if (a <= maxTime && (acc[s] === INF32 || a < t0 + acc[s])) out[o + s] = a - t0;
    }
  }
  return { rel: out, seen: seenL.view().slice(), acc };
}

// k-tý nejmenší z a[o .. o+K) (quickselect na místě - pořadí se rozhází)
function kth(a, o, K, k) {
  let lo = o, hi = o + K - 1;
  const t = o + k;
  while (lo < hi) {
    const x = a[(lo + hi) >> 1];
    let i = lo, j = hi;
    while (i <= j) {
      while (a[i] < x) i++;
      while (a[j] > x) j--;
      if (i <= j) { const tmp = a[i]; a[i] = a[j]; a[j] = tmp; i++; j--; }
    }
    if (t <= j) hi = j; else if (t >= i) lo = i; else break;
  }
  return a[t];
}

// Odchod od zastávek pro všechny odjezdy jedním průchodem: štítek uzlu je vektor K časů
// (po odjezdech). Hrany chůze jsou na čase nezávislé, takže každá složka je obyčejná
// nejkratší cesta - uzel se rozvine podle nejmenší složky, která se od posledního
// rozvinutí zlepšila, a při každém zlepšení se zařadí znovu (label-correcting) -
// výsledek je přesně jako K samostatných Dijkstrů, ale halda se projde jen jednou.
// egressCore vrací navštívené uzly a jejich vektory časů - egressFinish z nich udělá percentil.
const NO_D = 0x3fffffff;   // nedosaženo (desetiny sekundy)
// WebAssembly SIMD (engine/egress.wat): relaxace vektoru po 4 složkách. Každé pole odchodu (graf) má
// vlastní instanci s vlastní pamětí - bez podpory SIMD (starší prohlížeč) počítá stejný kód v JS.
const EG_WASM = "AGFzbQEAAAABCgFgBX9/f39/AX8DAgEABQMBAAEHDwIDbWVtAgAFcmVsYXgAAArgAQHdAQIGewR/IAL9ESEFIAP9ESEGQf////8D/REhCgJAA0AgBEUNASAA/QAEACAF/a4BIQcgAf0ABAAhCCAHIAj9OSAHIAb9Pf1OIQkgASAHIAggCf1S/QsEACALIAn9pAEgDHRyIQsgCiAHIAogCf1S/bYBIQogAEEQaiEAIAFBEGohASAMQQRqIQwgBEEBayEEDAALCyAK/RsAIQ0gCv0bASEOIA4gDSAOIA1IGyENIAr9GwIhDiAOIA0gDiANSBshDSAK/RsDIQ4gDiANIA4gDUgbIQ1BACANNgIAIAsL";
let EG_MOD;   // undefined = nezkoušeno, null = nejde
function egWasmModule() {
  if (EG_MOD !== undefined) return EG_MOD;
  EG_MOD = null;
  try {
    if (typeof WebAssembly === "object" && !globalThis.IZOCHRONY_NO_WASM) {
      const bytes = Uint8Array.from(atob(EG_WASM), c => c.charCodeAt(0));
      if (WebAssembly.validate(bytes)) EG_MOD = new WebAssembly.Module(bytes);
    }
  } catch (e) { EG_MOD = null; }
  return EG_MOD;
}
// Pole odchodu se drží mezi výpočty (W.egBuf): až ~20 MB na výpočet by jinak zaměstnalo úklid paměti.
// Po výpočtu se vrátí do výchozího stavu jen použitá část (egressVector). Zvětšují se jen mimo vnitřní
// smyčku - pole v lokálních proměnných (ne v uzávěru) drží V8 v registrech. Vektor uzlu má KP složek
// (s WebAssembly K zaokrouhleno nahoru na násobek 4, výplň NO_D se nikdy nezlepší).
function egBuffers(W, K) {
  let buf = W.egBuf && W.egBuf.K === K ? W.egBuf : null;
  if (!buf) {
    const mod = egWasmModule();
    buf = W.egBuf = { K, KP: mod ? (K + 3) & ~3 : K, cap: 0, wasm: null };
    if (mod) { const ex = new WebAssembly.Instance(mod, {}).exports; buf.wasm = { relax: ex.relax, mem: ex.mem }; }
  }
  if (!buf.cap) egGrow(buf, 1 << 16);
  return buf;
}
const EG_OFF = 16;   // bajtů na začátku paměti WebAssembly (odkládací místo)
function egGrow(buf, need) {
  const old = buf.cap, KP = buf.KP;
  let cap = Math.max(old, 1 << 16);
  while (cap < need) cap *= 2;
  if (cap === old) return;
  let v;
  if (buf.wasm) {   // vektory v paměti WebAssembly: zvětšit paměť (obsah zůstane), nové pohledy
    const mem = buf.wasm.mem, bytes = EG_OFF + cap * KP * 4;
    if (bytes > mem.buffer.byteLength) mem.grow(Math.ceil((bytes - mem.buffer.byteLength) / 65536));
    v = new Int32Array(mem.buffer, EG_OFF, cap * KP);
    v.fill(NO_D, old * KP);
    buf.m32 = new Int32Array(mem.buffer, 0, 4);
  } else {
    v = new Int32Array(cap * KP).fill(NO_D, old * KP);
    if (old) v.set(buf.vals);
  }
  const p = new Int32Array(cap).fill(NO_D, old), d = new Int32Array(cap), n = new Int32Array(cap);
  if (old) { p.set(buf.pend); d.set(buf.dirty); n.set(buf.nodes); }
  Object.assign(buf, { cap, vals: v, pend: p, dirty: d, nodes: n });
}
function egressCore(W, sources, K, budget, rev = false) {
  // časy v celých desetinách sekundy: hrany je v datech mají přesně, celočíselná aritmetika je
  // rychlejší než float32 a fronta po kbelících 0,1 s (Dial) levnější než binární halda.
  // dirty[s] = složky (bity po odjezdech) zlepšené od posledního rozvinutí uzlu: rozvíjí se jen ty
  // (ostatní už sousedům předané jsou), klíč fronty = nejmenší z nich (pend). WebAssembly rozvíjí
  // všechny složky naráz (nezlepšené se samy nepropíšou).
  const B = Math.round(budget * 10), FULL = K >= 31 ? -1 : (1 << K) - 1;
  const slotOf = W.slotOf || (W.slotOf = new Int32Array(W.n).fill(-1));
  const buf = egBuffers(W, K), KP = buf.KP, NC = KP >> 2, relax = buf.wasm ? buf.wasm.relax : null;
  if (sources.length > buf.cap) egGrow(buf, sources.length);
  let { vals, pend, dirty, nodes, cap, m32 } = buf, nn = 0;
  const Q = W.buckets || (W.buckets = new Buckets());
  Q.clear();
  for (const [u, vec] of sources) {
    let s = slotOf[u];
    if (s < 0) { s = nn++; slotOf[u] = s; nodes[s] = u; }
    const b = s * KP;
    let mn = NO_D, im = 0;
    for (let k = 0; k < K; k++) {
      const x = Math.round(vec[k] * 10);
      if (x <= B && x < vals[b + k]) { vals[b + k] = x; im |= 1 << k; if (x < mn) mn = x; }
    }
    dirty[s] |= im;
    if (mn < pend[s]) { pend[s] = mn; Q.push(mn, s); }
  }
  let T = null, wd = null, tgt = null, eptr = null;
  while (Q.n) {
    const s = Q.pop(), lo = Q.top;
    if (lo !== pend[s]) continue;   // zastaralý záznam: uzel se mezitím rozvinul s menším klíčem
    pend[s] = NO_D;
    const dm = dirty[s], u = nodes[s];
    dirty[s] = 0;
    if (!T || u < T.start || u >= T.start + T.n) {
      T = W.tiles[tileOf(W, u)];
      if (!T) continue;
      if (rev) T = revOf(W, T);
      wd = T.wd; tgt = T.tgt; eptr = T.eptr;
    }
    const li = u - T.start, e0 = eptr[li], e1 = eptr[li + 1], b = s * KP;
    if (nn + (e1 - e0) > cap) { egGrow(buf, nn + (e1 - e0)); ({ vals, pend, dirty, nodes, cap, m32 } = buf); }
    if (relax) {
      const bb = EG_OFF + b * 4;
      for (let e = e0; e < e1; e++) {
        const w = wd[e];
        if (lo + w > B) continue;   // lo = nejmenší zlepšená složka
        const v = tgt[e];
        let vs = slotOf[v];
        if (vs < 0) { vs = nn++; slotOf[v] = vs; nodes[vs] = v; }
        const im = relax(bb, EG_OFF + vs * KP * 4, w, B, NC);
        if (im) {
          const mn = m32[0];
          dirty[vs] |= im;
          if (mn < pend[vs]) { pend[vs] = mn; Q.push(mn, vs); }
        }
      }
      continue;
    }
    for (let e = e0; e < e1; e++) {
      const w = wd[e];
      if (lo + w > B) continue;   // lo = nejmenší zlepšená složka
      const v = tgt[e];
      let vs = slotOf[v];
      if (vs < 0) { vs = nn++; slotOf[v] = vs; nodes[vs] = v; }
      const vb = vs * KP;
      let mn = NO_D, im = 0;
      if (dm === FULL) {
        for (let k = 0; k < K; k++) {
          const nd = vals[b + k] + w;
          if (nd < vals[vb + k] && nd <= B) { vals[vb + k] = nd; im |= 1 << k; if (nd < mn) mn = nd; }
        }
      } else {
        for (let m = dm; m; m &= m - 1) {
          const k = 31 - Math.clz32(m & -m), nd = vals[b + k] + w;
          if (nd < vals[vb + k] && nd <= B) { vals[vb + k] = nd; im |= 1 << k; if (nd < mn) mn = nd; }
        }
      }
      if (im) {
        dirty[vs] |= im;
        if (mn < pend[vs]) { pend[vs] = mn; Q.push(mn, vs); }
      }
    }
  }
  const vis = nodes.slice(0, nn);
  for (let i = 0; i < nn; i++) slotOf[vis[i]] = -1;
  return { vis, vals: vals.subarray(0, nn * KP), KP };
}

// v W.dist nechá zvolený percentil přes odjezdy, ve W.egressMin nejlepší odjezd (pro hranici
// načtené oblasti - kterýkoli odjezd může dojít nejdál) - vrací navštívené uzly
function egressFinish(W, vis, vals, K, KP, budget, kk) {   // vals v desetinách sekundy, vektor po KP
  const dist = W.dist, mins = new Float32Array(vis.length), L = kk + 1, tmp = new Int32Array(L);
  for (let i = 0; i < vis.length; i++) {
    // vektor je krátký (K <= 30, obvykle 10): řazení vkládáním jen kk + 1 nejmenších dá nejmenší i k-tý
    for (let k = 0, o = i * KP, c = 0; k < K; k++) {
      const x = vals[o + k];
      if (c === L && x >= tmp[L - 1]) continue;
      let j = c < L ? c++ : L - 1;
      while (j > 0 && tmp[j - 1] > x) { tmp[j] = tmp[j - 1]; j--; }
      tmp[j] = x;
    }
    const m = tmp[0], t = tmp[kk];
    mins[i] = m < NO_D ? m * 0.1 : INF;
    dist[vis[i]] = t < NO_D && t * 0.1 <= budget ? t * 0.1 : INF;
  }
  W.egressMin = mins;
  return vis;
}

// Odchod pro všechny odjezdy jedním průchodem. (Rozdělení odjezdů mezi pomocné workery bylo změřeno:
// bez zrychlení - každý musí projít celé dosažené okolí a přesun vektorů a spojení sní zbytek.)
async function egressVector(W, sources, K, budget, kk, rev) {
  const r = egressCore(W, sources, K, budget, rev);
  const out = egressFinish(W, r.vis, r.vals, K, r.KP, budget, kk);
  const buf = W.egBuf, n = r.vis.length;   // pole pro příští výpočet
  buf.vals.fill(NO_D, 0, n * r.KP); buf.pend.fill(NO_D, 0, n); buf.dirty.fill(0, 0, n);
  return out;
}

// port izochrony/transit.py: transit_times (percentil přes odjezdy v okně, po minutě)
// extra[s] = čas na nástupišti zastávky s kolem/autem (kombinovaná docházka), jinak null.
// opt.egresses = [{M, node, off, origin: [uzly, časy]}]: sítě odchodu od zastávek (výchozí: pěšky po W
// z výchozího bodu) - u "do bodu" s autem/kolem jsou dvě (pěšky k zastávce, autem/kolem k zastávce i
// rovnou). opt.noWalkAccess: docházka jen z extra, opt.allow: povolené vzory (kolo jen do vlaku),
// opt.rev: "do bodu". Vrací navštívené uzly každé sítě (časy zůstanou v jejím dist).
async function transitTimes(W, srcN, srcT, mx, my, lat, depS, budget, windowS, pct, maxRounds, date, say, extra, opt = {}) {
  const S = await getStops(), tt = await getTT(date), sc = scaleAt(lat);
  const egresses = opt.egresses || [{ M: W, node: S.node, off: S.off, origin: [srcN, srcT] }];
  // docházka pěšky (dlaždice v dosahu chůze už jsou načtené)
  const rev = !!opt.rev;   // "do bodu": docházka = chůze od zastávek do cíle, odchod = cesta k zastávkám
  const walkVis = opt.noWalkAccess ? [] : dijkstra(W, srcN, srcT, budget, false, rev);
  const acc = [], accT = [];
  for (let s = 0; s < S.n; s++) {
    const u = S.node[s];
    let t = u >= 0 && !opt.noWalkAccess ? W.dist[u] + S.off[s] : INF;
    if (extra && extra[s] < t) t = extra[s];
    if (t <= budget) { acc.push(s); accT.push(t); }
  }
  resetDist(W, walkVis);
  // "do bodu": příjezdy A, A-1 min, ... -> v obráceném čase odjezdy -A, -A+1 min, ...
  const deps = departureTimes(rev ? -depS : depS, windowS), K = deps.length;
  const tA = performance.now();
  const { rel, seen } = rev ? rraptor(reverseTT(tt), reverseStops(S), deps, budget, acc, accT, maxRounds, opt.allow || null)
                            : rraptor(tt, S, deps, budget, acc, accT, maxRounds, opt.allow || null);
  const tB = performance.now(), n = tt.nStops, kk = Math.max(Math.ceil(pct / 100 * K) - 1, 0);
  const visitedList = [];
  let waves = 0, nSources = 0;
  for (const E of egresses) {
    // nejdřív dlaždice v dosahu při rovinné rychlosti od dosažených zastávek, pak ve vlnách jen to,
    // kam se z hranice načtené oblasti ještě dá dostat (frontierTiles - přesné jako u auta)
    const need = new Set(), v = Math.min(E.M.vmax, FIRST_WAVE_V[E.M.mode] || E.M.vmax), pad = 200;
    for (const s of seen) {
      let best = INF;
      for (let k = 0; k < K; k++) if (rel[k * n + s] < best) best = rel[k * n + s];
      if (best <= budget && E.node[s] >= 0) for (const ti of tilesNear(E.M, S.sx[s], S.sy[s], ((budget - best) * v + pad) * sc)) need.add(ti);
    }
    say(`Načítám ${{ walk: "pěší síť", bike: "síť pro kolo", car: "silnice" }[E.M.mode]} v okolí ${need.size} dlaždic…`);
    const needL = [...need], loading = ensureTiles(E.M, needL);
    // zdroje odchodu: výchozí bod (stejně pro všechny odjezdy) a zastávky (čas po odjezdech)
    const sources = [];
    for (let i = 0; i < E.origin[0].length; i++) sources.push([E.origin[0][i], new Float32Array(K).fill(E.origin[1][i])]);
    for (const s of seen) {
      if (E.node[s] < 0) continue;
      const vec = new Float32Array(K);
      let any = false;
      for (let k = 0; k < K; k++) {
        const r = rel[k * n + s];
        vec[k] = r < INF32 ? r + E.off[s] : INF;
        if (vec[k] <= budget) any = true;
      }
      if (any) sources.push([E.node[s], vec]);
    }
    if (opt.onPartial && E === egresses[0] && needL.filter(i => !E.M.tiles[i]).length >= STREAM_MIN_TILES &&
        !(await settled(loading, 30))) {
      // stahuje se: odchod nad dlaždicemi, které už jsou (okolí bodu), ukázat hned - pak celý dosah
      const vis = await egressVector(E.M, sources, K, budget, kk, rev);
      opt.onPartial(E.M, vis);
      resetDist(E.M, vis);
    }
    await loading;
    nSources += sources.length;
    let visited;
    for (;;) {
      visited = await egressVector(E.M, sources, K, budget, kk, rev);
      const G = E.M, mins = G.egressMin, keep = new Float32Array(visited.length);   // (from s funkcí je pomalé)
      for (let i = 0; i < visited.length; i++) keep[i] = G.dist[visited[i]];
      for (let i = 0; i < visited.length; i++) G.dist[visited[i]] = mins[i] <= budget ? mins[i] : INF;
      const more = frontierTiles(G, visited, budget, sc, false, rev);
      for (let i = 0; i < visited.length; i++) G.dist[visited[i]] = keep[i];
      waves++;
      if (!more.length) break;
      if (opt.onPartial && E === egresses[0]) opt.onPartial(G, visited);   // hotové ukázat, zbytek dotáhnout
      resetDist(G, visited);
      say("Načítám další dosažitelné okolí…");
      await ensureTiles(G, more);
    }
    visitedList.push(visited);
  }
  const tD = performance.now();
  // zastávky v dosahu (týž percentil, vozidlem nebo pěšky)
  let reachedStops = acc.length;
  const accSet = new Uint8Array(n);
  for (const s of acc) accSet[s] = 1;
  const tmp = new Int32Array(K);
  for (const s of seen) {
    if (accSet[s]) continue;
    for (let k = 0; k < K; k++) tmp[k] = rel[k * n + s];
    if (kth(tmp, 0, K, kk) <= budget) reachedStops++;
  }
  const fmt = (d) => `${String(Math.floor(d / 3600) % 24).padStart(2, "0")}:${String(Math.floor(d % 3600 / 60)).padStart(2, "0")}`;
  if (rev) deps.forEach((d, i) => { deps[i] = -d; });   // zpět na časy příjezdu
  if (rev) deps.reverse();
  return { visited: visitedList[0], visitedList, meta: { departures: deps.map(fmt), arrive: rev, n_departures: K,
           step_min: K > 1 ? (deps[1] - deps[0]) / 60 : 0, access_stops: acc.length, stops_reached: reachedStops,
           egress_sources: nSources, egress_waves: waves, egress_simd: !!(egresses[0].M.egBuf && egresses[0].M.egBuf.wasm),
           ms_raptor: Math.round(tB - tA), ms_egress: Math.round(tD - tB) } };
}

// ---------------------------------------------------------------- trasy
// Nejkratší cesta z výchozího bodu do bodu (tx, ty) po síti M (rev: z bodu do výchozího - směr
// "do bodu"). Používá dlaždice načtené výpočtem izochrony - zkratky jádra na cestě se rozbalí
// dotažením detailu jejich dlaždic a novým výpočtem (cesta pak vede po skutečných ulicích).
// Dlaždice, přes které může vést cesta do cíle kratší než ub: dolní mez = čas na hranici načtené
// oblasti + vzdálenost k dlaždici / vmax + vzdálenost z dlaždice do cíle / vmax (přípustné jako A*).
function goalTiles(M, visited, ub, sc, core, rev, tx, ty) {
  const dist = M.dist, fx = [], fy = [], ft = [], adj = [null, 0, 0];
  const loaded = (i) => !!M.tiles[i] || (core && !!M.core[i]);
  for (let i = 0; i < visited.length; i++) {
    const u = visited[i], du = dist[u];
    if (!(du <= ub) || !adjOf(M, u, core, adj, rev)) continue;
    const O = adj[0], li = adj[1];
    for (let e = O.eptr[li]; e < O.eptr[li + 1]; e++) {
      const k = O.extSlot[e];
      if (k < 0) continue;
      const tv = du + O.ws[e];
      if (tv > ub || loaded(tileOf(M, O.tgt[e]))) continue;
      fx.push(O.ex[k]); fy.push(O.ey[k]); ft.push(tv);
    }
  }
  const out = [], inv = 1 / (sc * M.vmax);
  if (!fx.length) return out;
  for (let i = 0; i < M.index.length; i++) {
    if (loaded(i)) continue;
    const t = M.index[i];
    const gx = Math.max(t[2] - tx, 0, tx - t[4]), gy = Math.max(t[3] - ty, 0, ty - t[5]), toGoal = Math.hypot(gx, gy) * inv;
    for (let k = 0; k < fx.length; k++) {
      const dx = Math.max(t[2] - fx[k], 0, fx[k] - t[4]), dy = Math.max(t[3] - fy[k], 0, fy[k] - t[5]);
      if (ft[k] + Math.hypot(dx, dy) * inv + toGoal <= ub) { out.push(i); break; }
    }
  }
  return out;
}

const NAV_LIMIT = { walk: 4 * 3600, bike: 6 * 3600, car: 8 * 3600, transit: 4 * 3600 };

// standalone: hledání nezávislé na izochroně (navigace) - dlaždice se dotahují směrem k cíli
async function routeRoad(M, mx, my, lat, tx, ty, limit, rev, standalone = false) {
  const sc = scaleAt(lat), pad = (META.params.snap_max_m + 200) * sc, useCore = !!M.core;
  await ensureTiles(M, [...tilesNear(M, mx, my, pad), ...tilesNear(M, tx, ty, pad)]);
  await nearReady(M, mx, my, lat); await nearReady(M, tx, ty, lat);
  const [sn, st] = originSources(M, mx, my, lat), [tn, tt] = originSources(M, tx, ty, lat);
  const pred = M.pred || (M.pred = new Int32Array(M.n).fill(-1));
  for (let round = 0; round < 60; round++) {
    const vis = dijkstra(M, sn, st, limit, useCore, rev, pred, new Set(tn));
    let best = INF, end = -1, endOff = 0;
    for (let j = 0; j < tn.length; j++) if (M.dist[tn[j]] + tt[j] < best) { best = M.dist[tn[j]] + tt[j]; end = tn[j]; endOff = tt[j]; }
    if (standalone) {   // dokud se dá cíle dosáhnout rychleji přes nenačtené dlaždice, dotahovat
      const more = goalTiles(M, vis, Math.min(best, limit), sc, useCore, rev, tx, ty);
      if (more.length) {
        resetDist(M, vis);
        for (const u of vis) pred[u] = -1;
        if (useCore) await ensureCore(M, more); else await ensureTiles(M, more);
        continue;
      }
    }
    if (end < 0) { resetDist(M, vis); for (const u of vis) pred[u] = -1; return null; }
    const path = [];
    for (let u = end, g = 0; u >= 0 && g < 1e6; u = pred[u], g++) path.push(u);
    const times = path.map(u => M.dist[u]);
    // zkratky jádra na cestě -> detail dlaždic a znovu
    const more = new Set();
    for (let i = path.length - 1; i > 0; i--) { const ti = isShortcut(M, path[i], path[i - 1], rev); if (ti >= 0) more.add(ti); }
    resetDist(M, vis);
    for (const u of vis) pred[u] = -1;
    if (more.size) { await ensureTiles(M, [...more]); continue; }
    // cesta od výchozího bodu (rev: od kliknutého bodu k výchozímu)
    path.reverse(); times.reverse();
    const xy = path.map(u => xyOf(M, u));
    let dist = 0;
    for (let i = 1; i < xy.length; i++) dist += Math.hypot(xy[i][0] - xy[i - 1][0], xy[i][1] - xy[i - 1][1]) / sc;
    const startOff = times[0], line = [[mx, my], ...xy, [tx, ty]];
    if (rev) { line.reverse(); }
    return { mode: M.mode, total: best, dist, line, startOff, endOff };
  }
  return null;
}

// Trasa do kliknutého bodu pro výpočet q (stejné parametry jako izochrona). Vrací čáru po úsecích
// (EPSG:3857) a popis úseků pro panel.
async function routeImpl(q, target, say) {
  ACC = { ms: 0, bytes: 0 };
  await loadMeta();
  // navigace: úsek z q.from (jinak z výchozího bodu výpočtu), bez vazby na izochronu. Do bodu (arrive):
  // trasa z cíle (target) do q.from s příjezdem v q.depS. Cíl mimo izochronu -> hledá se samostatně.
  const nav = !!q.nav, from = q.from || [q.lat, q.lon], rev = !!q.arrive;
  const [mx, my] = toMerc(from[1], from[0]), [tx, ty] = toMerc(target[1], target[0]);
  const budget = nav ? NAV_LIMIT[q.mode] : Math.round(q.minutes * 60);
  say("Hledám trasu…");
  if (q.mode !== "transit") {
    const M = await getMode(q.mode);
    let r = await routeRoad(M, mx, my, from[0], tx, ty, budget, rev, nav);
    if (!r && !nav) r = await routeRoad(M, mx, my, from[0], tx, ty, NAV_LIMIT[q.mode], rev, true);
    if (!r) throw new Error("Trasu se nepodařilo najít.");
    return { kind: "road", total: r.total, legs: [{ mode: q.mode, dur: r.total, dist: r.dist, line: r.line }] };
  }
  const qq = { ...q, lat: from[0], lon: from[1], single: nav };   // navigace: jeden odjezd, jinak varianty spojů
  try {
    return await routeTransit(qq, mx, my, tx, ty, budget, rev, say, nav);
  } catch (e) {
    if (nav || !UNREACHED.test(e.message)) throw e;
    resetAll();
    return routeTransit(qq, mx, my, tx, ty, NAV_LIMIT.transit, rev, say, true);
  }
}
const UNREACHED = /nedostanete/;

// RAPTOR pro jeden odjezd s předchůdci - stejná pravidla jako rraptor (štítek "vůbec" a "vozidlem",
// pěší přestup od příjezdu vozidlem, příjezd horší než docházka se zahodí). Štítky jsou po kolech:
// jízda v kole r nastoupila ze štítku nástupní zastávky v kole r-1, takže cesta jde složit zpětně.
// how: 1 docházka, 2 jízda, 3 pěší přestup, 4 beze změny od minulého kola.
function raptorTrace(tt, S, t0, budget, acc, R, allow) {
  const n = tt.nStops, nPat = tt.nPat, maxTime = t0 + budget, N = (R + 1) * n;
  const best = new Int32Array(N).fill(INF32), how = new Int8Array(N);
  const lt = new Int32Array(N), lp = new Int32Array(N), lpos = new Int32Array(N);   // jízda / zastávka přestupu
  const vt = new Int32Array(N), vp = new Int32Array(N), vpos = new Int32Array(N);   // poslední příjezd vozidlem
  const vehStar = new Int32Array(n).fill(INF32), vehNow = new Int32Array(n);
  const marked = new Uint8Array(n), fpMarked = new Uint8Array(n);
  for (let s = 0; s < n; s++) if (acc[s] <= budget) { best[s] = t0 + Math.round(acc[s]); how[s] = 1; marked[s] = 1; }
  const patFirst = new Int32Array(nPat).fill(INF32), queue = new Int32Array(nPat);
  const { patStopPtr, patStops, tripSt, arr, dep, flags, spPtr, spPat, spPos } = tt;
  let last = 0;
  for (let k = 1; k <= R; k++) {
    const rk = k * n, rp = (k - 1) * n;
    best.copyWithin(rk, rp, rp + n);
    for (let s = 0; s < n; s++) how[rk + s] = best[rk + s] < INF32 ? 4 : 0;
    last = k;
    let nq = 0;
    for (let s = 0; s < n; s++) {
      if (!marked[s]) continue;
      marked[s] = 0;
      for (let j = spPtr[s]; j < spPtr[s + 1]; j++) {
        const p = spPat[j], pos = spPos[j];
        if (allow && !allow[p]) continue;
        if (patFirst[p] === INF32) { queue[nq++] = p; patFirst[p] = pos; } else if (pos < patFirst[p]) patFirst[p] = pos;
      }
    }
    if (!nq) break;
    let any = false;
    for (let q = 0; q < nq; q++) {
      const p = queue[q], start = patFirst[p];
      patFirst[p] = INF32;
      const ps0 = patStopPtr[p], len = patStopPtr[p + 1] - ps0;
      let trip = -1, bpos = -1;
      for (let pos = start; pos < len; pos++) {
        const s = patStops[ps0 + pos];
        if (trip >= 0) {
          const idx = tripSt[trip] + pos, a = arr[idx];
          if ((flags[idx] & 2) && a < vehStar[s] && a <= maxTime && a < t0 + acc[s]) {
            vehStar[s] = a; vehNow[s] = a; fpMarked[s] = 1; any = true;
            vt[rk + s] = trip; vp[rk + s] = p; vpos[rk + s] = bpos * 65536 + pos;
            if (a < best[rk + s]) { best[rk + s] = a; how[rk + s] = 2; lt[rk + s] = trip; lp[rk + s] = p; lpos[rk + s] = bpos * 65536 + pos; marked[s] = 1; }
          }
        }
        const tp = best[rp + s];
        if (tp < INF32) {
          const ready = tp + (k > 1 ? S.slack[s] : 0);
          if (trip < 0 || ready <= dep[tripSt[trip] + pos]) {
            const nt = earliestTrip(tt, p, pos, ready);
            if (nt >= 0 && (trip < 0 || nt < trip)) { trip = nt; bpos = pos; }
          }
        }
      }
    }
    if (!any) break;
    for (let s = 0; s < n; s++) {
      if (!fpMarked[s]) continue;
      fpMarked[s] = 0;
      for (let j = S.fpPtr[s]; j < S.fpPtr[s + 1]; j++) {
        const s2 = S.fpTo[j], t = vehNow[s] + S.fpTime[j];
        if (t < best[rk + s2] && t <= maxTime && t < t0 + acc[s2]) {
          best[rk + s2] = t; how[rk + s2] = 3; lt[rk + s2] = s; lpos[rk + s2] = S.fpTime[j]; marked[s2] = 1;
        }
      }
    }
  }
  return { best, how, lt, lp, lpos, vt, vp, vpos, n, last };
}

function rideLeg(tt, trip, p, packed) {
  const b = packed >>> 16, a = packed & 65535, ps0 = tt.patStopPtr[p], so = tt.tripSt[trip];
  return { type: "ride", trip, pat: p, bpos: b, apos: a, board: tt.patStops[ps0 + b], alight: tt.patStops[ps0 + a],
           t0: tt.dep[so + b], t1: tt.arr[so + a] };
}

// úseky cesty do zastávky s (štítek v kole r) od docházky
function traceLegs(tr, tt, s, r) {
  const legs = [], n = tr.n;
  for (let g = 0; g < 40; g++) {
    while (r > 0 && tr.how[r * n + s] === 4) r--;
    const i = r * n + s, h = tr.how[i];
    if (h === 1) { legs.unshift({ type: "access", stop: s }); return legs; }
    if (h === 2) { const L = rideLeg(tt, tr.lt[i], tr.lp[i], tr.lpos[i]); legs.unshift(L); s = L.board; r--; continue; }
    if (h === 3) {
      const f = tr.lt[i], vi = r * n + f;
      legs.unshift({ type: "transfer", from: f, to: s, dur: tr.lpos[i] });
      const L = rideLeg(tt, tr.vt[vi], tr.vp[vi], tr.vpos[vi]);
      legs.unshift(L); s = L.board; r--; continue;
    }
    return null;
  }
  return null;
}

// cesta po síti M z uzlu u po předchůdcích (pred) - souřadnice uzlů
function predLine(M, pred, u) {
  const out = [];
  for (let g = 0; u >= 0 && g < 200000; u = pred[u], g++) { const xy = xyOf(M, u); if (xy) out.push(xy); }
  return out;
}

const RIDE_LABEL = { 0: "tram", 1: "metro", 2: "vlak", 3: "bus", 4: "loď", 6: "lanovka", 7: "lanovka", 11: "trolejbus" };

// Trasy MHD (i s kolem/autem k zastávce, kolem ve vlaku), oběma směry. Cesta jde ze startu do konce:
// z bodu = z výchozího bodu do kliknutého, do bodu = z kliknutého do výchozího (příjezd do q.depS).
// U startu: dopředný Dijkstra (pěšky - s autem/kolem i jím, kolo ve vlaku jen kolem), u konce: obrácený
// Dijkstra z konce (pěšky, kolo ve vlaku kolem) - časy start -> zastávka a zastávka -> konec i s cestami.
// RAPTOR jede dopředu (odjezdy od q.depS), nebo nad obráceným jízdním řádem (příjezdy do q.depS).
// Nabídne se až 5 různých spojení v hodině (jako výpis spojů), u každého úseky s linkami a časy.
const OPTION_WINDOW = 3600, OPTION_MAX = 5;
async function routeTransit(q, mx, my, tx, ty, budget, rev, say, standalone = false) {
  const W = await getMode("walk"), S = await getStops(), tt0 = await getTT(q.date), names = await getNames();
  const sc = scaleAt(q.lat), n = tt0.nStops;
  const bt = q.access === "bike_train", vm = q.access === "car" ? "car" : (q.access === "bike" || bt) ? "bike" : null;
  const A = vm ? await getMode(vm) : null;
  // start a konec cesty (souřadnice 3857)
  const [sx, sy, ex, ey] = rev ? [tx, ty, mx, my] : [mx, my, tx, ty];
  const pad = ((standalone ? 1800 * W.vmax : 0) + META.params.snap_max_m + 200) * sc;
  await ensureTiles(W, [...tilesNear(W, sx, sy, pad), ...tilesNear(W, ex, ey, pad)]);
  if (A) await ensureTiles(A, [...tilesNear(A, sx, sy, pad), ...tilesNear(A, ex, ey, pad)]);
  for (const G of A ? [W, A] : [W]) { await nearReady(G, sx, sy, q.lat); await nearReady(G, ex, ey, q.lat); }
  // u startu: čas start -> zastávka (pěšky / vozidlem) a předchůdci pro kreslení
  const toStop = new Float64Array(n).fill(INF), toHow = new Int8Array(n);   // 1 pěšky, 2 vozidlem
  const predW = W.pred || (W.pred = new Int32Array(W.n).fill(-1));
  const predA = A ? (A.pred || (A.pred = new Int32Array(A.n).fill(-1))) : null;
  const latS = q.lat;
  let direct = INF, directHow = 0, directEnd = -1, walkVis = [], aVis = [];
  const eW = originSources(W, ex, ey, latS), eA = A ? originSources(A, ex, ey, latS) : null;
  if (!bt) {
    const [sn, st] = originSources(W, sx, sy, latS);
    walkVis = dijkstra(W, sn, st, budget, false, false, predW);
    for (let s = 0; s < n; s++) { const u = S.node[s]; if (u >= 0 && W.dist[u] + S.off[s] <= budget) { toStop[s] = W.dist[u] + S.off[s]; toHow[s] = 1; } }
    for (let j = 0; j < eW[0].length; j++) { const t = W.dist[eW[0][j]] + eW[1][j]; if (t < direct) { direct = t; directHow = 1; directEnd = eW[0][j]; } }
  }
  if (A) {
    const [an0, at0] = originSources(A, sx, sy, latS);
    aVis = dijkstra(A, an0, at0, budget, false, false, predA);
    const an = S.acc[vm];
    for (let s = 0; s < n; s++) { const u = an.node[s]; if (u >= 0) { const t = A.dist[u] + an.off[s]; if (t < toStop[s] && t <= budget) { toStop[s] = t; toHow[s] = 2; } } }
    for (let j = 0; j < eA[0].length; j++) { const t = A.dist[eA[0][j]] + eA[1][j]; if (t < direct) { direct = t; directHow = 2; directEnd = eA[0][j]; } }
  }
  resetDist(W, walkVis);
  if (A) resetDist(A, aVis);
  // u konce: čas zastávka -> konec (pěšky, kolo ve vlaku kolem) = obrácený Dijkstra z konce
  const G = bt ? A : W, Gnode = bt ? S.acc.bike.node : S.node, Goff = bt ? S.acc.bike.off : S.off;
  const predR = G.predRev || (G.predRev = new Int32Array(G.n).fill(-1));
  const eG = bt ? eA : eW;
  const revVis = dijkstra(G, eG[0], eG[1], budget, false, true, predR);
  const fromStop = new Float64Array(n).fill(INF);
  for (let s = 0; s < n; s++) { const u = Gnode[s]; if (u >= 0 && G.dist[u] < INF) fromStop[s] = G.dist[u] + Goff[s]; }
  resetDist(G, revVis);
  const cleanup = () => { for (const u of walkVis) predW[u] = -1; for (const u of aVis) predA[u] = -1; for (const u of revVis) predR[u] = -1; };
  // RAPTOR: dopředu acc = start -> zastávka, egr = zastávka -> konec - do bodu naopak nad obráceným řádem
  const tt = rev ? reverseTT(tt0) : tt0, SS = rev ? reverseStops(S) : S;
  const acc = rev ? fromStop : toStop, egr = rev ? toStop : fromStop;
  const deps = departureTimes(rev ? -q.depS : q.depS, q.single ? 0 : OPTION_WINDOW), K = deps.length, R = q.rounds || 5;
  const allow = bt && tt0.patType ? Uint8Array.from(tt0.patType, t => (t === RAIL ? 1 : 0)) : null;
  const accStops = [], accT = [];
  for (let s = 0; s < n; s++) if (acc[s] <= budget) { accStops.push(s); accT.push(acc[s]); }
  const { rel, seen } = rraptor(tt, SS, deps, budget, accStops, accT, R, allow);
  const Tk = deps.map((d, k) => {
    let b = direct;
    for (const s of seen) { const r = rel[k * n + s]; if (r < INF32 && egr[s] < INF && r + egr[s] < b) b = r + egr[s]; }
    return b;
  });
  // různá spojení: z bodu se liší příjezdem (pozdější odjezd se stejným příjezdem = totéž spojení,
  // bere se nejpozdější odjezd), do bodu se liší odjezdem (bere se nejdřívější příjezd)
  const opts = [];
  for (let k = 0; k < K; k++) {
    if (Tk[k] > budget) continue;
    const key = deps[k] + Tk[k];   // dopředu příjezd, do bodu (obrácený čas) -odjezd
    const last = opts[opts.length - 1];
    if (last && last.key === key) last.k = k; else opts.push({ k, key });
  }
  if (!opts.length) { cleanup(); throw new Error("Sem se v zadaném čase nedostanete."); }
  const chosen = rev ? opts.slice(0, OPTION_MAX) : opts.slice(0, OPTION_MAX);
  const stopXY = (s) => [S.sx[s], S.sy[s]];
  const startLine = (s) => {   // ze startu k zastávce (pěšky, nebo autem/kolem)
    const veh = toHow[s] === 2, M = veh ? A : W, pred = veh ? predA : predW, u = veh ? S.acc[vm].node[s] : S.node[s];
    return { mode: veh ? vm : "walk", line: [[sx, sy], ...predLine(M, pred, u).reverse(), stopXY(s)] };
  };
  const options = [];
  for (const o of chosen) {
    const t0 = deps[o.k], T = Tk[o.k];
    if (direct <= T + 0.5) {   // rovnou pěšky / kolem / autem je stejně rychle
      const M = directHow === 2 ? A : W, pred = directHow === 2 ? predA : predW;
      const leave = rev ? -t0 - direct : t0;
      options.push({ depart: leave, arrive: leave + direct, total: T, legs: [{ mode: directHow === 2 ? vm : "walk", dur: direct, t0: leave,
                     line: [[sx, sy], ...predLine(M, pred, directEnd).reverse(), [ex, ey]] }] });
      break;   // rovnou je to vždycky stejně - další spojení by byla horší
    }
    const tr = raptorTrace(tt, SS, t0, budget, acc, R, allow);
    let sEnd = -1, bestT = INF;
    for (let s = 0; s < n; s++) {
      const b = tr.best[tr.last * n + s];
      if (b >= INF32 || egr[s] >= INF) continue;
      let r = tr.last;
      while (r > 0 && tr.how[r * n + s] === 4) r--;
      if (tr.how[r * n + s] === 1) continue;
      const t = b - t0 + egr[s];
      if (t < bestT) { bestT = t; sEnd = s; }
    }
    let legs = sEnd >= 0 ? traceLegs(tr, tt, sEnd, tr.last) : null;
    if (!legs) continue;
    // do bodu: úseky jsou v obráceném čase od konce k začátku -> otočit na skutečný směr cesty
    let firstStop, lastStop;
    if (rev) {
      legs = legs.reverse().map(L => L.type === "ride"
        ? { ...L, board: L.alight, alight: L.board, t0: -L.t1, t1: -L.t0, reversed: true }
        : L.type === "transfer" ? { ...L, from: L.to, to: L.from } : L);
      firstStop = sEnd; lastStop = legs[legs.length - 1].stop;
      legs.pop();   // obrácená "docházka" je u konce
    } else {
      firstStop = legs[0].stop; lastStop = sEnd;
      legs.shift();
    }
    const rides = legs.filter(L => L.type === "ride");
    const out = [];
    const sl = startLine(firstStop);
    out.push({ mode: sl.mode, dur: toStop[firstStop], t0: rides[0].t0 - toStop[firstStop], to: names.stops[firstStop], line: sl.line });
    for (const L of legs) {
      if (L.type === "ride") {
        const ps0 = tt.patStopPtr[L.pat], ri = tt.patRoute ? tt.patRoute[L.pat] : -1, seq = [];
        for (let i = L.bpos; i <= L.apos; i++) seq.push(tt.patStops[ps0 + i]);
        if (L.reversed) seq.reverse();
        const type = ri >= 0 ? names.routes.type[ri] : (tt.patType ? tt.patType[L.pat] : 3);
        out.push({ route: { name: (ri >= 0 && names.routes.short[ri]) || RIDE_LABEL[type] || "spoj", type, color: ri >= 0 ? names.routes.color[ri] : "" },
                   from: names.stops[L.board], to: names.stops[L.alight], stops: L.apos - L.bpos, t0: L.t0, t1: L.t1, dur: L.t1 - L.t0,
                   line: seq.map(stopXY), seq, kind: shapeKind(type) });   // čára podle tvarů (shapeLegs)
      } else if (L.type === "transfer") {
        out.push({ mode: "walk", dur: L.dur, to: names.stops[L.to], line: [stopXY(L.from), stopXY(L.to)] });
      }
    }
    const lastRide = rides[rides.length - 1];
    out.push({ mode: bt ? "bike" : "walk", dur: fromStop[lastStop], t0: lastRide.t1, to: "cíl",
               line: [stopXY(lastStop), ...predLine(G, predR, Gnode[lastStop]), [ex, ey]] });
    options.push({ depart: rides[0].t0 - toStop[firstStop], arrive: lastRide.t1 + fromStop[lastStop], total: T, legs: out });
  }
  cleanup();
  if (!options.length) throw new Error("Trasu se nepodařilo složit.");
  if (rev) options.sort((a, b) => b.depart - a.depart);   // do bodu: nejpozdější odjezd první
  await shapeLegs(options, S);
  const pick = options[0];
  return { kind: "transit", options, selected: 0, total: pick.arrive - pick.depart, depart: pick.depart, arrive: pick.arrive, legs: pick.legs };
}

// ---------------------------------------------------------------- spojení výpočtů (nebo / zároveň)
// Spojení výsledků po uzlech. Čas výpočtu j v uzlu výpočtu i: na stejné síti jen týž uzel
// (přesně) - na jiné síti (auto x pěšky) blízké dosažené uzly (40 m, u auta 150 m) + chůze k nim.
// Úseky, které jsou na stejné síti ve dvou výpočtech, se kreslí jen jednou.
const NETS = ["walk", "bike", "car"], NEAR_M = [40, 40, 150];   // m: dohledání uzlu jiné sítě
function lodOf(rs) {
  const l = rs.map(r => r.meta.lod).filter(Boolean);
  return l.length ? { z: Math.min(...l.map(x => x.z)), coarse: l.reduce((p, x) => p + x.coarse, 0) } : undefined;
}
function combineResults(rs, op) {
  const P = META.params, lat = rs[0].meta.origin[1], sc = 1 / Math.cos(lat * Math.PI / 180);
  const cost = P.offnet_detour / (P.walk_kmh / 3.6) / sc;   // s chůze na jednotku 3857
  const K = rs.length;
  let N = 0, E = 0;
  for (const r of rs) { N += r.a.nx.length; E += r.a.ea.length; }
  const X = new Float64Array(N), Y = new Float64Array(N), Tn = new Float64Array(N);
  const NET = new Uint8Array(N), LAY = new Uint8Array(N), base = [], netsOf = new Uint8Array(K);
  let off = 0;
  rs.forEach((r, li) => {
    base.push(off);
    const [ox, oy] = r.origin, a = r.a, n = a.nx.length, parts = r.parts || [{ net: r.meta.mode === "transit" ? "walk" : r.meta.mode, nodes: n }];
    let pi = 0, pEnd = parts[0].nodes;
    for (let i = 0; i < n; i++) {
      while (i >= pEnd && pi < parts.length - 1) pEnd += parts[++pi].nodes;
      const k = off + i, net = NETS.indexOf(parts[pi].net);
      X[k] = Math.round(a.nx[i] + ox); Y[k] = Math.round(a.ny[i] + oy);
      Tn[k] = a.nt[i] === 65535 ? Infinity : a.nt[i];
      NET[k] = net; LAY[k] = li; netsOf[li] |= 1 << net;
    }
    off += n;
  });
  // přesná shoda: uzly seřazené radixem podle (síť, x, y) -> skupiny stejného místa - gMin[g * K + j] =
  // nejmenší čas výpočtu j ve skupině g. (Hashovací tabulka přes ~50 MB byla pomalá náhodnými přístupy.)
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (let k = 0; k < N; k++) {
    if (X[k] < x0) x0 = X[k]; if (X[k] > x1) x1 = X[k];
    if (Y[k] < y0) y0 = Y[k]; if (Y[k] > y1) y1 = Y[k];
  }
  const bitsOf = (v) => Math.max(1, 32 - Math.clz32(v));
  const xb = bitsOf(x1 - x0), yb = bitsOf(y1 - y0);
  const kX = new Int32Array(N), kY = new Int32Array(N);
  for (let k = 0; k < N; k++) { kX[k] = (NET[k] << xb) | (X[k] - x0); kY[k] = Y[k] - y0; }
  const oA = new Int32Array(N), oB = new Int32Array(N);
  for (let k = 0; k < N; k++) oA[k] = k;
  let order = radixBy(oA, kY, yb, oB);
  order = radixBy(order, kX, xb + 2, order === oA ? oB : oA);
  const gid = new Int32Array(N), gMin = new Float32Array(N * K).fill(Infinity);   // časy jsou celá čísla < 2^16
  let G = 0;
  for (let i = 0; i < N; i++) {   // po skupinách za sebou (zápisy do gMin jdou postupně)
    const k = order[i];
    if (i && (kX[k] !== kX[order[i - 1]] || kY[k] !== kY[order[i - 1]])) G++;
    gid[k] = G;
    const o = G * K + LAY[k];
    if (Tn[k] < gMin[o]) gMin[o] = Tn[k];
  }
  G = N ? G + 1 : 0;
  // blízké uzly jiné sítě: mřížka zvlášť pro každý výpočet a síť, poloměr podle hustoty
  // cílové sítě (uzly auta jsou po zjednodušení řetězců až 250 m od sebe, pěší husté)
  const mixed = netsOf.some(m => m !== netsOf[0] || (m & (m - 1)));
  // Hustá mřížka zvlášť pro každý výpočet a síť (buňka >= R, prohledají se buňky, které kruh R zasáhne,
  // obálka uzlů té mřížky).
  // Uzly se do buněk vkládají od nejpozdějšího času, takže každý seznam je vzestupně podle času a hledání
  // v buňce skončí u prvního uzlu, který už nemůže zlepšit. Pořadí dotazů podle místa drží buňky v cache.
  const grids = [];   // grids[j * 3 + net] = { R2, c, x0, y0, nx, ny, head }
  const gNext = mixed ? new Int32Array(N) : null;
  if (mixed) {
    const cnt = new Int32Array(K * 3), bx0 = new Float64Array(K * 3).fill(Infinity), by0 = new Float64Array(K * 3).fill(Infinity);
    const bx1 = new Float64Array(K * 3).fill(-Infinity), by1 = new Float64Array(K * 3).fill(-Infinity);
    for (let k = 0; k < N; k++) {
      if (Tn[k] === Infinity) continue;
      const g = LAY[k] * 3 + NET[k];
      cnt[g]++;
      if (X[k] < bx0[g]) bx0[g] = X[k]; if (X[k] > bx1[g]) bx1[g] = X[k];
      if (Y[k] < by0[g]) by0[g] = Y[k]; if (Y[k] > by1[g]) by1[g] = Y[k];
    }
    for (let g = 0; g < K * 3; g++) {
      if (!cnt[g]) continue;
      const R = NEAR_M[g % 3] * sc, w = bx1[g] - bx0[g], h = by1[g] - by0[g];
      const c = Math.max(R, Math.sqrt((w + R) * (h + R) / (2 * cnt[g])));   // ~2 buňky na uzel (velikost změřena: čas skoro stejný)
      const nx = Math.floor(w / c) + 1, ny = Math.floor(h / c) + 1;
      grids[g] = { R, R2: R * R, c, x0: bx0[g], y0: by0[g], nx, ny, head: new Int32Array(nx * ny).fill(-1) };
    }
    const cT = new Int32Array(65536);   // dosažené uzly sestupně podle času (počítací řazení)
    let nr = 0;
    for (let k = 0; k < N; k++) if (Tn[k] !== Infinity) { cT[65535 - Tn[k]]++; nr++; }
    for (let i = 0, acc = 0; i < 65536; i++) { const c = cT[i]; cT[i] = acc; acc += c; }
    const byT = new Int32Array(nr);
    for (let k = 0; k < N; k++) if (Tn[k] !== Infinity) byT[cT[65535 - Tn[k]]++] = k;
    for (let i = 0; i < nr; i++) {
      const k = byT[i], G = grids[LAY[k] * 3 + NET[k]];
      const h = Math.floor((Y[k] - G.y0) / G.c) * G.nx + Math.floor((X[k] - G.x0) / G.c);
      gNext[k] = G.head[h]; G.head[h] = k;
    }
  }
  // nejmenší čas do (x, y) přes uzly výpočtu j na jiné síti - kandidáty >= cap přeskočí,
  // skončí, jakmile najde hodnotu <= stop ("zároveň" potřebuje jen vědět, že j stihne dřív)
  const near = (j, net, x, y, cap, stop) => {
    let best = cap;
    for (let n = 0; n < 3; n++) {
      const G = grids[j * 3 + n];
      if (n === net || !G) continue;
      const ax = Math.max(Math.floor((x - G.R - G.x0) / G.c), 0), bx = Math.min(Math.floor((x + G.R - G.x0) / G.c), G.nx - 1);
      const ay = Math.max(Math.floor((y - G.R - G.y0) / G.c), 0), by = Math.min(Math.floor((y + G.R - G.y0) / G.c), G.ny - 1);
      for (let gy = ay; gy <= by; gy++) {
        const cy0 = G.y0 + gy * G.c, ey = Math.max(cy0 - y, 0, y - cy0 - G.c), ey2 = ey * ey;
        for (let gx = ax; gx <= bx; gx++) {
          const cx0 = G.x0 + gx * G.c, ex0 = Math.max(cx0 - x, 0, x - cx0 - G.c), d2c = ex0 * ex0 + ey2;
          if (d2c > G.R2) continue;   // buňka celá dál než R
          const lb = Math.sqrt(d2c) * cost;   // dolní mez chůze do buňky
          for (let q = G.head[gy * G.nx + gx]; q >= 0; q = gNext[q]) {
            if (Tn[q] + lb >= best) break;   // dál jen pozdější uzly - nezlepší
            const ex = X[q] - x, ez = Y[q] - y, d2 = ex * ex + ez * ez;
            if (d2 <= G.R2) {
              const t = Tn[q] + Math.sqrt(d2) * cost;
              if (t < best) { best = t; if (best <= stop) return best; }
            }
          }
        }
      }
    }
    return best;
  };
  const [o0x, o0y] = rs[0].origin, any = op === "any";
  const nx = new Float32Array(N), ny = new Float32Array(N), nt = new Uint16Array(N);
  const budget = Math.min(...rs.map(r => r.budget));
  if (mixed) {
    const gT = mixedFields(rs, K, G, gid, order, gMin, NET, X, Y, base, netsOf, near, budget, any, sc);
    for (let k = 0; k < N; k++) {
      let t = gT[gid[k]];
      // "zároveň" i s vlastním časem uzlu (víc uzlů téhož výpočtu na jednom místě - most nad silnicí)
      if (!any && t !== Infinity && Tn[k] > t) t = Tn[k] > budget ? Infinity : Tn[k];
      nx[k] = X[k] - o0x; ny[k] = Y[k] - o0y;
      nt[k] = t === Infinity ? 65535 : Math.min(65534, Math.ceil(t));
    }
  } else for (let oi = 0; oi < N; oi++) {   // v pořadí podle místa: sousední dotazy do mřížky jsou blízko v paměti
    const k = order[oi];
    let t = Tn[k];
    const i = LAY[k], net = NET[k], x = X[k], y = Y[k], gb = gid[k] * K;
    for (let j = 0; j < K; j++) {
      if (j === i) continue;
      if (any) {
        const te = gMin[gb + j];
        if (te < t) t = te;
        if (mixed && (netsOf[j] & ~(1 << net))) t = near(j, net, x, y, t, -1);
      } else {
        if (t > budget) { t = Infinity; break; }   // "zároveň" mimo dosah aspoň jednoho
        let tj = gMin[gb + j];
        if (tj > t && mixed && (netsOf[j] & ~(1 << net))) tj = near(j, net, x, y, tj, t);
        if (tj > t) t = tj;
      }
    }
    nx[k] = X[k] - o0x; ny[k] = Y[k] - o0y;
    nt[k] = t === Infinity ? 65535 : Math.min(65534, Math.ceil(t));
  }
  // úseky - stejný úsek téže sítě z dalšího výpočtu skrýt (kreslil by se dvakrát). Klíč úseku bez směru =
  // skupiny obou konců (skupina = síť + souřadnice - menší číslo skupiny = menší souřadnice) - úseky se
  // stejným klíčem: první v pořadí platí, ostatní z jiného výpočtu se skryjí.
  const ea = new Uint32Array(E), eb = new Uint32Array(E), ew = new Uint16Array(E), eh = new Uint8Array(E), ec = new Uint8Array(E);
  const pe = new Int32Array(E), kp = new Int32Array(E), kq = new Int32Array(E), kl = new Uint8Array(E);
  let e0 = 0, np = 0;
  rs.forEach((r, li) => {
    const a = r.a, b0 = base[li];
    for (let e = 0; e < a.ea.length; e++) {
      let u = a.ea[e] + b0, v = a.eb[e] + b0;
      if (nt[v] < nt[u]) { const w = u; u = v; v = w; }   // kreslení čeká dřív dosažený konec jako první
      ea[e0] = u; eb[e0] = v; ew[e0] = a.ew[e]; eh[e0] = a.eh[e]; ec[e0] = a.ec ? a.ec[e] : 1;
      if (K > 1 && !eh[e0] && nt[u] !== 65535) {
        const gu = gid[u], gv = gid[v];
        pe[np] = e0; kp[np] = gu < gv ? gu : gv; kq[np] = gu < gv ? gv : gu; kl[np] = li; np++;
      }
      e0++;
    }
  });
  if (np > 1) {
    const gb = bitsOf(G);
    const eA = new Int32Array(np), eB = new Int32Array(np);
    for (let i = 0; i < np; i++) eA[i] = i;
    let eo = radixBy(eA, kp, gb, eB);
    eo = radixBy(eo, kq, gb, eo === eA ? eB : eA);   // stabilní: ve skupině zůstane pořadí úseků
    for (let i = 0; i < np;) {
      const f = eo[i], P0 = kp[f], Q0 = kq[f], L0 = kl[f];
      let j = i + 1;
      for (; j < np && kp[eo[j]] === P0 && kq[eo[j]] === Q0; j++) if (kl[eo[j]] !== L0) eh[pe[eo[j]]] = 1;
      i = j;
    }
  }
  return {
    origin: rs[0].origin, budget,
    meta: { combined: true, op, mixed, origin: rs[0].meta.origin, layers: rs.map(r => r.meta),
            clipped: rs.some(r => r.meta.clipped), lod: lodOf(rs) },
    a: { nx, ny, nt, ea, eb, ew, eh, ec },
  };
}

// Spojení výpočtů na různých sítích (auto a MHD, kolo a pěšky...): čas výpočtu j v každém místě, i v síti,
// kterou sám nepoužívá. Začne jeho vlastními časy a nejbližšími uzly jiné sítě do R + chůze k nim (near),
// pak pokračuje pěšky po úsecích pěší sítě a sítě kola ze všech výsledků (pěší úsek časem průchodu, úsek
// kola délkou při chůzi, po silnicích pro auta se nechodí). Bez toho by se čas auta dostal jen 40 m od
// silnice a vedlejší ulice by zůstaly s časem druhého výpočtu - dvě mapy přes sebe místo jedné.
// Vrací čas skupiny (místo + síť): "any" nejmenší ze všech výpočtů, "all" největší (mimo dosah = INF).
function mixedFields(rs, K, G, gid, order, gMin, NET, X, Y, base, netsOf, near, budget, any, sc) {
  const P = META.params, walkCost = 1 / (P.walk_kmh / 3.6) / sc;   // s chůze na jednotku 3857 po cestě
  const W = NETS.indexOf("walk"), B = NETS.indexOf("bike");
  // zástupce skupiny: síť a souřadnice
  const gNet = new Uint8Array(G), gX = new Float64Array(G), gY = new Float64Array(G);
  for (let i = 0, last = -1; i < order.length; i++) {
    const k = order[i], g = gid[k];
    if (g !== last) { gNet[g] = NET[k]; gX[g] = X[k]; gY[g] = Y[k]; last = g; }
  }
  // sousedství skupin přes pěší úseky a úseky kola (oba směry)
  const deg = new Int32Array(G + 1);
  const walkable = (u, v) => NET[u] === NET[v] && (NET[u] === W || NET[u] === B);
  rs.forEach((r, li) => {
    const a = r.a, b0 = base[li];
    for (let e = 0; e < a.ea.length; e++) {
      const u = a.ea[e] + b0, v = a.eb[e] + b0;
      if (walkable(u, v)) { deg[gid[u] + 1]++; deg[gid[v] + 1]++; }
    }
  });
  for (let g = 0; g < G; g++) deg[g + 1] += deg[g];
  const adj = new Int32Array(deg[G]), wt = new Float32Array(deg[G]), fill = deg.slice(0, G);
  rs.forEach((r, li) => {
    const a = r.a, b0 = base[li];
    for (let e = 0; e < a.ea.length; e++) {
      const u = a.ea[e] + b0, v = a.eb[e] + b0;
      if (!walkable(u, v)) continue;
      const gu = gid[u], gv = gid[v];
      const w = NET[u] === W ? a.ew[e] : Math.hypot(X[u] - X[v], Y[u] - Y[v]) * walkCost;
      adj[fill[gu]] = gv; wt[fill[gu]++] = w;
      adj[fill[gv]] = gu; wt[fill[gv]++] = w;
    }
  });
  // Vlastní časy výpočtu jsou podél jeho sítě už nejkratší (a nejmenší z několika takových taky), šířit
  // se tedy musí jen z míst, kde čas zlepšil uzel jiné sítě (near) - ta jdou do haldy.
  const H = new Heap();
  const spread = (f) => {
    while (H.n) {
      const g = H.pop(), t = H.top;
      if (t > f[g]) continue;
      for (let q = deg[g]; q < deg[g + 1]; q++) {
        const h = adj[q], tt = t + wt[q];
        if (tt < f[h] && tt <= budget) { f[h] = tt; H.push(tt, h); }
      }
    }
  };
  const seed = (f, j) => {   // uzly jiné sítě výpočtu j do R + chůze k nim (jen místa, kde j vlastní čas nemá)
    for (let g = 0; g < G; g++) {
      if (!(netsOf[j] & ~(1 << gNet[g])) || gMin[g * K + j] !== Infinity) continue;
      const t = near(j, gNet[g], gX[g], gY[g], f[g], -1);
      if (t < f[g]) { f[g] = t; if (t <= budget && deg[g + 1] > deg[g]) H.push(t, g); }
    }
  };
  if (any) {   // nejmenší ze všech výpočtů: jedno hledání ze všech zdrojů najednou
    const f = new Float64Array(G);
    for (let g = 0; g < G; g++) { let t = Infinity; for (let j = 0; j < K; j++) if (gMin[g * K + j] < t) t = gMin[g * K + j]; f[g] = t; }
    for (let j = 0; j < K; j++) seed(f, j);
    spread(f);
    return f;
  }
  let out = null;   // "zároveň": každý výpočet zvlášť, pak největší
  for (let j = 0; j < K; j++) {
    const f = new Float64Array(G);
    for (let g = 0; g < G; g++) f[g] = gMin[g * K + j];
    seed(f, j);
    spread(f);
    if (!out) out = f;
    else for (let g = 0; g < G; g++) if (f[g] > out[g]) out[g] = f[g];
  }
  for (let g = 0; g < G; g++) if (out[g] > budget) out[g] = Infinity;   // mimo dosah aspoň jednoho
  return out;
}

// ---------------------------------------------------------------- hlavní výpočet
// Dlaždice, kam se z hranice načtené oblasti ještě dá stihnout dojet. Hranice = úseky
// z dosažených uzlů do nenačtených dlaždic (souřadnice cíle jsou v tabulce cílů mimo
// dlaždici). Dolní mez času do dlaždice = čas na konci úseku + vzdálenost k obálce / vmax.
// Na nejkratší cestě k libovolnému nenačtenému uzlu je první výstup z načtené oblasti
// spočítaný přesně (celá předchozí cesta je načtená), takže dokud se něco přidává,
// výsledek není hotový - a když se nic nepřidá, je přesný. S jádrem (useCore) stačí, když je
// dlaždice načtená aspoň v jádru.
function frontierTiles(M, visited, budget, sc, useCore = false, rev = false) {
  const dist = M.dist, fx = [], fy = [], ft = [], core = useCore && !!M.core, adj = [null, 0, 0];
  const loaded = (i) => !!M.tiles[i] || (core && !!M.core[i]);
  for (let i = 0; i < visited.length; i++) {
    const u = visited[i], du = dist[u];
    if (!(du <= budget) || !adjOf(M, u, core, adj, rev)) continue;
    const O = adj[0], li = adj[1];
    for (let e = O.eptr[li]; e < O.eptr[li + 1]; e++) {
      const k = O.extSlot[e];
      if (k < 0) continue;
      const tv = du + O.ws[e];
      if (tv > budget || loaded(tileOf(M, O.tgt[e]))) continue;
      fx.push(O.ex[k]); fy.push(O.ey[k]); ft.push(tv);
    }
  }
  const out = [];
  if (!fx.length) return out;
  const inv = 1 / (sc * M.vmax);
  for (let i = 0; i < M.index.length; i++) {
    if (loaded(i)) continue;
    const t = M.index[i];
    for (let k = 0; k < fx.length; k++) {
      const dx = Math.max(t[2] - fx[k], 0, fx[k] - t[4]), dy = Math.max(t[3] - fy[k], 0, fy[k] - t[5]);
      if (ft[k] + Math.hypot(dx, dy) * inv <= budget) { out.push(i); break; }
    }
  }
  return out;
}

function probesOf(M, q) {   // kontrolní časy do bodů (stejně jako Python reference v testech shody)
  const v = META.params.walk_kmh / 3.6;
  return q.probes.map(([la, lo]) => {
    const [px, py] = toMerc(lo, la);
    let best = INF;
    for (const [u, d] of nearest(M, px, py, la, 6, 300)) best = Math.min(best, M.dist[u] + d * META.params.offnet_detour / v);
    return best / 60;
  });
}

// První vlna: u auta okolí při ~58 km/h (vmax je přes 110 km/h a mez by stáhla půl
// republiky), další vlny jen dlaždice, které jsou z hranice ještě dosažitelné.
const FIRST_WAVE_V = { car: 16, bike: 5.1, walk: 1.4 };   // m/s (kolo a chůze: rovina - vmax platí z kopce)
const MAX_DETAIL_TILES = 48;   // detail najednou pro výřez mapy

// Dosah jedním způsobem po síti M (časy zůstanou v M.dist). Dlaždice se načítají ve vlnách,
// dokud z hranice načtené oblasti ještě jde něco stihnout (frontierTiles - výsledek je přesný).
// Síť s jádrem (useCore): detail jen u výchozího bodu a pro dosažené dlaždice ve výřezu mapy
// (view = {x0, y0, x1, y1, z} v EPSG:3857, od zoomu coreCfg.detail_zoom - "all" = všude), jinde jádro.
// Průběžné výsledky při stahování: když chybí aspoň tolik dlaždic, spočítá se nejdřív okolí z toho, co je
// (nebo se stáhne hned), a zbytek se mezitím stahuje dál. S daty v paměti se nic navíc nepočítá.
const STREAM_MIN_TILES = 6;
// dokončí se p do ms milisekund? (data z mezipaměti: průběžný výsledek by jen zdržel)
const settled = (p, ms) => Promise.race([p.then(() => true, () => true), new Promise(r => setTimeout(() => r(false), ms))]);
async function reach(M, mx, my, lat, budget, say, onPartial, view = null, useCore = true, rev = false) {
  const sc = scaleAt(lat), pad = META.params.snap_max_m + 200, core = useCore && !!M.core;
  const v1 = Math.min(M.vmax, FIRST_WAVE_V[M.mode] || M.vmax), r1 = (budget * v1 + pad) * sc;
  const det0 = tilesNear(M, mx, my, core ? pad * sc : r1), core0 = core ? tilesNear(M, mx, my, r1) : [];
  const missing = det0.filter(i => !M.tiles[i]).length + core0.filter(i => !M.tiles[i] && !M.core[i]).length;
  let nTiles = 0, early = null;
  if (onPartial && missing >= STREAM_MIN_TILES) {
    // nejbližší dlaždice (třetina poloměru) do fronty stahování napřed, hned za nimi zbytek
    const accN = { ms: 0, bytes: 0 }, rn = Math.max(pad * sc, r1 / 3);
    const near = core ? Promise.all([ensureTiles(M, tilesNear(M, mx, my, pad * sc), accN), ensureCore(M, tilesNear(M, mx, my, rn), accN)])
                      : ensureTiles(M, tilesNear(M, mx, my, rn), accN);
    early = core ? Promise.all([ensureTiles(M, det0), ensureCore(M, core0)]) : Promise.all([ensureTiles(M, det0)]);
    await near;
    ACC.bytes += accN.bytes;
    if (!(await settled(early, 30))) {
      const [sN, sT] = originSources(M, mx, my, lat), vis = dijkstra(M, sN, sT, budget, core, rev);
      onPartial(vis);
      resetDist(M, vis);
    }
  }
  nTiles += early ? (await early).reduce((a, b) => a + b, 0)
                  : core ? await ensureTiles(M, det0) + await ensureCore(M, core0) : await ensureTiles(M, det0);
  const [srcN, srcT] = originSources(M, mx, my, lat);
  let visited, tRoute = 0, waves = 1;
  for (;;) {
    const tr = performance.now();
    visited = dijkstra(M, srcN, srcT, budget, core, rev);
    const more = frontierTiles(M, visited, budget, sc, core, rev);
    tRoute += performance.now() - tr;
    if (!more.length) break;
    if (onPartial) onPartial(visited);   // co je hotové, ukázat hned - zbytek dotáhnout
    resetDist(M, visited);
    say("Načítám další dosažitelné okolí…");
    nTiles += core ? await ensureCore(M, more) : await ensureTiles(M, more);
    waves++;
  }
  if (core && view && (view === "all" || view.z >= M.coreCfg.detail_zoom)) {
    // dosažené dlaždice ve výřezu: do dlaždice se vstupuje uzly na její hranici (jsou v jádru)
    const want = [];
    for (let i = 0; i < M.index.length; i++) {
      const C = M.core[i];
      if (M.tiles[i] || !C) continue;
      const t = M.index[i];
      if (view !== "all" && (t[4] < view.x0 || t[2] > view.x1 || t[5] < view.y0 || t[3] > view.y1)) continue;
      for (let k = 0; k < C.nc; k++) if (M.dist[C.ids[k]] <= budget) { want.push(i); break; }
    }
    if (want.length) {
      resetDist(M, visited);
      say(`Načítám detail ve výřezu mapy (${want.length} dlaždic)…`);
      nTiles += await ensureTiles(M, view === "all" ? want : want.slice(0, MAX_DETAIL_TILES));
      const tr = performance.now();
      visited = dijkstra(M, srcN, srcT, budget, core, rev);
      tRoute += performance.now() - tr;
    }
  }
  return { visited, nTiles, tRoute, waves, srcN, srcT, core };
}

// dva výsledky (různé sítě) do jednoho seznamu úseků pro kreslení
function mergeResults(r1, r2) {
  const a = r1.a, b = r2.a, n1 = a.nx.length;
  const cat = (T, x, y, add = 0) => {
    const o = new T(x.length + y.length);
    o.set(x);
    if (add) for (let i = 0; i < y.length; i++) o[x.length + i] = y[i] + add; else o.set(y, x.length);
    return o;
  };
  return {
    a: { nx: cat(Float32Array, a.nx, b.nx), ny: cat(Float32Array, a.ny, b.ny), nt: cat(Uint16Array, a.nt, b.nt),
         ea: cat(Uint32Array, a.ea, b.ea, n1), eb: cat(Uint32Array, a.eb, b.eb, n1), ew: cat(Uint16Array, a.ew, b.ew),
         eh: cat(Uint8Array, a.eh, b.eh), ec: cat(Uint8Array, a.ec, b.ec) },
    clipped: r1.clipped || r2.clipped, segments: r1.segments + r2.segments, coarse: (r1.coarse || 0) + (r2.coarse || 0),
    drawOnly: (r1.drawOnly || 0) + (r2.drawOnly || 0),
  };
}

const ACCESS_LABEL = { bike: "kolem", car: "autem" };
const RAIL = 2;   // route_type vlaku

async function computeImpl(q, say, onPartial) {
  const t0 = performance.now();
  ACC = { ms: 0, bytes: 0 };
  const acc = ACC;
  await loadMeta();
  const graphMode = q.mode === "transit" ? "walk" : q.mode;
  const rev = !!q.arrive;   // "do bodu": časy z každého místa do bodu (u MHD s příjezdem do q.depS)
  const access = q.mode === "transit" && ACCESS_LABEL[q.access] ? q.access : null;   // auto/kolo k zastávce
  const M = await getMode(graphMode);
  const budget = Math.round(q.minutes * 60), [mx, my] = toMerc(q.lon, q.lat), sc = scaleAt(q.lat);
  const meta = { mode: q.mode, origin: [q.lon, q.lat], minutes: q.minutes, waves: 1 };
  {   // napojení na síť: bod zůstává, kde je (i daleko od sítě), k času se přičte chůze k nejbližším uzlům
    const e = await nearestAny(M, mx, my, q.lat);
    if (e) {
      const [x, y] = xyOf(M, e[0]), [lon, lat] = toLonLat(x, y), P = META.params;
      meta.entry = [lat, lon]; meta.entry_m = Math.round(e[1]);
      meta.entry_s = Math.ceil(e[1] * P.offnet_detour / (P.walk_kmh / 3.6));   // stejně jako originSources
    }
  }
  if (access) meta.access = access;
  if (rev) meta.arrive = true;
  let visited, tRoute = 0, nTiles = 0, direct = null, core = false, G = M;
  if (q.mode === "transit") {
    // MHD. Z bodu: k zastávce pěšky, kolem/autem (přímý dosah vozidlem se kreslí taky), nebo kolem do
    // vlaku (jen vlaky, od vlaku kolem). Do bodu: totéž obráceně - od poslední zastávky pěšky (u kola ve
    // vlaku kolem) do bodu, k první zastávce pěšky a/nebo autem/kolem (i rovnou do bodu).
    const S = await getStops(), tt = await getTT(q.date), bt = q.access === "bike_train";
    const vm = bt ? "bike" : access, A = vm ? await getMode(vm) : null;
    const allow = bt && tt.patType ? Uint8Array.from(tt.patType, t => (t === RAIL ? 1 : 0)) : null;
    if (vm) meta.access = q.access;
    let extra = null, egresses = null, noWalk = false;
    const pad = (META.params.snap_max_m + 200) * sc;
    if (bt || (access && !rev)) {
      // vozidlo u výchozího bodu (z bodu) nebo kolo od nádraží do cíle (do bodu s kolem ve vlaku)
      say(`Počítám dosah ${bt ? "kolem" : ACCESS_LABEL[access]}…`);
      try {
        const r = await reach(A, mx, my, q.lat, budget, say, null, null, false, rev);
        nTiles += r.nTiles; tRoute += r.tRoute;
        const node = S.acc[vm].node, off = S.acc[vm].off;
        extra = new Float64Array(S.n).fill(INF);
        let cnt = 0;
        for (let s = 0; s < S.n; s++) { const u = node[s]; if (u >= 0 && A.dist[u] <= budget) { extra[s] = A.dist[u] + off[s]; cnt++; } }
        meta.access_stops_vehicle = cnt;
        if (bt) {   // kolo ve vlaku: jen kolem, odchod po síti kola (s jízdou rovnou z bodu)
          resetDist(A, r.visited);
          noWalk = true;
          egresses = [{ M: A, node, off, origin: [r.srcN, r.srcT] }];
        } else direct = { A, visited: r.visited };
      } catch (e) {   // výchozí bod daleko od silnice nebo chyba stahování: jen pěšky
        meta.access_error = String(e && e.message || e);
        resetMode(A);
      }
    }
    say("Načítám síť…");
    const v1 = Math.min(M.vmax, FIRST_WAVE_V.walk);
    nTiles += await ensureTiles(M, tilesNear(M, mx, my, budget * v1 * sc + pad));
    const [srcN, srcT] = originSources(M, mx, my, q.lat);
    if (!egresses) egresses = [{ M, node: S.node, off: S.off, origin: [srcN, srcT] }];
    if (access && rev && !meta.access_error) {
      // do bodu s autem/kolem: k první zastávce (P+R u metra a vlaku, kolo kamkoli) i rovnou do bodu
      try {
        nTiles += await ensureTiles(A, tilesNear(A, mx, my, pad));
        egresses.push({ M: A, node: S.acc[access].node, off: S.acc[access].off, origin: originSources(A, mx, my, q.lat) });
      } catch (e) { meta.access_error = String(e && e.message || e); resetMode(A); }
    }
    const tr = performance.now();
    const onPart = onPartial && ((G2, vis) => {   // průběžný výsledek (okolí bodu, dokud se stahuje zbytek)
      const pr = buildResult(G2, vis, budget, mx, my, q.lat);
      onPartial({ origin: [mx, my], budget, meta: { ...meta, partial: true, segments: pr.segments }, a: pr.a });
    });
    const r = await transitTimes(M, srcN, srcT, mx, my, q.lat, q.depS, budget, q.windowS, q.percentile,
                                 q.rounds || 5, q.date, say, extra, { rev, noWalkAccess: noWalk, egresses, allow, onPartial: onPart });
    Object.assign(meta, r.meta);
    G = egresses[0].M; visited = r.visitedList[0];
    if (egresses[1]) direct = { A: egresses[1].M, visited: r.visitedList[1] };
    tRoute += performance.now() - tr;
  } else {
    const r = await reach(M, mx, my, q.lat, budget, say, onPartial && ((vis) => {
      const pr = buildResult(M, vis, budget, mx, my, q.lat, true);
      onPartial({ origin: [mx, my], budget, meta: { ...meta, partial: true, segments: pr.segments,
                  lod: pr.coarse ? { z: M.coreCfg.detail_zoom, coarse: pr.coarse } : undefined }, a: pr.a });
    }), q.view || null, true, rev);
    visited = r.visited; nTiles += r.nTiles; tRoute += r.tRoute; meta.waves = r.waves; core = r.core;
  }
  if (q.probes) {
    meta.probes = probesOf(G, q);
    if (direct) meta.probes = probesOf(direct.A, q).map((t, i) => Math.min(t, meta.probes[i]));
  }
  const tb = performance.now();
  let res = buildResult(G, visited, budget, mx, my, q.lat, core);
  resetDist(G, visited);
  let parts = [{ net: G.mode, nodes: res.a.nx.length }];
  if (direct) {
    const rd = buildResult(direct.A, direct.visited, budget, mx, my, q.lat);
    parts = [{ net: direct.A.mode, nodes: rd.a.nx.length }, ...parts];
    res = mergeResults(rd, res);
    resetDist(direct.A, direct.visited);
  }
  // úseky jen z jádra (hlavní silnice) -> mapa je v malém měřítku kreslí samotné, detail až od zoomu
  if (res.coarse) meta.lod = { z: M.coreCfg.detail_zoom, coarse: res.coarse };
  meta.draw_only_nodes = res.drawOnly || 0;
  const t1 = performance.now();
  Object.assign(meta, {
    clipped: res.clipped, segments: res.segments, ms_total: Math.round(t1 - t0), ms_load: Math.round(acc.ms),
    ms_compute: Math.max(0, Math.round(t1 - t0 - acc.ms)), ms_routing: Math.round(tRoute), ms_build: Math.round(t1 - tb),
    kb_loaded: Math.round(acc.bytes / 1024), tiles_loaded: nTiles,
  });
  return { origin: [mx, my], budget, meta, a: res.a, parts };
}

// ================================================================ veřejné API
// Výpočty jdou za sebou: sdílejí pole časů v sítích (M.dist), která mezi čekáním na data drží
// rozpracovaný výsledek. Souběžná volání compute/route se proto řadí do fronty - skipIf se zeptá,
// až výpočet přijde na řadu (worker tak přeskočí dotazy, které mezitím nahradil novější).

export class Superseded extends Error {
  constructor() { super("superseded"); this.name = "Superseded"; }
}
// Výpočet si nechává pomocná pole u sítě (časy, předchůdce, sloty, pole odchodu) a po sobě je vrací
// do výchozího stavu jen u uzlů, kterých se dotkl. Když uprostřed spadne (třeba se nepodaří stáhnout
// dlaždici), zůstaly by v nich zbytky a další výpočet by je vzal jako hotové časy: trasa by pak vedla
// rovnou čarou s nesmyslným časem. Po chybě se proto pole vyčistí celá (pár ms, jen při chybě).
function resetMode(M) {
  M.dist.fill(INF);
  for (const k of ["pred", "predRev", "slotOf"]) if (M[k]) M[k].fill(-1);
  M.egBuf = null; M.buckets = null; M.heap = new Heap();
}
const resetAll = () => { for (const M of Object.values(MODES)) resetMode(M); };

// Každé sestavení dat (denně) má jinak očíslované uzly. Soubory se stahují s ?v=<verze>, jenže GitHub Pages
// parametr ignoruje: stránka otevřená přes nasazení by k dlaždicím v paměti dotáhla dlaždice nového
// sestavení a zastávky by ukazovaly na jiné uzly (trasa rovnou čarou, nesmyslné časy). Po každém volání,
// které něco stahovalo, se proto verze na serveru ověří - když se změnila, data v paměti se zahodí
// a volání skončí chybou DataChanged (aplikace se obnoví, jiný klient může dotaz zopakovat).
export class DataChanged extends Error {
  constructor() { super("data-changed"); this.name = "DataChanged"; }
}
function dropData() {
  GEN++; META = null; VER = ""; STOPS = null; STOPS_P = null; NAMES_P = null; TT.clear(); SHAPES.clear();
  for (const k of Object.keys(MODES)) delete MODES[k];
  for (const k of Object.keys(MODE_P)) delete MODE_P[k];
}
async function checkVersion() {
  if (!LOADED || !VER) return;
  LOADED = false;
  let built;
  try { built = (await (await fetchOk(BASE + "meta.json", { cache: "no-store" })).json()).built; } catch (e) { return; }   // bez sítě nic nehlásit
  if (built && built !== VER) { dropData(); throw new DataChanged(); }
}

let queue = Promise.resolve();
function serial(task, skipIf) {
  const run = queue.then(async () => {
    if (skipIf && skipIf()) throw new Superseded();
    const r = await task();
    await checkVersion();
    return r;
  }).catch(e => { if (!(e instanceof Superseded)) resetAll(); throw e; });
  queue = run.catch(() => {});
  return run;
}
const noop = () => {};

// výchozí hodnoty dotazu a kontrola (popis polí: DOCS.md, "Dotaz")
async function normalize(q) {
  await loadMeta();
  if (!q || !Number.isFinite(q.lat) || !Number.isFinite(q.lon)) throw new Error("Dotaz potřebuje lat a lon (WGS84)");
  const modes = [...Object.keys(META.modes), ...(META.transit && META.modes.walk ? ["transit"] : [])];
  if (!modes.includes(q.mode)) throw new Error(`Neznámý způsob dopravy „${q.mode}“ (data mají: ${modes.join(", ")})`);
  const out = { minutes: 30, windowS: 600, percentile: 50, ...q };
  if (out.mode === "transit") {
    if (out.date === undefined) out.date = META.transit.dates[0];
    if (out.depS === undefined) out.depS = 8 * 3600;
    if (!META.transit.dates.includes(out.date)) throw new Error(`Jízdní řád pro ${out.date} není (data: ${META.transit.from} - ${META.transit.to})`);
  }
  return out;
}

/** Nastaví zdroj dat - před prvním výpočtem. data: adresa složky s meta.json (končí "/"),
 *  fetch: vlastní funkce místo globálního fetch (Node, testy, jiné úložiště). */
export function configure({ data, fetch: fetchFn } = {}) {
  if (META && data !== undefined && String(data) !== BASE) throw new Error("configure(): data už jsou načtená z jiné adresy");
  if (data !== undefined) BASE = String(data).endsWith("/") ? String(data) : String(data) + "/";
  if (fetchFn) FETCH = fetchFn;
}

/** Izochrona (z bodu nebo do bodu): časy v uzlech sítě a úseky ke kreslení. */
export function compute(query, { onProgress = noop, onPartial = null, skipIf = null } = {}) {
  return serial(async () => computeImpl(await normalize(query), onProgress, onPartial), skipIf);
}

/** Trasa do bodu (nebo z bodu do výchozího bodu dotazu, když query.arrive), u MHD varianty spojů. */
export function route(query, target, { onProgress = noop, skipIf = null } = {}) {
  return serial(async () => routeImpl(await normalize(query), target, onProgress), skipIf);
}

/** Spojení výsledků compute: "any" = dosažitelné aspoň jedním (nejrychlejší čas), "all" = všemi. */
export async function combine(results, op = "any") {
  await loadMeta();
  return combineResults(results, op);
}

/** Načte data dopředu (na pozadí, nezdržuje výpočty): "transit" = zastávky, jízdní řád dne, pěší síť. */
export async function prefetch(what = "transit", date = null) {
  await loadMeta();
  if (what === "transit" && META.transit) {
    await Promise.all([getStops(null), getTT(date || META.transit.dates[0], null), getMode("walk", null)]);
  } else if (META.modes[what]) {
    await getMode(what, null);
  }
}

/** Zahřátí: malý výpočet (nanejvýš 10 min) na pozadí, výsledek se zahodí. Kód se zkompiluje a pole
 *  se alokují dřív, než přijde skutečný dotaz - první 2-3 výpočty po načtení jsou pak o 50-90 ms
 *  rychlejší. Bod volte tam, kde se nejspíš bude počítat (střed mapy): načte i data okolí. */
export function warmup(query, { skipIf = null } = {}) {
  return serial(async () => {
    await computeImpl(await normalize({ ...query, minutes: Math.min(query.minutes || 10, 10), probes: undefined }), noop, null);
    return true;
  }, skipIf);
}

/** Pole výsledku, která jde předat postMessage bez kopírování. */
export const transferables = (r) => ["nx", "ny", "nt", "ea", "eb", "ew", "eh", "ec"]
  .map(k => r.a[k] && r.a[k].buffer).filter(Boolean);

export { loadMeta, toMerc };

/** Vnitřní funkce pro testy a pokusy - nejsou stabilní API. */
export const internals = { getMode, getStops, getTT, getNames, dijkstra, resetDist, originSources, nearest, scaleAt };
