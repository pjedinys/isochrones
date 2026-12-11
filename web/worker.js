/* Izochrony ČR – výpočet v prohlížeči (Web Worker).
 *
 * Data připravuje izochrony/export.py:
 *   data/meta.json, data/<mode>/index.json + t<i>.bin.gz (IT02), data/transit/stops.bin.gz (TR02),
 *   data/transit/tt-YYYYMMDD.bin.gz (TT03)
 * Algoritmy jsou přepisem Python verze (izochrony/graph.py, raptor.py, transit.py,
 * isochrone.py: _emit_edges) – ta slouží jako reference v testech shody.
 */
"use strict";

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

// stažená data a čas čekání na ně za právě běžící výpočet ({bytes, ms}); předčtení na pozadí
// předává null, aby se mu nepřičítalo (běží souběžně s výpočtem)
let ACC = null;
let VER = "";                       // verze dat (meta.built): součást URL -> neměnné soubory
const dataUrl = (path) => `data/${path}` + (VER ? `?v=${encodeURIComponent(VER)}` : "");
async function loadMeta() {
  if (!META) { META = await (await fetch("data/meta.json", { cache: "no-cache" })).json(); VER = META.built; }
  return META;
}
async function fetchBin(url, acc = ACC) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`Nelze načíst ${url} (${r.status})`);
  let buf = await r.arrayBuffer();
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
    if (m !== magic) throw new Error(`Špatný formát dat (${m}, čekáno ${magic}) – obnovte stránku`);
  }
  u32() { const v = this.dv.getUint32(this.off, true); this.off += 4; return v; }
  arr(T, n) {   // každé pole je zarovnané na 4 B (izochrony/export.py: _pad)
    const a = new T(this.buf, this.off, n);
    this.off += Math.ceil(n * T.BYTES_PER_ELEMENT / 4) * 4;
    return a;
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
  pop() {   // vrací uzel; klíč je v this.top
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
  const idx = await (await fetch(dataUrl(`${mode}/index.json`))).json();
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
  MODES[mode] = M;
  return M;
}

function parseTile(buf, start) {
  const r = new Reader(buf, "IT02");
  const n = r.u32(), E = r.u32(), nExt = r.u32(), flags = r.u32();
  const x = r.arr(Int32Array, n), y = r.arr(Int32Array, n), deg = r.arr(Uint8Array, n);
  const dt = r.arr(Int32Array, E), w = r.arr(Uint16Array, E);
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
  return { start, n, x, y, eptr, tgt, ws, ex, ey, extSlot, snap, hide, cls, mid, inE };
}

// Dlaždice jádra (CT01): uzly jádra s místním indexem, jejich hrany (přímé s třídou silnice,
// zkratky s 0) a souřadnice cílů mimo dlaždici. M.coreLocal[u] = index uzlu v jeho dlaždici jádra.
// vjezdy z jiných dlaždic: zdroj (id), cíl (místní index v dlaždici), čas, souřadnice zdroje
function readIn(r) {
  const k = r.u32();
  return { k, src: r.arr(Int32Array, k), loc: r.arr(Uint16Array, k), w: r.arr(Uint16Array, k),
           x: r.arr(Int32Array, k), y: r.arr(Int32Array, k) };
}

function parseCore(M, buf, start) {
  const r = new Reader(buf, "CT01");
  const nc = r.u32(), E = r.u32(), nExt = r.u32(), cflags = r.u32();
  const loc = r.arr(Uint16Array, nc), x = r.arr(Int32Array, nc), y = r.arr(Int32Array, nc), deg = r.arr(Uint8Array, nc);
  const dt = r.arr(Int32Array, E), w = r.arr(Uint16Array, E), ef = r.arr(Uint8Array, E);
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
  return { start, nc, ids, x, y, eptr, tgt, ws, ef, ex, ey, extSlot, inE, core: true };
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
    }
  }
  for (let k = 0; k < kIn; k++) {
    const l = locOf(O.start + inE.loc[k]);
    if (l < 0) continue;
    const j = fill[l]++;
    tgt[j] = inE.src[k]; ws[j] = inE.w[k] * 0.1; extSlot[j] = k;
  }
  O.rev = { start: O.start, n: O.n, nc: O.nc, ids: O.ids, x: O.x, y: O.y, eptr: cnt, tgt, ws, extSlot,
            ex: inE ? inE.x : new Int32Array(0), ey: inE ? inE.y : new Int32Array(0), core: isC };
  return O.rev;
}

function tileOf(M, node) {
  const s = M.starts;
  let lo = 0, hi = s.length - 1;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (s[mid] <= node) lo = mid; else hi = mid - 1; }
  return lo;
}

