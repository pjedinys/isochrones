"""Souběžné čáry jen pro zobrazení: chodník podél silnice.

OSM mapuje ulici často jako vozovku + samostatně zakreslené chodníky (footway=sidewalk). Pro
routing jsou potřeba všechny, na mapě ale ruší. Skrývá se jen chodník, a jen tam, kde vedle něj
vede pochozí úsek, který chodníkem není (vozovka, pěšina): souběžně (odchylka směru < MAX_ANGLE)
do vzdálenosti MAX_DIST a dohromady pokrývá aspoň MIN_OVERLAP jeho délky. Ostatní čáry se nikdy
neskrývají - proto se nemohou střídavě "přerušovat". Kde je vozovka pro pěší zakázaná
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


# ---------------------------------------------------------------- dva chodníky jedné ulice -> osa
PAIR_MIN_M, PAIR_MAX_M = 4.0, 28.0     # vzdálenost chodníků po obou stranách vozovky
PAIR_ANGLE_DEG = 15.0
PAIR_OVERLAP = 0.6


@njit(cache=True)
def _pairs(ax, ay, bx, by, cand, other, cell_of, cells_sorted, cell_start, cell_edges, dmin, dmax, cos_max, min_ov):
    """Chodník e (cand): když vedle něj do dmax vede souběžně jiná pochozí hrana (vozovka) a pokrývá
    aspoň min_ov jeho délky, skryje se (ulici kreslí vozovka - road). Jinak když má na jedné straně
    souběžné chodníky ve vzdálenosti dmin..dmax (pokrytí min_ov) a mezi nimi žádnou jinou pochozí
    hranu -> pár (osa ulice). Vrací: road, paired, side (+1 protějšek vlevo, -1 vpravo), střední
    vzdálenost, nejbližší uzel protějšku ke každému konci (index hrany a konec 0/1)."""
    m = ax.shape[0]
    road = np.zeros(m, np.bool_)
    paired = np.zeros(m, np.bool_)
    side = np.zeros(m, np.int8)
    dmean = np.zeros(m)
    near_e = np.full((m, 2), -1, np.int64)
    near_k = np.zeros((m, 2), np.int8)
    nc = cells_sorted.shape[0]
    for e in range(m):
        if not cand[e]:
            continue
        ex, ey = bx[e] - ax[e], by[e] - ay[e]
        le = math.hypot(ex, ey)
        if le <= 0:
            continue
        ux, uy = ex / le, ey / le
        c = cell_of[e]
        cx, cy = c // 1_000_000_007, c % 1_000_000_007
        cov = np.zeros(2)       # pokrytí vlevo / vpravo
        covr = np.zeros(2)      # pokrytí souběžnou vozovkou
        dsum = np.zeros(2)
        block = np.full(2, dmax)   # nejbližší jiná pochozí hrana na té straně (vozovka mezi chodníky)
        best = np.full((2, 2), 1e300)
        beste = np.full((2, 2), -1, np.int64)
        bestk = np.zeros((2, 2), np.int8)
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2):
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
                    if f == e or not (cand[f] or other[f]):
                        continue
                    fx, fy = bx[f] - ax[f], by[f] - ay[f]
                    lf = math.hypot(fx, fy)
                    if lf <= 0:
                        continue
                    if abs(ux * fx / lf + uy * fy / lf) < cos_max:
                        continue
                    # konce f v souřadnicích e: podél (p) a kolmo (q, kladně vlevo)
                    p1 = (ax[f] - ax[e]) * ux + (ay[f] - ay[e]) * uy
                    p2 = (bx[f] - ax[e]) * ux + (by[f] - ay[e]) * uy
                    q1 = -(ax[f] - ax[e]) * uy + (ay[f] - ay[e]) * ux
                    q2 = -(bx[f] - ax[e]) * uy + (by[f] - ay[e]) * ux
                    lo_p, hi_p = max(min(p1, p2), 0.0), min(max(p1, p2), le)
                    if hi_p <= lo_p:
                        continue
                    q = 0.5 * (q1 + q2)
                    s = 0 if q > 0 else 1
                    aq = abs(q)
                    if other[f] and not cand[f]:
                        if aq < block[s]:
                            block[s] = aq
                        if aq <= dmax and abs(q1 - q2) <= 0.3 * dmax:
                            covr[s] += hi_p - lo_p
                        continue
                    if aq < dmin or aq > dmax or abs(q1 - q2) > 0.3 * dmax:
                        continue
                    cov[s] += hi_p - lo_p
                    dsum[s] += aq * (hi_p - lo_p)
                    for k in range(2):     # nejbližší konec protějšku ke koncům e
                        px = ax[e] if k == 0 else bx[e]
                        py = ay[e] if k == 0 else by[e]
                        for kk in range(2):
                            qx = ax[f] if kk == 0 else bx[f]
                            qy = ay[f] if kk == 0 else by[f]
                            d2 = (qx - px) ** 2 + (qy - py) ** 2
                            if d2 < best[s, k]:
                                best[s, k] = d2
                                beste[s, k] = f
                                bestk[s, k] = kk
        if covr[0] >= min_ov * le or covr[1] >= min_ov * le:
            road[e] = True
            continue
        for s in range(2):
            if cov[s] >= min_ov * le:
                dm = dsum[s] / cov[s]
                if block[s] < dm - 0.15 * dm:   # mezi chodníky vede jiná pochozí hrana
                    continue
                if not paired[e] or cov[s] > 0:
                    paired[e] = True
                    side[e] = 1 if s == 0 else -1
                    dmean[e] = dm
                    for k in range(2):
                        near_e[e, k] = beste[s, k]
                        near_k[e, k] = bestk[s, k]
                break
    return road, paired, side, dmean, near_e, near_k


def sidewalk_midlines(indptr, indices, weights, x, y, scale, sidewalk, hidden, walk_kmh, detour):
    """Chodník u široké ulice (pochozí vozovka do 28 m) se skryje - dvojice chodníků po stranách
    jedné ulice bez pochozí vozovky mezi nimi se skryje a kreslí se úsek osy ulice. Vrací (hide po orientovaných hranách, úseky osy): úsek = souřadnice
    obou konců a ke každému konci dva zdroje času (uzel, přirážka v s) - blízký konec chodníku
    na každé straně - čas konce = nejmenší z nich. Výpočet dostupnosti se nemění."""
    n = len(indptr) - 1
    src = np.repeat(np.arange(n, dtype=np.int64), np.diff(indptr))
    dst = indices.astype(np.int64)
    a, b = np.minimum(src, dst), np.maximum(src, dst)
    key = a * n + b
    uniq, first_idx, inv = np.unique(key, return_index=True, return_inverse=True)
    ua, ub = uniq // n, uniq % n
    sw = np.asarray(sidewalk, bool)[first_idx]
    hid = np.asarray(hidden, bool)[first_idx]
    cand = sw & ~hid
    other = ~sw
    axf, ayf = x[ua].astype(np.float64), y[ua].astype(np.float64)
    bxf, byf = x[ub].astype(np.float64), y[ub].astype(np.float64)
    dmax = PAIR_MAX_M * scale
    cell = dmax
    mx, my = (axf + bxf) / 2, (ayf + byf) / 2
    cx = np.floor(mx / cell).astype(np.int64) + 10_000_000
    cy = np.floor(my / cell).astype(np.int64) + 10_000_000
    cell_of = cx * 1_000_000_007 + cy
    o = np.argsort(cell_of, kind="stable")
    cs = cell_of[o]
    first = np.r_[True, cs[1:] != cs[:-1]]
    road, paired, side, dmean, near_e, near_k = _pairs(
        axf, ayf, bxf, byf, cand, other, cell_of, cs[first], np.r_[np.flatnonzero(first), len(cs)].astype(np.int64),
        o.astype(np.int64), PAIR_MIN_M * scale, dmax, math.cos(math.radians(PAIR_ANGLE_DEG)), PAIR_OVERLAP)
    # osu kreslí chodník, který má protějšek vpravo (kanonický směr: na východ, při svislém na sever)
    canon = (bxf > axf) | ((bxf == axf) & (byf > ayf))
    right = np.where(canon, side < 0, side > 0)
    gen = np.flatnonzero(paired & right)
    v = walk_kmh / 3.6
    segs = []
    for e in gen:
        ex, ey = bxf[e] - axf[e], byf[e] - ayf[e]
        le = math.hypot(ex, ey)
        nxv, nyv = -ey / le * side[e], ex / le * side[e]       # jednotkový směr k protějšku
        h = dmean[e] / 2
        ends = []
        for k, (node, px, py) in enumerate(((ua[e], axf[e], ayf[e]), (ub[e], bxf[e], byf[e]))):
            qx, qy = px + nxv * h, py + nyv * h
            f, kk = near_e[e, k], near_k[e, k]
            other_node = (ua[f] if kk == 0 else ub[f]) if f >= 0 else -1
            ox = (axf[f] if kk == 0 else bxf[f]) if f >= 0 else qx
            oy = (ayf[f] if kk == 0 else byf[f]) if f >= 0 else qy
            off_a = h / scale * detour / v
            off_b = math.hypot(ox - qx, oy - qy) / scale * detour / v
            ends.append((qx, qy, node, off_a, other_node, off_b))
        seg_t = le / scale / v
        segs.append((ends[0], ends[1], seg_t))
    hide_u = paired | road
    return hide_u[inv], segs
