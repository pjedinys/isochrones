"""Načtení grafu, přichycení bodu k síti a omezený multi-source Dijkstra (numba).

Souřadnice uzlů jsou v EPSG:3857. Vzdálenost na zemi = vzdálenost v Mercatoru * cos(φ);
v rámci jednoho dotazu se bere měřítko v zeměpisné šířce výchozího bodu (ČR: +-3 %
na 300 km, pro šíření mimo síť do 300 m zanedbatelné).
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass

import numpy as np
from numba import njit
from pyproj import Transformer

from . import config as C

INF = np.inf
_to_merc = Transformer.from_crs("EPSG:4326", C.GRAPH_CRS, always_xy=True)
_from_merc = Transformer.from_crs(C.GRAPH_CRS, "EPSG:4326", always_xy=True)
_to_metric = Transformer.from_crs("EPSG:4326", C.METRIC_CRS, always_xy=True)
_merc_to_metric = Transformer.from_crs(C.GRAPH_CRS, C.METRIC_CRS, always_xy=True)


def to_merc(lon, lat):
    return _to_merc.transform(lon, lat)


def merc_to_wgs(x, y):
    return _from_merc.transform(x, y)


def merc_to_metric(x, y):
    return _merc_to_metric.transform(x, y)


def to_metric(lon, lat):
    return _to_metric.transform(lon, lat)


def merc_scale(lat_deg) -> float:
    """Kolik jednotek EPSG:3857 odpovídá 1 m na zemi v dané šířce."""
    return 1.0 / math.cos(math.radians(float(lat_deg)))


@njit(cache=True, nogil=True)
def dijkstra(indptr, indices, weights, src_nodes, src_times, limit, dist):
    """Omezený Dijkstra z více zdrojů s počátečními časy.

    `dist` musí přijít vyplněné +inf - vrací pole navštívených uzlů (pro rychlý reset).
    """
    heap = [(0.0, np.int64(0))]
    heap.pop()
    visited = []
    for i in range(src_nodes.shape[0]):
        s = src_nodes[i]
        t = src_times[i]
        if t <= limit and t < dist[s]:
            if dist[s] == np.inf:
                visited.append(s)
            dist[s] = t
            heapq.heappush(heap, (t, s))
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u]:
            continue
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            nd = d + weights[k]
            if nd < dist[v] and nd <= limit:
                if dist[v] == np.inf:
                    visited.append(v)
                dist[v] = nd
                heapq.heappush(heap, (nd, np.int64(v)))
    out = np.empty(len(visited), np.int64)
    for i in range(len(visited)):
        out[i] = visited[i]
    return out


@njit(cache=True)
def _nearest_many(qx, qy, qr, k, x, y, gx0, gy0, gcell, gnx, gny, gptr, gnodes):
    """k nejbližších indexovaných uzlů do poloměru qr (jednotky 3857) pro každý dotaz."""
    nq = qx.shape[0]
    out_n = np.full((nq, k), -1, np.int64)
    out_d = np.full((nq, k), np.inf)
    for q in range(nq):
        r = qr[q]
        cx0 = max(int((qx[q] - r - gx0) // gcell), 0)
        cx1 = min(int((qx[q] + r - gx0) // gcell), gnx - 1)
        cy0 = max(int((qy[q] - r - gy0) // gcell), 0)
        cy1 = min(int((qy[q] + r - gy0) // gcell), gny - 1)
        for cy in range(cy0, cy1 + 1):
            for cx in range(cx0, cx1 + 1):
                c = cy * gnx + cx
                for j in range(gptr[c], gptr[c + 1]):
                    u = gnodes[j]
                    d = math.hypot(x[u] - qx[q], y[u] - qy[q])
                    if d > r or d >= out_d[q, k - 1]:
                        continue
                    # vložit na místo (k je malé)
                    i = k - 1
                    while i > 0 and out_d[q, i - 1] > d:
                        out_d[q, i] = out_d[q, i - 1]
                        out_n[q, i] = out_n[q, i - 1]
                        i -= 1
                    out_d[q, i] = d
                    out_n[q, i] = u
    return out_n, out_d


@dataclass
class Graph:
    mode: str
    x: np.ndarray
    y: np.ndarray
    snap: np.ndarray
    indptr: np.ndarray
    indices: np.ndarray
    weights: np.ndarray
    gi: tuple
    eflag: np.ndarray | None = None   # bit 0 chodník podél silnice, bity 1..6 třída (osm_graph.CLASS_BITS)

    @classmethod
    def load(cls, region: str, mode: str) -> "Graph":
        z = np.load(C.GRAPH_DIR / region / f"{mode}.npz")
        if "gi_ptr" not in z.files:
            raise RuntimeError(f"Graf {region}/{mode} je ve starém formátu - postavte ho znovu "
                               f"(python -m izochrony build --region {region}).")
        gi = (float(z["gi_x0"]), float(z["gi_y0"]), float(z["gi_cell"]), int(z["gi_nx"]), int(z["gi_ny"]),
              z["gi_ptr"], z["gi_nodes"])
        return cls(mode=mode, x=z["x"], y=z["y"], snap=z["snap"], indptr=z["indptr"],
                   indices=z["indices"], weights=z["weights"], gi=gi,
                   eflag=z["eflag"] if "eflag" in z.files else None)

    @property
    def n(self) -> int:
        return len(self.x)

    @property
    def extent(self):
        if not hasattr(self, "_extent"):
            self._extent = (float(self.x.min()), float(self.x.max()), float(self.y.min()), float(self.y.max()))
        return self._extent

    def nearest(self, lon, lat, k=1, max_dist=np.inf):
        """Nejbližší přichytitelné uzly k bodům WGS84 - vzdálenosti v metrech na zemi."""
        lon = np.atleast_1d(np.asarray(lon, float))
        lat = np.atleast_1d(np.asarray(lat, float))
        qx, qy = to_merc(lon, lat)
        scale = 1.0 / np.cos(np.radians(lat))
        qr = np.minimum(max_dist, 5000.0) * scale
        nodes, d = _nearest_many(np.asarray(qx, float), np.asarray(qy, float), qr, k, self.x, self.y, *self.gi)
        return nodes, d / scale[:, None]

    def origin_sources(self, lon, lat, k=4, max_dist=600.0):
        """Výchozí bod -> několik okolních uzlů s časem dojití pěšky mimo síť."""
        nodes, d = self.nearest(lon, lat, k=k, max_dist=max_dist)
        nodes, d = nodes[0], d[0]
        ok = nodes >= 0
        if not ok.any():   # dál od sítě (les, voda): nejbližší uzel (do 5 km) a chůze k němu, jako engine.js
            nodes, d = self.nearest(lon, lat, k=1)
            nodes, d = nodes[0], d[0]
            ok = nodes >= 0
        if not ok.any():
            raise ValueError(f"V okolí bodu není žádná síť ({self.mode}) - nejspíš mimo ČR.")
        t = d[ok] * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6)
        x, y = to_merc(lon, lat)
        return nodes[ok], t, (float(x), float(y))

    def run(self, src_nodes, src_times, limit):
        dist = np.full(self.n, INF)
        visited = dijkstra(self.indptr, self.indices, self.weights,
                           np.asarray(src_nodes, np.int64), np.asarray(src_times, np.float64),
                           float(limit), dist)
        return dist, visited