function tilesNear(M, cx, cy, r) {   // dlaždice, jejichž obálka je do r od bodu (jednotky 3857)
  const out = [];
  for (let i = 0; i < M.index.length; i++) {
    const t = M.index[i];
    const dx = Math.max(t[2] - cx, 0, cx - t[4]), dy = Math.max(t[3] - cy, 0, cy - t[5]);
    if (dx * dx + dy * dy <= r * r) out.push(i);
  }
  return out;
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
        p = fetchBin(dataUrl(`${M.mode}/${file}${i}.bin.gz`), acc).then(buf => { store[i] = parse(buf, M.index[i][0]); pend.delete(i); });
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
  loadMany(M, ids.filter(i => !M.tiles[i]), M.core, M.corePending, "c", (buf, start) => parseCore(M, buf, start), acc);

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

// omezený multi-source Dijkstra; časy zůstanou v M.dist (vrací navštívené uzly).
// M.dist je float32: do haldy se musí dávat už zaokrouhlený čas (Math.fround), jinak
// by uzel, jehož čas se uložením zaokrouhlil dolů, vypadal po vyjmutí jako zastaralý
// a nikdy by se nerozvinul. Kde je jen jádro, jdou hrany z něj: časy do uzlů jádra jsou přesné.
function dijkstra(M, srcNodes, srcTimes, limit, useCore = false, rev = false) {   // rev: po obrácených hranách
  const dist = M.dist, H = M.heap, vis = new IntList();
  H.n = 0;
  for (let i = 0; i < srcNodes.length; i++) {
    const s = srcNodes[i], t = Math.fround(srcTimes[i]);
    if (t <= limit && t < dist[s]) { if (dist[s] === INF) vis.push(s); dist[s] = t; H.push(t, s); }
  }
  const core = useCore && !!M.core, cl = M.coreLocal;
  let ts = -1, te = -1, T = null, C = null;
  while (H.n) {
    const u = H.pop(), d = H.top;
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
        dist[v] = nd; H.push(nd, v);
      }
    }
  }
  return vis.view().slice();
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
  const near = nearest(M, mx, my, lat, 4, P.snap_max_m);
  if (!near.length) throw new Error(`Bod je dál než ${P.snap_max_m} m od sítě – mimo ČR, nebo uprostřed vody či lesa bez cest.`);
  return [Int32Array.from(near, n => n[0]), Float64Array.from(near, n => n[1] * P.offnet_detour / v)];
}

