"""RAPTOR (Delling a kol., 2012) - nejdřívější příjezd na všechny zastávky, numba.

Kolo k = nejvýše k jízd. Přestup (k >= 2) vyžaduje rezervu `slack[s]` na zastávce
nástupu - první nástup po příchodu pěšky ji nemá (docházka se počítá přesně po síti).
Mezi jízdami je nejvýš jeden pěší přestup (`fp_*`) a vede od příjezdu vozidlem.
Proto má zastávka dva štítky: nejlepší příjezd vůbec (pro nástup a výsledek) a nejlepší
příjezd vozidlem (pro pěší přestup) - horší příjezd vozidlem se pořád hodí, když na
zastávku vede rychlejší pěší přestup, ze kterého se dál pěšky nesmí.
Příjezd, který nepřekoná docházku pěšky z výchozího bodu, se zahodí (pěšky je to dřív
a docházka je nejkratší chůze, takže pokrývá i přestup dál).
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
    """Vrací (tau_star, rounds): nejlepší příjezd na zastávky a počet jízd, které k němu vedou
    (0 = jen docházka pěšky)."""
    INF = np.int32(2 ** 30)
    n_pat = pat_trip_ptr.shape[0] - 1
    tau_prev = np.full(n_stops, INF, np.int32)
    tau_star = np.full(n_stops, INF, np.int32)
    veh_star = np.full(n_stops, INF, np.int32)
    walk = np.full(n_stops, INF, np.int32)
    rounds = np.full(n_stops, -1, np.int8)
    marked = np.zeros(n_stops, np.bool_)
    for i in range(access_stops.shape[0]):
        s = access_stops[i]
        t = np.int32(t0 + access_times[i])
        if t < tau_prev[s] and t <= max_time:
            tau_prev[s] = t
            tau_star[s] = t
            walk[s] = t
            rounds[s] = 0
            marked[s] = True

    pat_first = np.full(n_pat, np.int32(1 << 30), np.int32)
    pat_queue = np.empty(n_pat, np.int64)
    new_marked = np.zeros(n_stops, np.bool_)
    fp_marked = np.zeros(n_stops, np.bool_)
    veh = np.empty(n_stops, np.int32)        # příjezd vozidlem v tomto kole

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
                    if st_alight[idx] and a < veh_star[s] and a < walk[s] and a <= max_time:
                        veh_star[s] = a
                        veh[s] = a
                        fp_marked[s] = True
                        any_new = True
                        if a < tau_star[s]:
                            tau_cur[s] = a
                            tau_star[s] = a
                            rounds[s] = k
                            new_marked[s] = True
                tp = tau_prev[s]
                if tp < INF:
                    ready = tp + (slack[s] if k > 1 else 0)
                    if trip < 0 or ready <= st_dep[trip_st_ptr[trip] + pos]:
                        nt = _earliest_trip(pat_trip_ptr, trip_st_ptr, st_dep, st_board, p, pos, ready)
                        if nt >= 0 and (trip < 0 or nt < trip):
                            trip = nt
        if not any_new:
            break
        # pěší přestupy od příjezdů vozidlem v tomto kole
        for s in range(n_stops):
            if not fp_marked[s]:
                continue
            fp_marked[s] = False
            base = veh[s]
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


@njit(cache=True, nogil=True)
def rraptor(deps, budget, access_stops, access_times, n_stops, max_rounds,
            sp_ptr, sp_pat, sp_pos, pat_stop_ptr, pat_stops, pat_trip_ptr,
            trip_st_ptr, st_arr, st_dep, st_board, st_alight,
            fp_ptr, fp_to, fp_time, slack):
    """Range RAPTOR (Delling a kol., 2012): všechny odjezdy `deps` (vzestupně) najednou.

    Odjezdy se zpracují od posledního k prvnímu a štítky zůstávají - cesta pozdějším
    odjezdem jde i z dřívějšího (počká se), takže se přepočítá jen to, co se zlepší.
    Kolo k drží vlastní štítky (příjezd vůbec / vozidlem s 1..k jízdami) - zlepšení se
    propisuje do vyšších kol.

    Vrací rel[i, s] = příjezd na zastávku aspoň jednou jízdou - deps[i] (INF32 = nedosaženo
    v rozpočtu, nebo pěšky dřív) - pro každý odjezd totéž, co `raptor` u zastávek s rounds > 0.
    """
    INF = np.int32(2 ** 30)
    K = deps.shape[0]
    R = max_rounds
    n_pat = pat_trip_ptr.shape[0] - 1
    tau = np.full((R + 1, n_stops), INF, np.int32)    # příjezd vůbec (nástup, výsledek)
    vtau = np.full((R + 1, n_stops), INF, np.int32)   # příjezd vozidlem (pěší přestup)
    acc = np.full(n_stops, INF, np.int32)
    for i in range(access_stops.shape[0]):
        s = access_stops[i]
        if access_times[i] < acc[s]:
            acc[s] = access_times[i]
    out = np.full((K, n_stops), INF, np.int32)
    marked = np.zeros(n_stops, np.bool_)
    new_marked = np.zeros(n_stops, np.bool_)
    fp_marked = np.zeros(n_stops, np.bool_)
    veh = np.empty(n_stops, np.int32)
    seen = np.zeros(n_stops, np.bool_)       # zastávky, které někdy dostaly štítek
    seen_list = np.empty(n_stops, np.int64)
    n_seen = 0
    pat_first = np.full(n_pat, np.int32(1 << 30), np.int32)
    pat_queue = np.empty(n_pat, np.int64)

    for di in range(K - 1, -1, -1):
        t0 = deps[di]
        max_time = t0 + budget
        for i in range(access_stops.shape[0]):
            s = access_stops[i]
            if t0 + acc[s] <= max_time:
                marked[s] = True
        for k in range(1, R + 1):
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
                        if (st_alight[idx] and a < vtau[k, s] and a <= max_time
                                and (acc[s] == INF or a < t0 + acc[s])):
                            for j in range(k, R + 1):
                                if a < vtau[j, s]:
                                    vtau[j, s] = a
                            veh[s] = a
                            fp_marked[s] = True
                            any_new = True
                            if a < tau[k, s]:
                                for j in range(k, R + 1):
                                    if a < tau[j, s]:
                                        tau[j, s] = a
                                new_marked[s] = True
                                if not seen[s]:
                                    seen[s] = True
                                    seen_list[n_seen] = s
                                    n_seen += 1
                    if k == 1:
                        tp = t0 + acc[s] if acc[s] < INF else INF
                    else:
                        tp = tau[k - 1, s]
                    if tp < INF:
                        ready = tp + (slack[s] if k > 1 else 0)
                        if trip < 0 or ready <= st_dep[trip_st_ptr[trip] + pos]:
                            nt = _earliest_trip(pat_trip_ptr, trip_st_ptr, st_dep, st_board, p, pos, ready)
                            if nt >= 0 and (trip < 0 or nt < trip):
                                trip = nt
            if not any_new:
                break
            for s in range(n_stops):
                if not fp_marked[s]:
                    continue
                fp_marked[s] = False
                base = veh[s]
                for j in range(fp_ptr[s], fp_ptr[s + 1]):
                    s2 = fp_to[j]
                    t = base + fp_time[j]
                    if t < tau[k, s2] and t <= max_time and (acc[s2] == INF or t < t0 + acc[s2]):
                        for jj in range(k, R + 1):
                            if t < tau[jj, s2]:
                                tau[jj, s2] = t
                        marked[s2] = True
                        if not seen[s2]:
                            seen[s2] = True
                            seen_list[n_seen] = s2
                            n_seen += 1
            for s in range(n_stops):
                if new_marked[s]:
                    marked[s] = True
                    new_marked[s] = False
        for s in range(n_stops):
            marked[s] = False
        for i in range(n_seen):
            s = seen_list[i]
            a = tau[R, s]
            if a <= max_time and (acc[s] == INF or a < t0 + acc[s]):
                out[di, s] = a - t0
    return out
