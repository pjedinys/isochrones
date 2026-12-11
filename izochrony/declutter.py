"""Souběžné čáry jen pro zobrazení: chodník podél silnice.

OSM mapuje ulici často jako vozovku + samostatně zakreslené chodníky (footway=sidewalk). Pro
routing jsou potřeba všechny, na mapě ale ruší. Skrývá se jen chodník, a jen tam, kde vedle něj
vede pochozí úsek, který chodníkem není (vozovka, pěšina): souběžně (odchylka směru < MAX_ANGLE)
do vzdálenosti MAX_DIST a dohromady pokrývá aspoň MIN_OVERLAP jeho délky. Ostatní čáry se nikdy
neskrývají – proto se nemohou střídavě "přerušovat". Kde je vozovka pro pěší zakázaná
(rychlostní silnice), chodníky zůstanou. Výpočet dostupnosti se nemění.
"""
from __future__ import annotations

import math

import numpy as np
from numba import njit

MAX_DIST_M = 12.0
MAX_ANGLE_DEG = 15.0
MIN_OVERLAP = 0.6


@njit(cache=True)
def _cover(ax, ay, bx, by, sidewalk, cell_of, cells_sorted, cell_start, cell_edges, max_d, cos_max, min_ov):
    m = ax.shape[0]
    hidden = np.zeros(m, np.bool_)
    nc = cells_sorted.shape[0]
    for e in range(m):
        if not sidewalk[e]:
            continue
        ex, ey = bx[e] - ax[e], by[e] - ay[e]
        le = math.hypot(ex, ey)
        if le <= 0:
            continue
        ux, uy = ex / le, ey / le
        c = cell_of[e]
        cx, cy = c // 1_000_000_007, c % 1_000_000_007
        cov = 0.0
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                key = (cx + dx) * 1_000_000_007 + (cy + dy)
                lo, hi = 0, nc
                while lo < hi:
                    mid = (lo + hi) // 2
                    if cells_sorted[mid] < key:
                        lo = mid + 1
                    else:
                        hi = mid
                if lo >= nc or cells_sorted[lo] != key:
                    continue
                for j in range(cell_start[lo], cell_start[lo + 1]):
                    f = cell_edges[j]
                    if sidewalk[f]:
                        continue
                    fx, fy = bx[f] - ax[f], by[f] - ay[f]
                    lf = math.hypot(fx, fy)
                    if lf <= 0:
                        continue
                    vx, vy = fx / lf, fy / lf
                    if abs(ux * vx + uy * vy) < cos_max:
                        continue
                    # obě části e, které leží nad f, musí být blízko přímky f
                    p1 = (ax[e] - ax[f]) * vx + (ay[e] - ay[f]) * vy
                    p2 = (bx[e] - ax[f]) * vx + (by[e] - ay[f]) * vy
                    lo_p, hi_p = max(min(p1, p2), 0.0), min(max(p1, p2), lf)
                    if hi_p <= lo_p:
                        continue
                    d1 = abs((ax[e] - ax[f]) * vy - (ay[e] - ay[f]) * vx)
                    d2 = abs((bx[e] - ax[f]) * vy - (by[e] - ay[f]) * vx)
                    if d1 > max_d * 1.5 or d2 > max_d * 1.5 or 0.5 * (d1 + d2) > max_d:
                        continue
                    cov += hi_p - lo_p
        if cov >= min_ov * le:
            hidden[e] = True
    return hidden


def hidden_edges(indptr, indices, x, y, scale, sidewalk):
    """Bit "nekreslit" pro každou orientovanou hranu CSR grafu (souřadnice EPSG:3857,
    scale = jednotek 3857 na 1 m v dané šířce, sidewalk = příznak chodníku po hranách)."""
    n = len(indptr) - 1
    src = np.repeat(np.arange(n, dtype=np.int64), np.diff(indptr))
    dst = indices.astype(np.int64)
    a, b = np.minimum(src, dst), np.maximum(src, dst)
    key = a * n + b
    uniq, first_idx, inv = np.unique(key, return_index=True, return_inverse=True)
    ua, ub = uniq // n, uniq % n
    sw = np.asarray(sidewalk, bool)[first_idx]
    ax, ay = x[ua].astype(np.float64), y[ua].astype(np.float64)
    bx, by = x[ub].astype(np.float64), y[ub].astype(np.float64)
    max_d = MAX_DIST_M * scale
    cell = 2 * max_d
    mx, my = (ax + bx) / 2, (ay + by) / 2
    cx = np.floor(mx / cell).astype(np.int64) + 10_000_000
    cy = np.floor(my / cell).astype(np.int64) + 10_000_000
    cell_of = cx * 1_000_000_007 + cy
    o = np.argsort(cell_of, kind="stable")
    cs = cell_of[o]
    first = np.r_[True, cs[1:] != cs[:-1]]
    cells_sorted = cs[first]
    cell_start = np.r_[np.flatnonzero(first), len(cs)].astype(np.int64)
    hid = _cover(ax, ay, bx, by, sw, cell_of, cells_sorted, cell_start, o.astype(np.int64),
                 max_d, math.cos(math.radians(MAX_ANGLE_DEG)), MIN_OVERLAP)
    return hid[inv]