// ---------------------------------------------------------------- výstup pro kreslení
// Port izochrony/isochrone.py: _emit_edges – každý úsek jednou, od dřív dosaženého konce.
// Kde je jen jádro, kreslí se jeho přímé hrany (silnice), zkratky ne. ec[e] = 1, když úsek
// patří mezi hlavní silnice (kreslí se i v malém měřítku), jinak 0.
function buildResult(M, visited, budget, ox, oy, lat, useCore = false) {
  const dist = M.dist, slotOf = M.slotOf || (M.slotOf = new Int32Array(M.n).fill(-1));
  const core = useCore && !!M.core, drawBit = M.coreCfg ? 1 << M.coreCfg.draw : 0;
  const sorted = Int32Array.from(visited).sort();
  // dosažené uzly v načtených dlaždicích (podle meze rychlosti tam leží všechny dosažené)
  const L = sorted.length, reached = new Int32Array(L), X0 = new Float32Array(L), Y0 = new Float32Array(L);
  const objs = new Array(L), loc = new Int32Array(L), kind = new Uint8Array(L), adj = [null, 0, 0];
  let nR = 0, coarse = 0;
  for (let i = 0; i < L; i++) {
    const u = sorted[i];
    if (!(dist[u] <= budget) || !adjOf(M, u, core, adj)) continue;
    const O = adj[0], li = adj[1];
    slotOf[u] = nR; reached[nR] = u; objs[nR] = O; loc[nR] = li; kind[nR] = adj[2]; coarse += adj[2];
    X0[nR] = O.x[li] - ox; Y0[nR] = O.y[li] - oy; nR++;
  }
  const hasEdge = (j, u) => {   // má dosažený uzel j hranu do u (silnici, ne zkratku jádra)?
    const O = objs[j], l = loc[j], k1 = O.eptr[l + 1], isC = kind[j] === 1;
    for (let k = O.eptr[l]; k < k1; k++) if (O.tgt[k] === u && (!isC || O.ef[k])) return true;
    return false;
  };
  const ea = new IntList(nR * 2), eb = new IntList(nR * 2), ewl = new IntList(nR * 2), ehl = new IntList(nR * 2);
  const ecl = new IntList(nR * 2), farIdx = new Map(), farXY = [];
  const nt = new Uint16Array(nR);
  for (let i = 0; i < nR; i++) {
    const u = reached[i], O = objs[i], li = loc[i], isC = kind[i] === 1, tu = dist[u];
    nt[i] = Math.ceil(tu);
    for (let e = O.eptr[li]; e < O.eptr[li + 1]; e++) {
      if (isC && !O.ef[e]) continue;   // zkratka jádra není úsek silnice
      const v = O.tgt[e], tv = dist[v], pv = tv <= budget ? slotOf[v] : -1;
      // dřív dosažený je v: úsek vydá v, pokud má opačnou hranu v -> u (jinak jednosměrka)
      if (pv >= 0 && !(tu < tv || (tu === tv && u < v)) && hasEdge(pv, u)) continue;
      ea.push(i);
      ehl.push(!isC && O.hide && (O.hide[e >> 3] >> (e & 7)) & 1 ? 1 : 0);
      ewl.push(Math.min(NONE16 - 1, Math.max(1, Math.ceil(O.ws[e]))));   // čas úseku (i pro spojování výpočtů)
      const f = isC ? O.ef[e] : O.cls ? O.cls[e] : -1;
      ecl.push(f < 0 || !drawBit || (f & drawBit) ? 1 : 0);
      if (pv >= 0) { eb.push(pv); continue; }
      // vzdálený konec částečně dosaženého úseku (souřadnice z dlaždice, nebo z tabulky
      // cílů mimo dlaždici – sousední dlaždice nemusí být načtená)
      let j = farIdx.get(v);
      if (j === undefined) {
        const k = O.extSlot[e];
        let xy;
        if (k >= 0) xy = [O.ex[k], O.ey[k]];
        else if (!isC) xy = [O.x[v - O.start], O.y[v - O.start]];
        else { const lv = M.coreLocal[v]; xy = [O.x[lv], O.y[lv]]; }
        j = nR + farXY.length; farIdx.set(v, j); farXY.push(xy);
      }
      eb.push(j);
    }
  }
  for (let i = 0; i < nR; i++) slotOf[reached[i]] = -1;
  // osa ulice místo dvou chodníků: konec má čas bližšího chodníku + dojití do osy (zdroj -1 = není)
  const mxy = [], mt = [];
  const tOf = (a, oa, b, ob) => Math.min(a >= 0 ? dist[a] + oa * 0.1 : INF, b >= 0 ? dist[b] + ob * 0.1 : INF);
  const seen = new Set();
  for (let i = 0; i < nR; i++) {
    const T = objs[i];
    if (kind[i] !== 0 || !T.mid || seen.has(T)) continue;
    seen.add(T);
    const D = T.mid;
    for (let k = 0; k < D.k; k++) {
      const t1 = tOf(D.na1[k], D.oa1[k], D.nb1[k], D.ob1[k]), t2 = tOf(D.na2[k], D.oa2[k], D.nb2[k], D.ob2[k]);
      if (Math.min(t1, t2) > budget) continue;
      const first = t1 <= t2;   // úsek od dřív dosaženého konce
      const ia = nR + farXY.length + mxy.length, tb = first ? t2 : t1;
      mxy.push(first ? [D.x1[k], D.y1[k]] : [D.x2[k], D.y2[k]], first ? [D.x2[k], D.y2[k]] : [D.x1[k], D.y1[k]]);
      mt.push(Math.ceil(first ? t1 : t2), tb <= budget ? Math.ceil(tb) : NONE16);
      ea.push(ia); eb.push(ia + 1); ehl.push(0); ecl.push(1);
      ewl.push(Math.min(NONE16 - 1, Math.max(1, Math.ceil(D.t[k] / 10))));
    }
  }
  const N = nR + farXY.length + mxy.length;
  const X = new Float32Array(N), Y = new Float32Array(N), NT = new Uint16Array(N).fill(NONE16);
  X.set(X0.subarray(0, nR)); Y.set(Y0.subarray(0, nR)); NT.set(nt);
  for (let k = 0; k < farXY.length; k++) { X[nR + k] = farXY[k][0] - ox; Y[nR + k] = farXY[k][1] - oy; }
  for (let k = 0, o = nR + farXY.length; k < mxy.length; k++) { X[o + k] = mxy[k][0] - ox; Y[o + k] = mxy[k][1] - oy; NT[o + k] = mt[k]; }
  const EA = Uint32Array.from(ea.view()), EB = Uint32Array.from(eb.view()), EW = Uint16Array.from(ewl.view());
  const EH = Uint8Array.from(ehl.view()), EC = Uint8Array.from(ecl.view());
  // dosah naráží na okraj dat (= státní hranice)?
  const m = 1500 * scaleAt(lat), [x0, y0, x1, y1] = M.extent;
  let clipped = false;
  for (let i = 0; i < nR && !clipped; i++) {
    const x = X[i] + ox, y = Y[i] + oy;
    if (x < x0 + m || x > x1 - m || y < y0 + m || y > y1 - m) clipped = true;
  }
  return { a: { nx: X, ny: Y, nt: NT, ea: EA, eb: EB, ew: EW, eh: EH, ec: EC }, clipped, segments: EA.length, coarse,
           drawOnly: mxy.length };
}

