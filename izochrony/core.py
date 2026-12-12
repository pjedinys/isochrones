"""Jádro sítě (overlay) pro načítání po úrovních detailu.

Jádro tvoří uzly na hranici dlaždic a uzly hlavních silnic (třída <= `level`, osm_graph.CLASS_BITS).
Hrany jádra: hrany přes hranici dlaždice a "zkratky" - nejkratší cesty uvnitř jedné dlaždice mezi
uzly jádra přes ostatní uzly (vedlejší ulice). Časy do uzlů jádra jsou proto přesně stejné jako
v plné síti: každá cesta se dá rozdělit v uzlech jádra na úseky uvnitř dlaždice a přechody
hranice. Uvnitř dlaždice pak stačí Dijkstra z uzlů jádra s jejich časy (cesta do vnitřního uzlu
vstupuje do dlaždice hraničním uzlem).

Zkratka, kterou nahradí jiná cesta jádrem stejně dlouhá nebo kratší (aspoň dvě hrany), se
vynechá - při kladných vahách to vzdálenosti nezmění (svědecká cesta má lehčí hrany, indukcí).
Hrana jádra, která je přímo hranou sítě (jeden krok), nese třídu silnice - podle ní se kreslí
hlavní silnice v malém měřítku.
"""
from __future__ import annotations

import heapq

import numpy as np
from numba import njit


@njit(cache=True)
def _shortcuts(indptr, indices, weights, eflag, core, tile, n):
    """Pro každý uzel jádra Dijkstra uvnitř jeho dlaždice přes nejádrové uzly - vrací hrany jádra
    (zdroj, cíl, čas, příznaky přímé hrany nebo 0 u zkratky)."""
    dist = np.full(n, np.inf)
    hop1 = np.zeros(n, np.int64)   # index přímé hrany z c (+1), 0 = cesta přes víc hran
    out_s, out_d, out_w, out_f = [0], [0], [0.0], [0]
    out_s.pop(); out_d.pop(); out_w.pop(); out_f.pop()
    for c in range(n):
        if not core[c]:
            continue
        tc = tile[c]
        dist[c] = 0.0
        touched = [np.int64(c)]
        h = [(0.0, np.int64(c))]
        # přechody hranice dlaždice jsou hrany jádra samy o sobě
        for k in range(indptr[c], indptr[c + 1]):
            v = indices[k]
            if tile[v] != tc:
                out_s.append(c); out_d.append(np.int64(v)); out_w.append(weights[k]); out_f.append(np.int64(eflag[k]))
        while h:
            d, u = heapq.heappop(h)
            if d > dist[u]:
                continue
            if u != c and core[u]:
                f = 0
                if hop1[u] > 0:
                    f = eflag[hop1[u] - 1]
                out_s.append(c); out_d.append(u); out_w.append(d); out_f.append(np.int64(f))
                continue
            for k in range(indptr[u], indptr[u + 1]):
                v = indices[k]
                if tile[v] != tc:
                    continue
                nd = d + weights[k]
                if nd < dist[v]:
                    if dist[v] == np.inf:
                        touched.append(np.int64(v))
                    dist[v] = nd
                    hop1[v] = k + 1 if u == c else 0
                    heapq.heappush(h, (nd, np.int64(v)))
        for u in touched:
            dist[u] = np.inf
            hop1[u] = 0
    return np.array(out_s), np.array(out_d), np.array(out_w), np.array(out_f)


@njit(cache=True)
def _witness_keep(ptr, nbr, w, flags, n):
    """keep[e] = False u zkratky, kterou nahradí jiná cesta (>= 2 hrany) délky <= w[e].
    Přímé hrany sítě (flags != 0) zůstávají vždy (kreslí se)."""
    keep = np.ones(len(nbr), np.bool_)
    dist = np.full(n, np.inf)
    multi = np.zeros(n, np.bool_)
    for s in range(n):
        if ptr[s] == ptr[s + 1]:
            continue
        lim = 0.0
        for k in range(ptr[s], ptr[s + 1]):
            lim = max(lim, w[k])
        dist[s] = 0.0
        touched = [np.int64(s)]
        h = [(0.0, np.int64(s))]
        while h:
            d, u = heapq.heappop(h)
            if d > dist[u]:
                continue
            for k in range(ptr[u], ptr[u + 1]):
                v = nbr[k]
                nd = d + w[k]
                if nd > lim * (1 + 1e-6) + 1e-6:
                    continue
                if nd < dist[v] * (1 - 1e-9) - 1e-9:
                    if dist[v] == np.inf:
                        touched.append(np.int64(v))
                    dist[v] = nd
                    multi[v] = u != s
                    heapq.heappush(h, (nd, np.int64(v)))
                elif nd <= dist[v] * (1 + 1e-9) + 1e-9 and u != s:
                    multi[v] = True
        for k in range(ptr[s], ptr[s + 1]):
            v = nbr[k]
            if flags[k] == 0 and multi[v] and dist[v] <= w[k] * (1 + 1e-9) + 1e-9:
                keep[k] = False
        for u in touched:
            dist[u] = np.inf
            multi[u] = False
    return keep


def build_core(indptr, dst, w, eflag, tile, level: int):
    """indptr/dst/w/eflag: CSR v pořadí exportu (uzly po dlaždicích), tile[u] = dlaždice uzlu.
    Vrací (core maska uzlů, src, dst, w, flags) hran jádra seřazené podle src, dst."""
    n = len(indptr) - 1
    src = np.repeat(np.arange(n, dtype=np.int64), np.diff(indptr))
    dst = dst.astype(np.int64)
    core = np.zeros(n, bool)
    cross = tile[src] != tile[dst]
    core[src[cross]] = True
    core[dst[cross]] = True
    major = (eflag & np.uint8(1 << level)) != 0
    core[src[major]] = True
    core[dst[major]] = True
    s, d, ww, f = _shortcuts(indptr.astype(np.int64), dst, w.astype(np.float64), eflag.astype(np.int64),
                             core, tile.astype(np.int64), n)
    # stejný pár vícekrát (přímá hrana i zkratka) -> nejkratší
    o = np.lexsort((ww, d, s))
    s, d, ww, f = s[o], d[o], ww[o], f[o]
    first = np.r_[True, (s[1:] != s[:-1]) | (d[1:] != d[:-1])]
    s, d, ww, f = s[first], d[first], ww[first], f[first]
    cn = np.flatnonzero(core)
    cid = np.full(n, -1, np.int64)
    cid[cn] = np.arange(len(cn))
    cs, cd = cid[s], cid[d]
    ptr = np.zeros(len(cn) + 1, np.int64)
    np.add.at(ptr, cs + 1, 1)
    ptr = np.cumsum(ptr)
    keep = _witness_keep(ptr, cd, ww, f, len(cn))   # s, d jsou seřazené podle zdroje -> CSR přímo
    return core, s[keep], d[keep], ww[keep], f[keep].astype(np.uint8)
