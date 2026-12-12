"""Kontrakce řetězců uzlů stupně 2.

OSM mapuje každou zatáčku jako uzel - pro routing je důležitá jen křižovatka. Uzly
se dvěma různými sousedy se z grafu vypustí a hrany se sečtou - zvlášť čas tam
a zpět, takže jednosměrky i různé rychlosti v řetězci zůstávají přesné.
Aby šel výchozí bod a zastávka přichytit blízko a rastr měl dost bodů, řetězec se
po `max_len` metrech rozdělí (ponechaný mezilehlý uzel).
"""
from __future__ import annotations

import numpy as np
from numba import njit


def undirected_adjacency(n, src, dst, w, x, y, flag=None):
    """Neorientovaná sousednost: pro každý uzel (soused, čas ven, délka). 32bitové typy,
    aby se vešla celá ČR (27 mil. hran) do paměti."""
    src = np.asarray(src, np.int32)
    dst = np.asarray(dst, np.int32)
    a = np.minimum(src, dst)
    b = np.maximum(src, dst)
    fwd = src < dst  # hrana jde a -> b
    order = np.argsort(a.astype(np.int64) * n + b)
    a, b, fwd, w = a[order], b[order], fwd[order], np.asarray(w, np.float32)[order]
    fl_e = (np.ones(len(a), np.uint8) if flag is None else np.asarray(flag, np.uint8)[order])
    del order
    first = np.ones(len(a), bool)
    first[1:] = (a[1:] != a[:-1]) | (b[1:] != b[:-1])
    grp = (np.cumsum(first) - 1).astype(np.int32)
    m = int(grp[-1]) + 1 if len(grp) else 0
    t_ab = np.full(m, np.inf, np.float32)   # čas a -> b
    t_ba = np.full(m, np.inf, np.float32)   # čas b -> a
    np.minimum.at(t_ab, grp[fwd], w[fwd])
    np.minimum.at(t_ba, grp[~fwd], w[~fwd])
    fl = np.full(m, 255, np.uint8)          # příznaky páru = bitový AND obou směrů
    np.bitwise_and.at(fl, grp, fl_e)
    del grp, fwd, w, fl_e
    ua, ub = a[first], b[first]
    del a, b, first
    length = np.hypot(x[ua] - x[ub], y[ua] - y[ub]).astype(np.float32)
    node = np.concatenate([ua, ub])
    o = np.argsort(node, kind="stable")
    ptr = np.zeros(n + 1, np.int64)
    np.add.at(ptr, node.astype(np.int64) + 1, 1)
    del node
    nbr = np.concatenate([ub, ua])[o]
    t_out = np.concatenate([t_ab, t_ba])[o]
    ln = np.concatenate([length, length])[o]
    fla = np.concatenate([fl, fl])[o]
    return np.cumsum(ptr), nbr, t_out, ln, fla


@njit(cache=True)
def _plan_keep(ptr, nbr, ln, keep, max_len):
    """Doplní do `keep` dělicí uzly tak, aby žádný řetězec nebyl delší než max_len."""
    n = ptr.shape[0] - 1
    seen = np.zeros(n, np.bool_)
    for u in range(n):
        if not keep[u]:
            continue
        for k in range(ptr[u], ptr[u + 1]):
            prev = u
            cur = nbr[k]
            acc = np.float64(ln[k])
            while not keep[cur] and not seen[cur]:
                seen[cur] = True
                a = ptr[cur]
                if nbr[a] == prev:
                    nxt, l = nbr[a + 1], ln[a + 1]
                else:
                    nxt, l = nbr[a], ln[a]
                if acc + l > max_len:
                    keep[cur] = True
                    acc = 0.0
                acc += l
                prev = cur
                cur = nxt
    return keep


@njit(cache=True)
def _emit(ptr, nbr, t_out, keep, fla):
    """Hrany mezi ponechanými uzly: každý řetězec se projde z obou konců, každý
    průchod vydá hranu ve svém směru (součet časů ven)."""
    n = ptr.shape[0] - 1
    cap = 0
    for u in range(n):
        if keep[u]:
            cap += ptr[u + 1] - ptr[u]
    es = np.empty(cap, np.int32)
    ed = np.empty(cap, np.int32)
    ew = np.empty(cap, np.float32)
    ef = np.empty(cap, np.uint8)
    m = 0
    for u in range(n):
        if not keep[u]:
            continue
        for k in range(ptr[u], ptr[u + 1]):
            prev = u
            cur = nbr[k]
            t = np.float64(t_out[k])
            f = fla[k]
            steps = 0
            while not keep[cur]:
                a = ptr[cur]
                j = a + 1 if nbr[a] == prev else a
                t += t_out[j]
                f = f & fla[j]
                prev = cur
                cur = nbr[j]
                steps += 1
                if steps > n:  # izolovaný cyklus (nemělo by nastat)
                    break
            if keep[cur] and cur != u and t < np.inf:
                es[m] = u
                ed[m] = cur
                ew[m] = t
                ef[m] = f
                m += 1
    return es[:m], ed[:m], ew[:m], ef[:m]


def contract(n, src, dst, w, x, y, max_len, force_keep=None, edge_flag=None):
    """Vrátí (ponechané uzly, src, dst, w, příznak) - indexy hran jsou do pole ponechaných uzlů.
    Příznak hrany (např. chodník) se přes řetězec skládá jako AND."""
    ptr, nbr, t_out, ln, fla = undirected_adjacency(n, src, dst, w, x, y, edge_flag)
    deg = np.diff(ptr)
    keep = deg != 2
    if force_keep is not None:
        keep |= force_keep
    keep = _plan_keep(ptr, nbr, ln, keep.copy(), float(max_len))
    es, ed, ew, ef = _emit(ptr, nbr, t_out, keep, fla)
    del ptr, nbr, t_out, ln, fla
    kept = np.flatnonzero(keep).astype(np.int32)
    remap = np.full(n, -1, np.int32)
    remap[kept] = np.arange(len(kept), dtype=np.int32)
    es, ed = remap[es], remap[ed]
    # paralelní hrany -> minimum
    o = np.lexsort((ew, ed, es))
    es, ed, ew, ef = es[o], ed[o], ew[o], ef[o]
    first = np.ones(len(es), bool)
    first[1:] = (es[1:] != es[:-1]) | (ed[1:] != ed[:-1])
    return kept, es[first], ed[first], ew[first], ef[first]