// ---------------------------------------------------------------- MHD
let STOPS_P = null;
async function getStops(acc = ACC) {
  if (STOPS) return STOPS;
  if (!STOPS_P) STOPS_P = loadStops(acc).catch(e => { STOPS_P = null; throw e; });
  const t = performance.now(), S = await STOPS_P;
  if (acc) acc.ms += performance.now() - t;
  return S;
}
async function loadStops(acc) {
  const r = new Reader(await fetchBin(dataUrl("transit/stops.bin.gz"), acc), "TR03");
  const n = r.u32(), nfp = r.u32();
  const ds = (a) => Float64Array.from(a, v => v * 0.1);
  STOPS = {
    n, node: r.arr(Int32Array, n), off: ds(r.arr(Uint16Array, n)),
    slack: Int32Array.from(r.arr(Uint16Array, n)), sx: r.arr(Int32Array, n), sy: r.arr(Int32Array, n),
    fpPtr: r.arr(Uint32Array, n + 1), fpTo: r.arr(Uint32Array, nfp), fpTime: r.arr(Uint16Array, nfp),
  };
  // kombinovaná docházka: uzel sítě kola/auta a čas od něj na nástupiště (zamknout, zaparkovat)
  STOPS.acc = {};
  for (const m of ["bike", "car"]) STOPS.acc[m] = { node: r.arr(Int32Array, n), off: ds(r.arr(Uint16Array, n)) };
  return STOPS;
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
  const patStopPtr = r.arr(Uint32Array, nPat + 1), patStops = r.arr(Uint32Array, patStopPtr[nPat]);
  const patTripPtr = r.arr(Uint32Array, nPat + 1), t0 = r.arr(Int32Array, nTrips);
  const Off = wide ? Uint32Array : Uint16Array;   // dny s dálkovými spoji přes 18 h
  const arrOff = r.arr(Off, nSt), depOff = r.arr(Off, nSt), flags = r.arr(Uint8Array, nSt);
  const patType = fl & 2 ? r.arr(Uint8Array, nPat) : null;   // route_type vzoru (2 = vlak)
  const tripSt = new Uint32Array(nTrips + 1), arr = new Int32Array(nSt), dep = new Int32Array(nSt);
  for (let p = 0; p < nPat; p++) {
    const len = patStopPtr[p + 1] - patStopPtr[p];
    for (let t = patTripPtr[p]; t < patTripPtr[p + 1]; t++) tripSt[t + 1] = tripSt[t] + len;
  }
  for (let t = 0; t < nTrips; t++) for (let s = tripSt[t]; s < tripSt[t + 1]; s++) { arr[s] = t0[t] + arrOff[s]; dep[s] = t0[t] + depOff[s]; }
  // zastávka -> (vzor, pozice)
  const spPtr = new Uint32Array(nStops + 1);
  for (let i = 0; i < patStops.length; i++) spPtr[patStops[i] + 1]++;
  for (let s = 0; s < nStops; s++) spPtr[s + 1] += spPtr[s];
  const spPat = new Uint32Array(patStops.length), spPos = new Uint16Array(patStops.length), fill = spPtr.slice(0, nStops);
  for (let p = 0; p < nPat; p++) for (let i = patStopPtr[p]; i < patStopPtr[p + 1]; i++) {
    const s = patStops[i], j = fill[s]++; spPat[j] = p; spPos[j] = i - patStopPtr[p];
  }
  return { nStops, nPat, patStopPtr, patStops, patTripPtr, tripSt, arr, dep, flags, spPtr, spPat, spPos, patType };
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
             flags: rFlags, spPtr, spPat, spPos, patType: tt.patType };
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

