"""MHD: napojení zastávek na pěší síť, pěší přestupy a výpočet časů v uzlech.

Docházka i odchod od zastávky se počítají po pěší síti (ne vzdušnou čarou).
Pro okno odjezdů se RAPTOR + odchodový Dijkstra spustí pro každý vzorek
odjezdu a v každém uzlu se vezme zvolený percentil (výchozí medián) – izochrona
tak nezávisí na tom, jestli jste zrovna chytili spoj.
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
from .raptor import raptor

LINK_MAX_M = 250.0        # zastávka dál od pěší sítě se nenapojí
FOOTPATH_MAX_S = 6 * 60   # nejdelší pěší přestup
FOOTPATH_EUCLID_M = 300.0 # pro zastávky mimo síť regionu: vzdušná čára * zajížďka
# nástupiště metra leží pod zemí: eskalátory/schody navíc k docházce po ulici
# (GTFS pathways PID nemají u většiny stanic časy ani délky, proto paušál)
METRO_PLATFORM_S = 90.0
INF32 = 2 ** 30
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


def transit_times(walk: Graph, links: TransitLinks, tt: Timetable, src_nodes, src_times,
                  dep_s: int, budget_s: int, samples: int = 5, window_s: int = 600,
                  percentile: float = 50.0, max_rounds: int = 5):
    """Časy (s) v uzlech pěší sítě pro MHD + chůzi; percentil přes `samples` odjezdů v okně."""
    walk_dist, walk_vis = walk.run(src_nodes, src_times, budget_s)
    ok = links.stop_node >= 0
    acc_t = np.where(ok, walk_dist[np.maximum(links.stop_node, 0)] + links.stop_off, np.inf)
    acc_stops = np.flatnonzero(np.isfinite(acc_t) & (acc_t <= budget_s))
    acc_times = acc_t[acc_stops]

    deps = [dep_s + int(round(i * window_s / samples)) for i in range(samples)] if samples > 1 else [dep_s]

    def one(t0):
        tau, rounds = run_raptor(tt, links, t0, budget_s, acc_stops, acc_times, max_rounds)
        rs = np.flatnonzero((tau < INF32) & (rounds > 0) & ok)
        e_nodes = np.r_[links.stop_node[rs], src_nodes]
        e_times = np.r_[(tau[rs] - t0) + links.stop_off[rs], src_times]
        dist, vis = walk.run(e_nodes, e_times, budget_s)
        rel = np.where(tau < INF32, (tau - t0).astype(np.float64), np.inf)
        return dist, vis, len(rs), rel

    # numba funkce uvolňují GIL -> vzorky odjezdů běží paralelně
    with ThreadPoolExecutor(max_workers=min(len(deps), _WORKERS)) as ex:
        per_run = list(ex.map(one, deps))
    union = [walk_vis] + [r[1] for r in per_run]
    n_reached = [r[2] for r in per_run]
    nodes = np.unique(np.concatenate(union))
    k = max(int(np.ceil(percentile / 100.0 * len(deps))) - 1, 0)
    stack = np.stack([r[0][nodes] for r in per_run], axis=1)
    stack.sort(axis=1)
    out = np.full(walk.n, np.inf)
    out[nodes] = stack[:, k]
    # časy příjezdu na zastávky (týž percentil) – pro kreslení linek
    st = np.stack([r[3] for r in per_run], axis=1)
    st.sort(axis=1)
    stop_t = st[:, k]
    return out, nodes, stop_t, {"departures": deps, "stops_reached": n_reached,
                                "access_stops": int(len(acc_stops))}
