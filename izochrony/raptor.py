"""RAPTOR (Delling a kol., 2012) – nejdřívější příjezd na všechny zastávky, numba.

Kolo k = nejvýše k jízd. Přestup (k >= 2) vyžaduje rezervu `slack[s]` na zastávce
nástupu; první nástup po příchodu pěšky ji nemá (docházka se počítá přesně po síti).
Pěší přestupy mezi zastávkami (`fp_*`) se relaxují jen ze zastávek, kam se v kole
přijelo vozidlem (jedna pěší chůze mezi jízdami).
"""
from __future__ import annotations

import numpy as np
from numba import njit

INF32 = np.int32(2 ** 30)


@njit(cache=True, nogil=True)
def _earliest_trip(pat_trip_ptr, trip_st_ptr, st_dep, st_board, p, pos, ready):
    """Index prvního spoje vzoru p, který z pozice pos odjíždí v čase >= ready a smí se nastoupit."""
    lo = pat_trip_ptr[p]
    hi = pat_trip_ptr[p + 1]
    a, b = lo, hi
    while a < b:  # odjezdy v rámci vzoru jsou neklesající (vzor bez předjíždění)
        mid = (a + b) // 2
        if st_dep[trip_st_ptr[mid] + pos] < ready:
            a = mid + 1
        else:
            b = mid
    t = a
    while t < hi:
        if st_board[trip_st_ptr[t] + pos]:
            return t
        t += 1
    return -1


@njit(cache=True, nogil=True)
def raptor(t0, max_time, access_stops, access_times, n_stops, max_rounds,
           sp_ptr, sp_pat, sp_pos, pat_stop_ptr, pat_stops, pat_trip_ptr,
           trip_st_ptr, st_arr, st_dep, st_board, st_alight,
           fp_ptr, fp_to, fp_time, slack):
    """Vrací (tau_star, rounds): nejlepší příjezd na zastávky a počet jízd, které k němu vedou."""
    INF = np.int32(2 ** 30)
    n_pat = pat_trip_ptr.shape[0] - 1
    tau_prev = np.full(n_stops, INF, np.int32)
    tau_star = np.full(n_stops, INF, np.int32)
    rounds = np.full(n_stops, -1, np.int8)
    marked = np.zeros(n_stops, np.bool_)
    for i in range(access_stops.shape[0]):
        s = access_stops[i]
        t = np.int32(t0 + access_times[i])
        if t < tau_prev[s] and t <= max_time:
            tau_prev[s] = t
            tau_star[s] = t
            rounds[s] = 0
            marked[s] = True

    pat_first = np.full(n_pat, np.int32(1 << 30), np.int32)
    pat_queue = np.empty(n_pat, np.int64)
    new_marked = np.zeros(n_stops, np.bool_)

    for k in range(1, max_rounds + 1):
        nq = 0
        for s in range(n_stops):
            if not marked[s]:
                continue
            marked[s] = False
            for j in range(sp_ptr[s], sp_ptr[s + 1]):
                p = sp_pat[j]
                pos = sp_pos[j]
                if pat_first[p] == (1 << 30):
                    pat_queue[nq] = p
                    nq += 1
                    pat_first[p] = pos
                elif pos < pat_first[p]:
                    pat_first[p] = pos
        if nq == 0:
            break
        tau_cur = tau_prev.copy()
        any_new = False
        for qi in range(nq):
            p = pat_queue[qi]
            start = pat_first[p]
            pat_first[p] = np.int32(1 << 30)
            ps0 = pat_stop_ptr[p]
            n = pat_stop_ptr[p + 1] - ps0
            trip = -1
            for pos in range(start, n):
                s = pat_stops[ps0 + pos]
                if trip >= 0:
                    idx = trip_st_ptr[trip] + pos
                    a = st_arr[idx]
                    if st_alight[idx] and a < tau_star[s] and a <= max_time:
                        tau_cur[s] = a
                        tau_star[s] = a
                        rounds[s] = k
                        new_marked[s] = True
                        any_new = True
                tp = tau_prev[s]
                if tp < INF:
                    ready = tp + (slack[s] if k > 1 else 0)
                    if trip < 0 or ready <= st_dep[trip_st_ptr[trip] + pos]:
                        nt = _earliest_trip(pat_trip_ptr, trip_st_ptr, st_dep, st_board, p, pos, ready)
                        if nt >= 0 and (trip < 0 or nt < trip):
                            trip = nt
        if not any_new:
            break
        # pěší přestupy ze zastávek dosažených v tomto kole vozidlem
        for s in range(n_stops):
            if not new_marked[s]:
                continue
            base = tau_cur[s]
            for j in range(fp_ptr[s], fp_ptr[s + 1]):
                s2 = fp_to[j]
                t = base + fp_time[j]
                if t < tau_star[s2] and t <= max_time:
                    tau_cur[s2] = t
                    tau_star[s2] = t
                    rounds[s2] = k
                    marked[s2] = True
        for s in range(n_stops):
            if new_marked[s]:
                marked[s] = True
                new_marked[s] = False
        tau_prev = tau_cur
    return tau_star, rounds