function earliestTrip(tt, p, pos, ready) {   // port izochrony/raptor.py: _earliest_trip
  const lo = tt.patTripPtr[p], hi = tt.patTripPtr[p + 1];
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

// Range RAPTOR – port izochrony/raptor.py: rraptor (popis tam). Odjezdy od posledního
// k prvnímu, štítky kol zůstávají. Vrací rel[i * n + s] = příjezd aspoň jednou jízdou − deps[i]
// (INF32 = nedosaženo, nebo pěšky dřív) a seznam zastávek, které někdy dostaly štítek.
function rraptor(tt, S, deps, budget, accStops, accTimes, R, allow = null) {   // allow[p]: vzor smí (kolo jen vlak)
  const n = tt.nStops, nPat = tt.nPat, K = deps.length;
  const tau = new Int32Array((R + 1) * n).fill(INF32), vtau = new Int32Array((R + 1) * n).fill(INF32);
  const acc = new Int32Array(n).fill(INF32);
  for (let i = 0; i < accStops.length; i++) { const t = Math.round(accTimes[i]); if (t < acc[accStops[i]]) acc[accStops[i]] = t; }
  const out = new Int32Array(K * n).fill(INF32);
  const marked = new Uint8Array(n), newMarked = new Uint8Array(n), fpMarked = new Uint8Array(n), veh = new Int32Array(n);
  const seen = new Uint8Array(n), seenL = new IntList(1 << 12);
  const patFirst = new Int32Array(nPat).fill(INF32), queue = new Int32Array(nPat);
  const { patStopPtr, patStops, tripSt, arr, dep, flags, spPtr, spPat, spPos } = tt;
  const { slack, fpPtr, fpTo, fpTime } = S;
  for (let di = K - 1; di >= 0; di--) {
    const t0 = deps[di], maxTime = t0 + budget;
    for (let i = 0; i < accStops.length; i++) { const s = accStops[i]; if (t0 + acc[s] <= maxTime) marked[s] = 1; }
    for (let k = 1; k <= R; k++) {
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
              veh[s] = a; fpMarked[s] = 1; anyNew = true;
              if (a < tau[rk + s]) {
                for (let j = k; j <= R; j++) if (a < tau[j * n + s]) tau[j * n + s] = a;
                newMarked[s] = 1;
                if (!seen[s]) { seen[s] = 1; seenL.push(s); }
              }
            }
          }
          const tp = k === 1 ? (acc[s] < INF32 ? t0 + acc[s] : INF32) : tau[rp + s];
          if (tp < INF32) {
            const ready = tp + (k > 1 ? slack[s] : 0);
            if (trip < 0 || ready <= dep[tripSt[trip] + pos]) {
              const nt = earliestTrip(tt, p, pos, ready);
              if (nt >= 0 && (trip < 0 || nt < trip)) trip = nt;
            }
          }
        }
      }
      if (!anyNew) break;
      for (let s = 0; s < n; s++) {   // pěší přestupy od příjezdů vozidlem v tomto kole
        if (!fpMarked[s]) continue;
        fpMarked[s] = 0;
        const base = veh[s];
        for (let j = fpPtr[s]; j < fpPtr[s + 1]; j++) {
          const s2 = fpTo[j], t = base + fpTime[j];
          if (t < tau[rk + s2] && t <= maxTime && (acc[s2] === INF32 || t < t0 + acc[s2])) {
            for (let jj = k; jj <= R; jj++) if (t < tau[jj * n + s2]) tau[jj * n + s2] = t;
            marked[s2] = 1;
            if (!seen[s2]) { seen[s2] = 1; seenL.push(s2); }
          }
        }
      }
      for (let s = 0; s < n; s++) if (newMarked[s]) { marked[s] = 1; newMarked[s] = 0; }
    }
    marked.fill(0);
    const rR = R * n, o = di * n;
    for (let i = 0; i < seenL.n; i++) {
      const s = seenL.a[i], a = tau[rR + s];
      if (a <= maxTime && (acc[s] === INF32 || a < t0 + acc[s])) out[o + s] = a - t0;
    }
  }
  return { rel: out, seen: seenL.view().slice(), acc };
}

