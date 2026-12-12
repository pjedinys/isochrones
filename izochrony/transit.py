"""MHD: napojení zastávek na pěší síť, pěší přestupy a výpočet časů v uzlech.

Docházka i odchod od zastávky se počítají po pěší síti (ne vzdušnou čarou).
Pro okno odjezdů se počítá každá minuta (range RAPTOR, `departure_times`) a v každém
uzlu se vezme zvolený percentil (výchozí medián) - izochrona tak nezávisí na tom,
jestli jste zrovna chytili spoj.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from numba import njit
from scipy.spatial import cKDTree

from . import config as C
from .graph import Graph, dijkstra, to_metric
from .gtfs import Feed, Timetable
from .raptor import raptor, rraptor

LINK_MAX_M = 250.0        # zastávka dál od pěší sítě se nenapojí
FOOTPATH_MAX_S = 6 * 60   # nejdelší pěší přestup
FOOTPATH_EUCLID_M = 300.0 # pro zastávky mimo síť regionu: vzdušná čára * zajížďka
# nástupiště metra leží pod zemí: eskalátory/schody navíc k docházce po ulici
# (GTFS pathways PID nemají u většiny stanic časy ani délky, proto paušál)
METRO_PLATFORM_S = 90.0
INF32 = 2 ** 30
# kombinovaná docházka: kolo nebo auto k zastávce, pak MHD a pěšky
ACCESS_LINK_M = 300.0     # zastávka dál od sítě kola/auta se tak nenapojí
BIKE_LOCK_S = 60.0        # zamknout kolo (B+R)
CAR_PARK_S = 180.0        # zaparkovat (P+R)
PARK_RIDE_TYPES = (1, 2)  # P+R jen u stanic metra a vlaku
MAX_DEPARTURES = 30       # delší okno -> krok 2, 3, ... min (paměť odchodu v prohlížeči)
_WORKERS = max(1, min(8, (os.cpu_count() or 2) - 1))


@njit(cache=True)
def _all_footpaths(indptr, indices, weights, stop_node, stop_off, node_stop_ptr, node_stops, limit, n_nodes):
    dist = np.full(n_nodes, np.inf)
    fr, to, tm = [], [], []
    for s in range(stop_node.shape[0]):
        u = stop_node[s]
        if u < 0:
            continue
        src = np.array([u], np.int64)
        st = np.array([stop_off[s]], np.float64)
        vis = dijkstra(indptr, indices, weights, src, st, limit, dist)
        for v in vis:
            for j in range(node_stop_ptr[v], node_stop_ptr[v + 1]):
                s2 = node_stops[j]
                if s2 != s:
                    t = dist[v] + stop_off[s2]
                    if t <= limit:
                        fr.append(s)
                        to.append(s2)
                        tm.append(t)
            dist[v] = np.inf
    n = len(fr)
    a = np.empty(n, np.int64)
    b = np.empty(n, np.int64)
    c = np.empty(n, np.float64)
    for i in range(n):
        a[i] = fr[i]
        b[i] = to[i]
        c[i] = tm[i]
    return a, b, c


class TransitLinks:
    """Napojení zastávek feedu na pěší graf regionu + pěší přestupy (CSR podle zastávky)."""

    def __init__(self, walk: Graph, feed: Feed, cache_path=None):
        if cache_path is not None and cache_path.exists():
            z = np.load(cache_path)
            if len(z["stop_node"]) == feed.n_stops and int(z["walk_n"]) == walk.n:
                for k in ("stop_node", "stop_off", "fp_ptr", "fp_to", "fp_time"):
                    setattr(self, k, z[k])
                return
        t0 = time.time()
        sx, sy = to_metric(feed.stop_lon, feed.stop_lat)
        nodes, d = walk.nearest(feed.stop_lon, feed.stop_lat, k=1, max_dist=LINK_MAX_M)
        nodes, d = nodes[:, 0], d[:, 0]
        self.stop_node = nodes.astype(np.int64)
        self.stop_off = np.where(nodes >= 0, d * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6), 0.0)
        st_rtype = np.repeat(feed.route_type[feed.trip_route], np.diff(feed.trip_ptr))
        metro = np.unique(feed.st_stop[st_rtype == 1])
        self.stop_off[metro] += METRO_PLATFORM_S

        linked = np.flatnonzero(self.stop_node >= 0)
        o = linked[np.argsort(self.stop_node[linked], kind="stable")]
        node_stop_ptr = np.zeros(walk.n + 1, np.int64)
        np.add.at(node_stop_ptr, self.stop_node[o] + 1, 1)
        node_stop_ptr = np.cumsum(node_stop_ptr)
        fr, to, tm = _all_footpaths(walk.indptr, walk.indices, walk.weights, self.stop_node,
                                    self.stop_off, node_stop_ptr, o.astype(np.int64),
                                    float(FOOTPATH_MAX_S), walk.n)
        # zastávky mimo pěší síť regionu: vzdušná čára
        un = np.flatnonzero(self.stop_node < 0)
        if len(un):
            tree = cKDTree(np.column_stack([sx, sy]))
            pairs = tree.query_pairs(FOOTPATH_EUCLID_M, output_type="ndarray")
            if len(pairs):
                isun = self.stop_node < 0
                pairs = pairs[isun[pairs[:, 0]] | isun[pairs[:, 1]]]
                dd = np.hypot(sx[pairs[:, 0]] - sx[pairs[:, 1]], sy[pairs[:, 0]] - sy[pairs[:, 1]])
                te = dd * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6)
                fr = np.r_[fr, pairs[:, 0], pairs[:, 1]]
                to = np.r_[to, pairs[:, 1], pairs[:, 0]]
                tm = np.r_[tm, te, te]
        o = np.lexsort((tm, to, fr))
        fr, to, tm = fr[o], to[o], tm[o]
        keep = np.ones(len(fr), bool)
        keep[1:] = (fr[1:] != fr[:-1]) | (to[1:] != to[:-1])
        fr, to, tm = fr[keep], to[keep], tm[keep]
        self.fp_ptr = np.zeros(feed.n_stops + 1, np.int64)
        np.add.at(self.fp_ptr, fr + 1, 1)
        self.fp_ptr = np.cumsum(self.fp_ptr)
        self.fp_to = to.astype(np.int32)
        self.fp_time = np.ceil(tm).astype(np.int32)
        print(f"  zastávky: {len(linked):,}/{feed.n_stops:,} napojeno, {len(self.fp_to):,} pěších přestupů "
              f"({time.time() - t0:.1f} s)", flush=True)
        if cache_path is not None:
            np.savez(cache_path, stop_node=self.stop_node, stop_off=self.stop_off, fp_ptr=self.fp_ptr,
                     fp_to=self.fp_to, fp_time=self.fp_time, walk_n=walk.n)


def run_raptor(tt: Timetable, links: TransitLinks, t0: int, budget: int, access_stops, access_times,
               max_rounds: int = 5):
    return raptor(np.int32(t0), np.int32(t0 + budget), access_stops.astype(np.int64),
                  np.round(access_times).astype(np.int32), tt.n_stops, max_rounds,
                  tt.sp_ptr, tt.sp_pat, tt.sp_pos, tt.pat_stop_ptr, tt.pat_stops, tt.pat_trip_ptr,
                  tt.trip_st_ptr, tt.st_arr, tt.st_dep, tt.st_board, tt.st_alight,
                  links.fp_ptr, links.fp_to, links.fp_time, tt.slack)


def access_links(g: Graph, feed: Feed, mode: str):
    """Napojení zastávek na síť kola ("bike") nebo auta ("car") pro kombinovanou docházku.

    Vrací (uzel, čas od uzlu na nástupiště): dojít od nejbližšího uzlu, u metra eskalátory,
    zamknout kolo / zaparkovat. Auto jen ke stanicím metra a vlaku (P+R), kolo ke všem.
    """
    nodes, d = g.nearest(feed.stop_lon, feed.stop_lat, k=1, max_dist=ACCESS_LINK_M)
    nodes, d = nodes[:, 0].astype(np.int64), d[:, 0]
    st_rtype = np.repeat(feed.route_type[feed.trip_route], np.diff(feed.trip_ptr))
    off = np.where(nodes >= 0, d, 0.0) * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6)
    off[np.unique(feed.st_stop[st_rtype == 1])] += METRO_PLATFORM_S
    if mode == "car":
        pr = np.zeros(feed.n_stops, bool)
        pr[np.unique(feed.st_stop[np.isin(st_rtype, PARK_RIDE_TYPES)])] = True
        nodes[~pr] = -1
        off += CAR_PARK_S
    else:
        off += BIKE_LOCK_S
    return nodes, np.where(nodes >= 0, off, 0.0)


def departure_times(dep_s: int, window_s: int, max_n: int = MAX_DEPARTURES) -> list[int]:
    """Odjezdy v okně [dep_s, dep_s + window_s): každou minutu, u dlouhého okna řidčeji."""
    if window_s < 60:
        return [int(dep_s)]
    step = 60 * max(1, -(-window_s // (60 * max_n)))
    return [int(dep_s) + i * step for i in range(-(-window_s // step))]


def run_rraptor(tt: Timetable, links: TransitLinks, deps, budget: int, access_stops, access_times,
                max_rounds: int = 5):
    return rraptor(np.asarray(deps, np.int32), np.int32(budget), access_stops.astype(np.int64),
                   np.round(access_times).astype(np.int32), tt.n_stops, max_rounds,
                   tt.sp_ptr, tt.sp_pat, tt.sp_pos, tt.pat_stop_ptr, tt.pat_stops, tt.pat_trip_ptr,
                   tt.trip_st_ptr, tt.st_arr, tt.st_dep, tt.st_board, tt.st_alight,
                   links.fp_ptr, links.fp_to, links.fp_time, tt.slack)


def transit_times(walk: Graph, links: TransitLinks, tt: Timetable, src_nodes, src_times,
                  dep_s: int, budget_s: int, window_s: int = 600,
                  percentile: float = 50.0, max_rounds: int = 5, extra_access=None):
    """Časy (s) v uzlech pěší sítě pro MHD + chůzi - percentil přes odjezdy v okně (po minutě).

    Odchod od zastávek se tu počítá pro každý odjezd zvlášť (reference pro testy);
    prohlížeč dělá totéž jedním průchodem s vektorovými štítky (web/worker.js).
    """
    walk_dist, walk_vis = walk.run(src_nodes, src_times, budget_s)
    ok = links.stop_node >= 0
    acc_t = np.where(ok, walk_dist[np.maximum(links.stop_node, 0)] + links.stop_off, np.inf)
    if extra_access is not None:   # kolem/autem k zastávce (čas na nástupišti od výchozího bodu)
        acc_t = np.minimum(acc_t, extra_access)
    acc_stops = np.flatnonzero(np.isfinite(acc_t) & (acc_t <= budget_s))
    acc_times = acc_t[acc_stops]
    del walk_dist

    deps = departure_times(dep_s, window_s)
    rel = run_rraptor(tt, links, deps, budget_s, acc_stops, acc_times, max_rounds)

    def one(i):
        rs = np.flatnonzero((rel[i] < INF32) & ok)
        e_nodes = np.r_[links.stop_node[rs], src_nodes]
        e_times = np.r_[rel[i, rs] + links.stop_off[rs], src_times]
        dist, vis = walk.run(e_nodes, e_times, budget_s)
        return vis, dist[vis]   # plné pole uzlů ČR se nedrží (100 MB na odjezd)

    # numba funkce uvolňují GIL -> odjezdy běží paralelně
    with ThreadPoolExecutor(max_workers=min(len(deps), _WORKERS)) as ex:
        per_run = list(ex.map(one, range(len(deps))))
    nodes = np.unique(np.concatenate([walk_vis] + [r[0] for r in per_run]))
    stack = np.full((len(nodes), len(deps)), np.inf)
    for i, (vis, t) in enumerate(per_run):
        stack[np.searchsorted(nodes, vis), i] = t
    k = max(int(np.ceil(percentile / 100.0 * len(deps))) - 1, 0)
    stack.sort(axis=1)
    out = np.full(walk.n, np.inf)
    out[nodes] = stack[:, k]
    # časy na zastávky (týž percentil, vozidlem nebo pěšky) - pro kreslení linek
    acc_full = np.full(tt.n_stops, np.inf)
    acc_full[acc_stops] = acc_times
    st = np.minimum(np.where(rel < INF32, rel.astype(np.float64), np.inf), acc_full[None, :]).T
    st.sort(axis=1)
    stop_t = st[:, k]
    n_reached = [int(np.sum((rel[i] < INF32) & ok)) for i in range(len(deps))]
    return out, nodes, stop_t, {"departures": deps, "stops_reached": n_reached,
                                "access_stops": int(len(acc_stops))}
