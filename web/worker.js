/* Izochrony ČR – výpočet v prohlížeči (Web Worker).
 *
 * Data připravuje izochrony/export.py:
 *   data/meta.json, data/<mode>/index.json + t<i>.bin.gz (IT01), data/transit/stops.bin.gz (TR02),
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

let bytesLoaded = 0, loadMs = 0;   // stažená data a čas čekání na ně (za jeden výpočet)
let VER = "";                       // verze dat (meta.built): součást URL -> neměnné soubory
const dataUrl = (path) => `data/${path}` + (VER ? `?v=${encodeURIComponent(VER)}` : "");
async function loadMeta() {
  if (!META) { META = await (await fetch("data/meta.json", { cache: "no-cache" })).json(); VER = META.built; }
  return META;
}
async function fetchBin(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`Nelze načíst ${url} (${r.status})`);
  let buf = await r.arrayBuffer();
  bytesLoaded += buf.byteLength;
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
async function getMode(mode) {
  if (MODES[mode]) return MODES[mode];
  const idx = await (await fetch(dataUrl(`${mode}/index.json`))).json();
  const nt = idx.tiles.length, starts = new Int32Array(nt);
  for (let i = 0; i < nt; i++) starts[i] = idx.tiles[i][0];
  const M = { mode, n: idx.n, vmax: idx.vmax, index: idx.tiles, starts, tiles: new Array(nt), pending: new Map(),
              dist: new Float32Array(idx.n).fill(INF), heap: new Heap() };
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const t of idx.tiles) { x0 = Math.min(x0, t[2]); y0 = Math.min(y0, t[3]); x1 = Math.max(x1, t[4]); y1 = Math.max(y1, t[5]); }
  M.extent = [x0, y0, x1, y1];
  MODES[mode] = M;
  return M;
}

function parseTile(buf, start) {
  const r = new Reader(buf, "IT01");
  const n = r.u32(), E = r.u32(), nExt = r.u32(), flags = r.u32();
  const x = r.arr(Int32Array, n), y = r.arr(Int32Array, n), deg = r.arr(Uint8Array, n);
  const dt = r.arr(Int32Array, E), w = r.arr(Uint16Array, E);
  const extE = r.arr(Uint32Array, nExt), ex = r.arr(Int32Array, nExt), ey = r.arr(Int32Array, nExt);
  const snap = flags & 1 ? r.arr(Uint8Array, n) : null;
  const eptr = new Uint32Array(n + 1), tgt = new Int32Array(E), ws = new Float32Array(E);
  for (let i = 0, e = 0; i < n; i++) {
    eptr[i + 1] = eptr[i] + deg[i];
    for (let k = 0; k < deg[i]; k++, e++) { tgt[e] = start + i + dt[e]; ws[e] = w[e] * 0.1; }
  }
  const extSlot = new Int32Array(E).fill(-1);
  for (let k = 0; k < nExt; k++) extSlot[extE[k]] = k;
  return { start, n, x, y, eptr, tgt, ws, ex, ey, extSlot, snap };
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

async function ensureTiles(M, ids) {
  const need = ids.filter(i => !M.tiles[i]);
  let next = 0;
  const one = async () => {
    while (next < need.length) {
      const i = need[next++];
      if (M.tiles[i]) continue;
      let p = M.pending.get(i);
      if (!p) {
        p = fetchBin(dataUrl(`${M.mode}/t${i}.bin.gz`)).then(buf => { M.tiles[i] = parseTile(buf, M.index[i][0]); M.pending.delete(i); });
        M.pending.set(i, p);
      }
      await p;
    }
  };
  const t = performance.now();
  await Promise.all(Array.from({ length: Math.min(12, need.length) }, one));
  if (need.length) loadMs += performance.now() - t;
  return need.length;
}

// omezený multi-source Dijkstra; časy zůstanou v M.dist (vrací navštívené uzly).
// M.dist je float32: do haldy se musí dávat už zaokrouhlený čas (Math.fround), jinak
// by uzel, jehož čas se uložením zaokrouhlil dolů, vypadal po vyjmutí jako zastaralý
// a nikdy by se nerozvinul.
function dijkstra(M, srcNodes, srcTimes, limit) {
  const dist = M.dist, H = M.heap, vis = new IntList();
  H.n = 0;
  for (let i = 0; i < srcNodes.length; i++) {
    const s = srcNodes[i], t = Math.fround(srcTimes[i]);
    if (t <= limit && t < dist[s]) { if (dist[s] === INF) vis.push(s); dist[s] = t; H.push(t, s); }
  }
  let T = null;
  while (H.n) {
    const u = H.pop(), d = H.top;
    if (d > dist[u]) continue;
    if (!T || u < T.start || u >= T.start + T.n) { T = M.tiles[tileOf(M, u)]; if (!T) continue; }
    const li = u - T.start;
    for (let e = T.eptr[li], e1 = T.eptr[li + 1]; e < e1; e++) {
      const v = T.tgt[e], nd = Math.fround(d + T.ws[e]);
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
function buildResult(M, visited, budget, ox, oy, lat) {
  const dist = M.dist, slotOf = M.slotOf || (M.slotOf = new Int32Array(M.n).fill(-1));
  const sorted = Int32Array.from(visited).sort();
  // dosažené uzly v načtených dlaždicích (podle meze rychlosti tam leží všechny dosažené)
  const reached = new Int32Array(sorted.length), X0 = new Float32Array(sorted.length), Y0 = new Float32Array(sorted.length);
  const tiles = [];   // dlaždice každého dosaženého uzlu (seřazené uzly jdou po dlaždicích)
  let nR = 0, T = null;
  for (let i = 0; i < sorted.length; i++) {
    const u = sorted[i];
    if (!(dist[u] <= budget)) continue;
    if (!T || u >= T.start + T.n || u < T.start) T = M.tiles[tileOf(M, u)];
    if (!T) continue;
    slotOf[u] = nR; reached[nR] = u; tiles[nR] = T;
    X0[nR] = T.x[u - T.start] - ox; Y0[nR] = T.y[u - T.start] - oy; nR++;
  }
  const ea = new IntList(nR * 2), eb = new IntList(nR * 2), ewl = new IntList(256);
  const farIdx = new Map(), farXY = [];
  const nt = new Uint16Array(nR);
  for (let i = 0; i < nR; i++) {
    const u = reached[i], T = tiles[i], li = u - T.start, tu = dist[u];
    nt[i] = Math.ceil(tu);
    for (let e = T.eptr[li]; e < T.eptr[li + 1]; e++) {
      const v = T.tgt[e], tv = dist[v], pv = tv <= budget ? slotOf[v] : -1;
      if (pv >= 0 && !(tu < tv || (tu === tv && u < v))) {
        // dřív dosažený je v: úsek vydá v, pokud má opačnou hranu v -> u (jinak jednosměrka)
        const V = tiles[pv], lv = v - V.start;
        let rev = false;
        for (let k = V.eptr[lv]; k < V.eptr[lv + 1]; k++) if (V.tgt[k] === u) { rev = true; break; }
        if (rev) continue;
      }
      ea.push(i);
      if (pv >= 0) { eb.push(pv); continue; }
      // vzdálený konec částečně dosaženého úseku (souřadnice z dlaždice, nebo z tabulky
      // cílů mimo dlaždici – sousední dlaždice nemusí být načtená)
      let j = farIdx.get(v);
      if (j === undefined) {
        const xy = T.extSlot[e] >= 0 ? [T.ex[T.extSlot[e]], T.ey[T.extSlot[e]]] : [T.x[v - T.start], T.y[v - T.start]];
        j = nR + farXY.length; farIdx.set(v, j); farXY.push(xy);
      }
      eb.push(j);
      ewl.push(Math.min(NONE16 - 1, Math.max(1, Math.ceil(T.ws[e]))));
    }
  }
  for (let i = 0; i < nR; i++) slotOf[reached[i]] = -1;
  const N = nR + farXY.length;
  const X = new Float32Array(N), Y = new Float32Array(N), NT = new Uint16Array(N).fill(NONE16);
  X.set(X0.subarray(0, nR)); Y.set(Y0.subarray(0, nR)); NT.set(nt);
  for (let k = 0; k < farXY.length; k++) { X[nR + k] = farXY[k][0] - ox; Y[nR + k] = farXY[k][1] - oy; }
  // čas hrany jen u úseků do nedosaženého uzlu, v pořadí úseků
  const EA = Uint32Array.from(ea.view()), EB = Uint32Array.from(eb.view()), EW = new Uint16Array(EA.length);
  for (let e = 0, p = 0; e < EB.length; e++) if (EB[e] >= nR) EW[e] = ewl.a[p++];
  // dosah naráží na okraj dat (= státní hranice)?
  const m = 1500 * scaleAt(lat), [x0, y0, x1, y1] = M.extent;
  let clipped = false;
  for (let i = 0; i < nR && !clipped; i++) {
    const x = X[i] + ox, y = Y[i] + oy;
    if (x < x0 + m || x > x1 - m || y < y0 + m || y > y1 - m) clipped = true;
  }
  return { a: { nx: X, ny: Y, nt: NT, ea: EA, eb: EB, ew: EW }, clipped, segments: EA.length };
}

// ---------------------------------------------------------------- MHD
async function getStops() {
  if (STOPS) return STOPS;
  const t = performance.now();
  const r = new Reader(await fetchBin(dataUrl("transit/stops.bin.gz")), "TR02");
  loadMs += performance.now() - t;
  const n = r.u32(), nfp = r.u32();
  STOPS = {
    n, node: r.arr(Int32Array, n), off: Float64Array.from(r.arr(Uint16Array, n), v => v * 0.1),
    slack: Int32Array.from(r.arr(Uint16Array, n)), sx: r.arr(Int32Array, n), sy: r.arr(Int32Array, n),
    fpPtr: r.arr(Uint32Array, n + 1), fpTo: r.arr(Uint32Array, nfp), fpTime: r.arr(Uint16Array, nfp),
  };
  return STOPS;
}

async function getTT(date) {
  if (TT.has(date)) return TT.get(date);
  const tl = performance.now();
  const r = new Reader(await fetchBin(dataUrl(`transit/tt-${date.replaceAll("-", "")}.bin.gz`)), "TT03");
  const nStops = r.u32(), nPat = r.u32(), nTrips = r.u32(), nSt = r.u32(), wide = r.u32();
  loadMs += performance.now() - tl;
  const patStopPtr = r.arr(Uint32Array, nPat + 1), patStops = r.arr(Uint32Array, patStopPtr[nPat]);
  const patTripPtr = r.arr(Uint32Array, nPat + 1), t0 = r.arr(Int32Array, nTrips);
  const Off = wide ? Uint32Array : Uint16Array;   // dny s dálkovými spoji přes 18 h
  const arrOff = r.arr(Off, nSt), depOff = r.arr(Off, nSt), flags = r.arr(Uint8Array, nSt);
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
  const tt = { nStops, nPat, patStopPtr, patStops, patTripPtr, tripSt, arr, dep, flags, spPtr, spPat, spPos };
  TT.set(date, tt);
  if (TT.size > 3) TT.delete(TT.keys().next().value);
  return tt;
}

function earliestTrip(tt, p, pos, ready) {   // port izochrony/raptor.py: _earliest_trip
  const lo = tt.patTripPtr[p], hi = tt.patTripPtr[p + 1];
  let a = lo, b = hi;
  while (a < b) { const mid = (a + b) >> 1; if (tt.dep[tt.tripSt[mid] + pos] < ready) a = mid + 1; else b = mid; }
  for (let t = a; t < hi; t++) if (tt.flags[tt.tripSt[t] + pos] & 1) return t;
  return -1;
}

// port izochrony/raptor.py: raptor – vrací nejlepší příjezdy a počet jízd
function raptor(tt, S, t0, maxTime, accStops, accTimes, maxRounds) {
  const n = tt.nStops, nPat = tt.nPat;
  let tauPrev = new Int32Array(n).fill(INF32);
  const tauStar = new Int32Array(n).fill(INF32), rounds = new Int8Array(n).fill(-1);
  let marked = new Uint8Array(n);
  const newMarked = new Uint8Array(n);
  for (let i = 0; i < accStops.length; i++) {
    const s = accStops[i], t = t0 + Math.round(accTimes[i]);
    if (t < tauPrev[s] && t <= maxTime) { tauPrev[s] = t; tauStar[s] = t; rounds[s] = 0; marked[s] = 1; }
  }
  const patFirst = new Int32Array(nPat).fill(INF32), queue = new Int32Array(nPat);
  for (let k = 1; k <= maxRounds; k++) {
    let nq = 0;
    for (let s = 0; s < n; s++) {
      if (!marked[s]) continue;
      marked[s] = 0;
      for (let j = tt.spPtr[s]; j < tt.spPtr[s + 1]; j++) {
        const p = tt.spPat[j], pos = tt.spPos[j];
        if (patFirst[p] === INF32) { queue[nq++] = p; patFirst[p] = pos; } else if (pos < patFirst[p]) patFirst[p] = pos;
      }
    }
    if (!nq) break;
    const tauCur = tauPrev.slice();
    let anyNew = false;
    for (let q = 0; q < nq; q++) {
      const p = queue[q], start = patFirst[p];
      patFirst[p] = INF32;
      const ps0 = tt.patStopPtr[p], len = tt.patStopPtr[p + 1] - ps0;
      let trip = -1;
      for (let pos = start; pos < len; pos++) {
        const s = tt.patStops[ps0 + pos];
        if (trip >= 0) {
          const idx = tt.tripSt[trip] + pos, a = tt.arr[idx];
          if ((tt.flags[idx] & 2) && a < tauStar[s] && a <= maxTime) {
            tauCur[s] = a; tauStar[s] = a; rounds[s] = k; newMarked[s] = 1; anyNew = true;
          }
        }
        const tp = tauPrev[s];
        if (tp < INF32) {
          const ready = tp + (k > 1 ? S.slack[s] : 0);
          if (trip < 0 || ready <= tt.dep[tt.tripSt[trip] + pos]) {
            const nt = earliestTrip(tt, p, pos, ready);
            if (nt >= 0 && (trip < 0 || nt < trip)) trip = nt;
          }
        }
      }
    }
    if (!anyNew) break;
    for (let s = 0; s < n; s++) {   // pěší přestupy ze zastávek dosažených vozidlem
      if (!newMarked[s]) continue;
      const base = tauCur[s];
      for (let j = S.fpPtr[s]; j < S.fpPtr[s + 1]; j++) {
        const s2 = S.fpTo[j], t = base + S.fpTime[j];
        if (t < tauStar[s2] && t <= maxTime) { tauCur[s2] = t; tauStar[s2] = t; rounds[s2] = k; marked[s2] = 1; }
      }
    }
    for (let s = 0; s < n; s++) if (newMarked[s]) { marked[s] = 1; newMarked[s] = 0; }
    tauPrev = tauCur;
  }
  return [tauStar, rounds];
}

// ---------------------------------------------------------------- pomocné workery (paralelní vzorky MHD)
let POOL = null, jobSeq = 0;
function pool() {
  if (POOL) return POOL;
  POOL = [];
  const n = Math.min(4, Math.max(0, ((self.navigator && navigator.hardwareConcurrency) || 2) - 1));
  if (typeof Worker === "undefined" || self.IS_HELPER) return POOL;
  for (let i = 0; i < n; i++) {
    try {
      const w = new Worker("worker.js");
      w.jobs = new Map();
      w.onmessage = (ev) => {
        const { jid, vis, ts, error } = ev.data, j = w.jobs.get(jid);
        w.jobs.delete(jid);
        error ? j.reject(new Error(error)) : j.resolve([vis, ts]);
      };
      w.postMessage({ cmd: "helper" });
      POOL.push(w);
    } catch (e) { break; }
  }
  return POOL;
}
function egressRemote(w, tiles, src, t, limit) {
  const jid = ++jobSeq;
  return new Promise((resolve, reject) => {
    w.jobs.set(jid, { resolve, reject });
    w.postMessage({ cmd: "egress", jid, ver: VER, tiles, src, t, limit }, [src.buffer, t.buffer]);
  });
}

// port izochrony/transit.py: transit_times (percentil přes vzorky odjezdů)
async function transitTimes(W, srcN, srcT, mx, my, lat, depS, budget, samples, windowS, pct, maxRounds, date, say) {
  const S = await getStops(), tt = await getTT(date), sc = scaleAt(lat);
  // docházka pěšky (dlaždice v dosahu chůze už jsou načtené)
  const walkVis = dijkstra(W, srcN, srcT, budget);
  const acc = [], accT = [];
  for (let s = 0; s < S.n; s++) {
    const u = S.node[s]; if (u < 0) continue;
    const t = W.dist[u] + S.off[s];
    if (t <= budget) { acc.push(s); accT.push(t); }
  }
  resetDist(W, walkVis);
  const deps = samples > 1 ? Array.from({ length: samples }, (_, i) => depS + Math.round(i * windowS / samples)) : [depS];
  const tA = performance.now();
  const runs = deps.map(t0 => raptor(tt, S, t0, t0 + budget, acc, accT, maxRounds));
  const tB = performance.now();
  // pěší odchod: načíst dlaždice v dosahu chůze od dosažených zastávek
  const need = new Set(), v = W.vmax, pad = 200;
  for (let s = 0; s < S.n; s++) {
    let best = INF;
    for (let k = 0; k < runs.length; k++) {
      const [tau, rd] = runs[k]; if (rd[s] > 0 && tau[s] < INF32) best = Math.min(best, tau[s] - deps[k]);
    }
    if (best <= budget && S.node[s] >= 0) for (const ti of tilesNear(W, S.sx[s], S.sy[s], ((budget - best) * v + pad) * sc)) need.add(ti);
  }
  say(`Načítám pěší síť v okolí ${need.size} dlaždic…`);
  await ensureTiles(W, [...need]);
  // zdroje odchodu pro každý vzorek: dosažené zastávky (+ výchozí bod pěšky)
  const jobs = runs.map(([tau, rd], k) => {
    const en = Array.from(srcN), et = Array.from(srcT);
    for (let s = 0; s < S.n; s++) if (rd[s] > 0 && tau[s] < INF32 && S.node[s] >= 0) { en.push(S.node[s]); et.push(tau[s] - deps[k] + S.off[s]); }
    return [Int32Array.from(en), Float64Array.from(et)];
  });
  // vzorky běží paralelně v pomocných workerech (každý má svou kopii dlaždic),
  // jeden vzorek počítá tento worker sám; bez podpory vnořených workerů sekvenčně
  const P = pool(), tileIds = [...need, ...tilesNear(W, mx, my, (budget * v + META.params.snap_max_m + pad) * sc)];
  const per = new Array(jobs.length);
  const remote = [];
  for (let k = 0; k < jobs.length; k++) {
    const h = P.length ? k % (P.length + 1) : 0;
    if (h > 0) remote.push(egressRemote(P[h - 1], tileIds, jobs[k][0], jobs[k][1], budget).then(r => { per[k] = r; }));
  }
  for (let k = 0; k < jobs.length; k++) {
    if (P.length && k % (P.length + 1) !== 0) continue;
    const vis = dijkstra(W, jobs[k][0], jobs[k][1], budget);
    per[k] = [vis, Float32Array.from(vis, u => W.dist[u])];
    resetDist(W, vis);
  }
  await Promise.all(remote);
  const tC = performance.now();
  // sjednocení uzlů a percentil přes vzorky: slot uzlu přes pomocné pole velikosti grafu
  const K = per.length, slotOf = W.slotOf || (W.slotOf = new Int32Array(W.n).fill(-1));
  const uniqL = new IntList(1 << 16);
  for (const u of walkVis) if (slotOf[u] < 0) { slotOf[u] = uniqL.n; uniqL.push(u); }
  for (const [vis] of per) for (let i = 0; i < vis.length; i++) { const u = vis[i]; if (slotOf[u] < 0) { slotOf[u] = uniqL.n; uniqL.push(u); } }
  const uniq = uniqL.view(), U = uniq.length, vals = new Float32Array(U * K).fill(INF);
  for (let k = 0; k < K; k++) { const [vis, ts] = per[k]; for (let i = 0; i < vis.length; i++) vals[slotOf[vis[i]] * K + k] = ts[i]; }
  const kk = Math.max(Math.ceil(pct / 100 * K) - 1, 0);
  for (let i = 0; i < U; i++) {
    const o = i * K;   // vložení řazením – K je malé (≤ 30)
    for (let a = o + 1; a < o + K; a++) { const x = vals[a]; let b = a - 1; while (b >= o && vals[b] > x) { vals[b + 1] = vals[b]; b--; } vals[b + 1] = x; }
    W.dist[uniq[i]] = vals[o + kk];
    slotOf[uniq[i]] = -1;
  }
  const tD = performance.now();
  let reachedStops = 0;
  for (let s = 0; s < S.n; s++) {
    const ts = runs.map(([tau], k) => (tau[s] < INF32 ? tau[s] - deps[k] : INF)).sort((a, b) => a - b);
    if (ts[kk] <= budget) reachedStops++;
  }
  const fmt = (d) => `${String(Math.floor(d / 3600) % 24).padStart(2, "0")}:${String(Math.floor(d % 3600 / 60)).padStart(2, "0")}`;
  return { visited: Int32Array.from(uniq), meta: { departures: deps.map(fmt), access_stops: acc.length, stops_reached: reachedStops,
           ms_raptor: Math.round(tB - tA), ms_egress: Math.round(tC - tB), ms_pct: Math.round(tD - tC) } };
}

// ---------------------------------------------------------------- hlavní výpočet
// Dlaždice, kam se z hranice načtené oblasti ještě dá stihnout dojet. Hranice = úseky
// z dosažených uzlů do nenačtených dlaždic (souřadnice cíle jsou v tabulce cílů mimo
// dlaždici). Dolní mez času do dlaždice = čas na konci úseku + vzdálenost k obálce / vmax.
// Na nejkratší cestě k libovolnému nenačtenému uzlu je první výstup z načtené oblasti
// spočítaný přesně (celá předchozí cesta je načtená), takže dokud se něco přidává,
// výsledek není hotový – a když se nic nepřidá, je přesný.
function frontierTiles(M, visited, budget, sc) {
  const dist = M.dist, fx = [], fy = [], ft = [];
  let T = null;
  for (let i = 0; i < visited.length; i++) {
    const u = visited[i], du = dist[u];
    if (!(du <= budget)) continue;
    if (!T || u < T.start || u >= T.start + T.n) T = M.tiles[tileOf(M, u)];
    if (!T) continue;
    const li = u - T.start;
    for (let e = T.eptr[li]; e < T.eptr[li + 1]; e++) {
      const k = T.extSlot[e];
      if (k < 0) continue;
      const tv = du + T.ws[e];
      if (tv > budget || M.tiles[tileOf(M, T.tgt[e])]) continue;
      fx.push(T.ex[k]); fy.push(T.ey[k]); ft.push(tv);
    }
  }
  const out = [];
  if (!fx.length) return out;
  const inv = 1 / (sc * M.vmax);
  for (let i = 0; i < M.index.length; i++) {
    if (M.tiles[i]) continue;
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

async function compute(q, say, onPartial) {
  const t0 = performance.now();
  bytesLoaded = 0; loadMs = 0;
  await loadMeta();
  const graphMode = q.mode === "transit" ? "walk" : q.mode;
  const M = await getMode(graphMode);
  const budget = Math.round(q.minutes * 60), [mx, my] = toMerc(q.lon, q.lat), sc = scaleAt(q.lat);
  const pad = META.params.snap_max_m + 200;
  const v1 = Math.min(M.vmax, FIRST_WAVE_V[graphMode] || M.vmax);
  say("Načítám síť…");
  let nTiles = await ensureTiles(M, tilesNear(M, mx, my, (budget * v1 + pad) * sc));
  const [srcN, srcT] = originSources(M, mx, my, q.lat);
  const meta = { mode: q.mode, origin: [q.lon, q.lat], minutes: q.minutes, waves: 1 };
  let visited, tRoute = 0;
  if (q.mode === "transit") {
    const tr = performance.now();
    const r = await transitTimes(M, srcN, srcT, mx, my, q.lat, q.depS, budget, q.samples, q.windowS, q.percentile,
                                 q.rounds || 5, q.date, say);
    visited = r.visited; Object.assign(meta, r.meta);
    tRoute = performance.now() - tr;
  } else {
    for (;;) {
      const tr = performance.now();
      visited = dijkstra(M, srcN, srcT, budget);
      const more = frontierTiles(M, visited, budget, sc);
      tRoute += performance.now() - tr;
      if (!more.length) break;
      if (onPartial && meta.waves === 1) {   // okolí ukázat hned, zbytek dotáhnout
        const pr = buildResult(M, visited, budget, mx, my, q.lat);
        onPartial({ origin: [mx, my], budget, meta: { ...meta, partial: true, segments: pr.segments }, a: pr.a });
      }
      resetDist(M, visited);
      say("Načítám další dosažitelné okolí…");
      nTiles += await ensureTiles(M, more);
      meta.waves++;
    }
  }
  if (q.probes) meta.probes = probesOf(M, q);
  const tb = performance.now();
  const res = buildResult(M, visited, budget, mx, my, q.lat);
  resetDist(M, visited);
  const t1 = performance.now();
  Object.assign(meta, {
    clipped: res.clipped, segments: res.segments, ms_total: Math.round(t1 - t0), ms_load: Math.round(loadMs),
    ms_compute: Math.round(t1 - t0 - loadMs), ms_routing: Math.round(tRoute), ms_build: Math.round(t1 - tb),
    kb_loaded: Math.round(bytesLoaded / 1024), tiles_loaded: nTiles,
  });
  return { origin: [mx, my], budget, meta, a: res.a };
}

const transfer = (r) => [r.a.nx.buffer, r.a.ny.buffer, r.a.nt.buffer, r.a.ea.buffer, r.a.eb.buffer, r.a.ew.buffer];

self.onmessage = async (ev) => {
  const d = ev.data;
  if (d.cmd === "helper") { self.IS_HELPER = true; return; }
  if (d.cmd === "egress") {   // pomocný worker: jeden Dijkstra odchodu od zastávek
    try {
      VER = d.ver || VER;
      const W = await getMode("walk");
      await ensureTiles(W, d.tiles);
      const vis = dijkstra(W, d.src, d.t, d.limit), ts = Float32Array.from(vis, u => W.dist[u]);
      resetDist(W, vis);
      self.postMessage({ jid: d.jid, vis, ts }, [vis.buffer, ts.buffer]);
    } catch (e) {
      self.postMessage({ jid: d.jid, error: String(e && e.message || e) });
    }
    return;
  }
  if (d.cmd === "warm") {      // pomocný worker: předem načíst index pěší sítě
    VER = d.ver || VER;
    getMode("walk").catch(() => {});
    return;
  }
  if (d.cmd === "prefetch") {  // na pozadí: jízdní řád dne, zastávky, pomocné workery
    try {
      await loadMeta();
      if (d.what === "transit" && META.transit) {
        const P = pool();
        for (const w of P) w.postMessage({ cmd: "warm", ver: VER });
        await Promise.all([getStops(), getTT(d.date || META.transit.dates[0]), getMode("walk")]);
      }
    } catch (e) { /* předčtení je jen optimalizace */ }
    return;
  }
  const { id, q } = d;
  const say = (text) => self.postMessage({ id, progress: text });
  const partial = (r) => self.postMessage({ id, partial: r }, transfer(r));
  try {
    const r = await compute(q, say, partial);
    self.postMessage({ id, result: r }, transfer(r));
  } catch (e) {
    self.postMessage({ id, error: String(e && e.message || e) });
  }
};