// k-tý nejmenší z a[o .. o+K) (quickselect na místě; pořadí se rozhází)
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
// nejkratší cesta; uzel se rozvine podle nejmenší složky, která se od posledního
// rozvinutí zlepšila, a při každém zlepšení se zařadí znovu (label-correcting) –
// výsledek je přesně jako K samostatných Dijkstrů, ale halda se projde jen jednou.
// Vrací navštívené uzly; v W.dist nechá zvolený percentil přes odjezdy.
function egressVector(W, sources, K, budget, kk, rev = false) {
  const slotOf = W.slotOf || (W.slotOf = new Int32Array(W.n).fill(-1));
  const nodes = new IntList(1 << 16);
  let cap = 1 << 16, vals = new Float32Array(cap * K).fill(INF), pend = new Float32Array(cap).fill(INF);
  const slot = (u) => {
    let s = slotOf[u];
    if (s >= 0) return s;
    s = nodes.n;
    if (s === cap) {
      const v2 = new Float32Array(cap * 2 * K); v2.set(vals); v2.fill(INF, cap * K); vals = v2;
      const p2 = new Float32Array(cap * 2); p2.set(pend); p2.fill(INF, cap); pend = p2;
      cap *= 2;
    }
    slotOf[u] = s; nodes.push(u);
    return s;
  };
  const H = W.heap;
  H.n = 0;
  for (const [u, vec] of sources) {
    const s = slot(u), b = s * K;
    let mn = INF;
    for (let k = 0; k < K; k++) {
      const x = Math.fround(vec[k]);
      if (x <= budget && x < vals[b + k]) { vals[b + k] = x; if (x < mn) mn = x; }
    }
    if (mn < pend[s]) { pend[s] = mn; H.push(pend[s], s); }
  }
  let T = null;
  while (H.n) {
    const s = H.pop();
    if (H.top !== pend[s]) continue;   // zastaralý záznam: uzel se mezitím rozvinul s menším klíčem
    pend[s] = INF;
    const u = nodes.a[s];
    if (!T || u < T.start || u >= T.start + T.n) {
      T = W.tiles[tileOf(W, u)];
      if (!T) continue;
      if (rev) T = revOf(W, T);
    }
    const li = u - T.start, b = s * K;
    let lo = INF;
    for (let k = 0; k < K; k++) if (vals[b + k] < lo) lo = vals[b + k];
    for (let e = T.eptr[li], e1 = T.eptr[li + 1]; e < e1; e++) {
      const w = T.ws[e];
      if (lo + w > budget) continue;
      const v = T.tgt[e], vs = slot(v), vb = vs * K;   // slot() může zvětšit pole -> číst až po něm
      let mn = INF;
      for (let k = 0; k < K; k++) {
        const nd = Math.fround(vals[b + k] + w);
        if (nd < vals[vb + k] && nd <= budget) { vals[vb + k] = nd; if (nd < mn) mn = nd; }
      }
      if (mn < pend[vs]) { pend[vs] = mn; H.push(pend[vs], vs); }
    }
  }
  const vis = nodes.view().slice(), dist = W.dist;
  for (let i = 0; i < vis.length; i++) {
    const t = kth(vals, i * K, K, kk);
    dist[vis[i]] = t <= budget ? t : INF;
    slotOf[vis[i]] = -1;
  }
  return vis;
}

// port izochrony/transit.py: transit_times (percentil přes odjezdy v okně, po minutě)
// extra[s] = čas na nástupišti zastávky s kolem/autem (kombinovaná docházka), jinak null.
// opt.egress = {M, node, off}: odchod od zastávek po jiné síti (kolo s sebou), opt.noWalkAccess:
// docházka jen z extra, opt.allow: povolené vzory (kolo jen do vlaku). Výchozí bod srcN/srcT je v síti
// odchodu (W, nebo opt.egress.M).
async function transitTimes(W, srcN, srcT, mx, my, lat, depS, budget, windowS, pct, maxRounds, date, say, extra, opt = {}) {
  const S = await getStops(), tt = await getTT(date), sc = scaleAt(lat);
  const E = opt.egress || { M: W, node: S.node, off: S.off };
  // docházka pěšky (dlaždice v dosahu chůze už jsou načtené)
  const rev = !!opt.rev;   // "do bodu": docházka = chůze od zastávek do cíle, odchod = chůze k zastávkám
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
  const tB = performance.now();
  // odchod: načíst dlaždice v dosahu (chůze, nebo kola) od dosažených zastávek
  const need = new Set(), v = E.M.vmax, pad = 200, n = tt.nStops;
  for (const s of seen) {
    let best = INF;
    for (let k = 0; k < K; k++) if (rel[k * n + s] < best) best = rel[k * n + s];
    if (best <= budget && E.node[s] >= 0) for (const ti of tilesNear(E.M, S.sx[s], S.sy[s], ((budget - best) * v + pad) * sc)) need.add(ti);
  }
  say(`Načítám ${E.M === W ? "pěší síť" : "síť pro kolo"} v okolí ${need.size} dlaždic…`);
  await ensureTiles(E.M, [...need]);
  const tC = performance.now();
  // zdroje odchodu: výchozí bod (stejně pro všechny odjezdy) a zastávky (čas po odjezdech)
  const sources = [];
  for (let i = 0; i < srcN.length; i++) sources.push([srcN[i], new Float32Array(K).fill(srcT[i])]);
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
  const kk = Math.max(Math.ceil(pct / 100 * K) - 1, 0);
  const visited = egressVector(E.M, sources, K, budget, kk, rev);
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
  return { visited, meta: { departures: deps.map(fmt), arrive: rev, n_departures: K, step_min: K > 1 ? (deps[1] - deps[0]) / 60 : 0,
           access_stops: acc.length, stops_reached: reachedStops, egress_sources: sources.length,
           ms_raptor: Math.round(tB - tA), ms_egress: Math.round(tD - tC) } };
}

// ---------------------------------------------------------------- hlavní výpočet
// Dlaždice, kam se z hranice načtené oblasti ještě dá stihnout dojet. Hranice = úseky
// z dosažených uzlů do nenačtených dlaždic (souřadnice cíle jsou v tabulce cílů mimo
// dlaždici). Dolní mez času do dlaždice = čas na konci úseku + vzdálenost k obálce / vmax.
// Na nejkratší cestě k libovolnému nenačtenému uzlu je první výstup z načtené oblasti
// spočítaný přesně (celá předchozí cesta je načtená), takže dokud se něco přidává,
// výsledek není hotový – a když se nic nepřidá, je přesný. S jádrem (useCore) stačí, když je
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
const FIRST_WAVE_V = { car: 16, bike: 5.1, walk: 1.4 };   // m/s (kolo a chůze: rovina; vmax platí z kopce)
const MAX_DETAIL_TILES = 48;   // detail najednou pro výřez mapy

// Dosah jedním způsobem po síti M (časy zůstanou v M.dist). Dlaždice se načítají ve vlnách,
// dokud z hranice načtené oblasti ještě jde něco stihnout (frontierTiles – výsledek je přesný).
// Síť s jádrem (useCore): detail jen u výchozího bodu a pro dosažené dlaždice ve výřezu mapy
// (view = {x0, y0, x1, y1, z} v EPSG:3857, od zoomu coreCfg.detail_zoom; "all" = všude), jinde jádro.
async function reach(M, mx, my, lat, budget, say, onFirstWave, view = null, useCore = true, rev = false) {
  const sc = scaleAt(lat), pad = META.params.snap_max_m + 200, core = useCore && !!M.core;
  const v1 = Math.min(M.vmax, FIRST_WAVE_V[M.mode] || M.vmax), r1 = (budget * v1 + pad) * sc;
  let nTiles = core ? await ensureTiles(M, tilesNear(M, mx, my, pad * sc)) + await ensureCore(M, tilesNear(M, mx, my, r1))
                    : await ensureTiles(M, tilesNear(M, mx, my, r1));
  const [srcN, srcT] = originSources(M, mx, my, lat);
  let visited, tRoute = 0, waves = 1;
  for (;;) {
    const tr = performance.now();
    visited = dijkstra(M, srcN, srcT, budget, core, rev);
    const more = frontierTiles(M, visited, budget, sc, core, rev);
    tRoute += performance.now() - tr;
    if (!more.length) break;
    if (onFirstWave && waves === 1) onFirstWave(visited);   // okolí ukázat hned, zbytek dotáhnout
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

async function compute(q, say, onPartial) {
  const t0 = performance.now();
  ACC = { ms: 0, bytes: 0 };
  const acc = ACC;
  await loadMeta();
  const graphMode = q.mode === "transit" ? "walk" : q.mode;
  const rev = !!q.arrive;   // "do bodu": časy z každého místa do bodu (u MHD s příjezdem do q.depS)
  const access = q.mode === "transit" && ACCESS_LABEL[q.access] && !rev ? q.access : null;
  const M = await getMode(graphMode);
  const budget = Math.round(q.minutes * 60), [mx, my] = toMerc(q.lon, q.lat), sc = scaleAt(q.lat);
  const meta = { mode: q.mode, origin: [q.lon, q.lat], minutes: q.minutes, waves: 1 };
  if (access) meta.access = access;
  if (rev) meta.arrive = true;
  let visited, tRoute = 0, nTiles = 0, direct = null, core = false, G = M;
  if (q.mode === "transit" && q.access === "bike_train" && !rev) {
    // kolo s sebou: kolem k nádraží, jen vlaky (s kolem i přestupy), od vlaku dál kolem. Odchod po síti
    // kola zahrnuje i jízdu kolem rovnou z výchozího bodu (stejný zdroj pro všechny odjezdy).
    meta.access = "bike_train";
    const B = await getMode("bike");
    say("Počítám dosah kolem…");
    const r = await reach(B, mx, my, q.lat, budget, say, null, null, false);
    nTiles += r.nTiles; tRoute += r.tRoute;
    const S = await getStops(), node = S.acc.bike.node, off = S.acc.bike.off;
    const extra = new Float64Array(S.n).fill(INF);
    for (let s = 0; s < S.n; s++) { const u = node[s]; if (u >= 0 && B.dist[u] <= budget) extra[s] = B.dist[u] + off[s]; }
    resetDist(B, r.visited);
    const tt = await getTT(q.date);
    const allow = tt.patType ? Uint8Array.from(tt.patType, t => (t === RAIL ? 1 : 0)) : null;
    const tr = performance.now();
    const res = await transitTimes(B, r.srcN, r.srcT, mx, my, q.lat, q.depS, budget, q.windowS, q.percentile,
                                   q.rounds || 5, q.date, say, extra, { noWalkAccess: true, egress: { M: B, node, off }, allow });
    visited = res.visited; Object.assign(meta, res.meta);
    tRoute += performance.now() - tr;
    G = B;
  } else if (q.mode === "transit") {
    let extra = null;
    if (access) {
      // kolem/autem: přímý dosah (kreslí se taky) a z něj docházka k zastávkám (B+R, P+R);
      // bez jádra – zastávky leží i na vedlejších ulicích a potřebují přesný čas
      say(`Počítám dosah ${ACCESS_LABEL[access]}…`);
      const A = await getMode(access);
      try {
        const r = await reach(A, mx, my, q.lat, budget, say, null, null, false);
        nTiles += r.nTiles; tRoute += r.tRoute;
        direct = { A, visited: r.visited };
        const S = await getStops(), node = S.acc[access].node, off = S.acc[access].off;
        extra = new Float64Array(S.n).fill(INF);
        let n = 0;
        for (let s = 0; s < S.n; s++) {
          const u = node[s];
          if (u >= 0 && A.dist[u] <= budget) { extra[s] = A.dist[u] + off[s]; n++; }
        }
        meta.access_stops_vehicle = n;
      } catch (e) {   // výchozí bod daleko od silnice: jen pěšky
        meta.access_error = String(e && e.message || e);
      }
    }
    say("Načítám síť…");
    const v1 = Math.min(M.vmax, FIRST_WAVE_V.walk), pad = META.params.snap_max_m + 200;
    nTiles += await ensureTiles(M, tilesNear(M, mx, my, (budget * v1 + pad) * sc));
    const [srcN, srcT] = originSources(M, mx, my, q.lat);
    const tr = performance.now();
    const r = await transitTimes(M, srcN, srcT, mx, my, q.lat, q.depS, budget, q.windowS, q.percentile,
                                 q.rounds || 5, q.date, say, extra, { rev });
    visited = r.visited; Object.assign(meta, r.meta);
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
    parts = [{ net: access, nodes: rd.a.nx.length }, ...parts];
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

const transfer = (r) => [r.a.nx.buffer, r.a.ny.buffer, r.a.nt.buffer, r.a.ea.buffer, r.a.eb.buffer, r.a.ew.buffer,
                         r.a.eh.buffer, r.a.ec.buffer];

self.onmessage = async (ev) => {
  const d = ev.data;
  if (d.cmd === "prefetch") {  // na pozadí: jízdní řád dne, zastávky, index pěší sítě
    try {
      await loadMeta();
      if (d.what === "transit" && META.transit) {
        await Promise.all([getStops(null), getTT(d.date || META.transit.dates[0], null), getMode("walk", null)]);
      }
    } catch (e) { /* předčtení je jen optimalizace */ }
    return;
  }
  const { id, q, chan } = d;
  latestOf.set(chan, id);
  queue = queue.then(async () => {
    if (latestOf.get(chan) !== id) { self.postMessage({ id, error: "superseded" }); return; }
    const say = (text) => self.postMessage({ id, progress: text });
    const partial = (r) => self.postMessage({ id, partial: r }, transfer(r));
    try {
      const r = await compute(q, say, partial);
      self.postMessage({ id, result: r }, transfer(r));
    } catch (e) {
      self.postMessage({ id, error: String(e && e.message || e) });
    }
  });
};
// Výpočty se řadí za sebe: sdílejí pole časů v sítích (M.dist), která mezi čekáním na data
// můžou držet rozpracovaný výsledek. Novější dotaz téhož kanálu (vrstvy) starší přeskočí.
let queue = Promise.resolve();
const latestOf = new Map();
