"""Range RAPTOR musí pro každý odjezd dát totéž co samostatný RAPTOR (náhodné jízdní řády)."""
import datetime as dt

import numpy as np
import pytest
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra as sp_dijkstra

from izochrony.gtfs import Timetable
from izochrony.raptor import raptor, rraptor
from izochrony.transit import departure_times
from tests.test_core import FakeFeed

H = 3600
INF32 = 2 ** 30


def _random_net(rng, n_stops=40, n_routes=18):
    trips = []
    for _ in range(n_routes):
        L = int(rng.integers(3, 9))
        stops = [int(s) for s in rng.choice(n_stops, L, replace=False)]
        hops = rng.integers(60, 600, L - 1)
        dwell = rng.integers(0, 60, L)
        first = 7 * H + int(rng.integers(0, 1800))
        head = int(rng.integers(120, 1200))
        for j in range(int(rng.integers(2, 10))):
            t = first + j * head + int(rng.integers(-60, 60))   # občas předjíždění -> rozdělení vzoru
            arr, dep = [], []
            for i in range(L):
                arr.append(t)
                t += int(dwell[i])
                dep.append(t)
                if i < L - 1:
                    t += int(hops[i])
            pick = [int(rng.random() < 0.1) for _ in range(L)]
            drop = [int(rng.random() < 0.1) for _ in range(L)]
            trips.append((stops, arr, dep, pick, drop))
    mt = rng.integers(0, 180, n_stops).astype(np.int32)
    tt = Timetable.for_date(FakeFeed(n_stops, trips, mt), dt.date(2026, 12, 11))
    fp = {}
    for _ in range(n_stops):
        a, b = (int(x) for x in rng.choice(n_stops, 2, replace=False))
        fp[(a, b)] = fp[(b, a)] = int(rng.integers(30, 400))
    fr = np.array([k[0] for k in fp], np.int64)
    o = np.argsort(fr, kind="stable")
    fp_ptr = np.cumsum(np.r_[0, np.bincount(fr, minlength=n_stops)]).astype(np.int64)
    fp_to = np.array([k[1] for k in fp], np.int32)[o]
    fp_time = np.array(list(fp.values()), np.int32)[o]
    return tt, fp_ptr, fp_to, fp_time


def _args(tt, fp_ptr, fp_to, fp_time):
    return (tt.sp_ptr, tt.sp_pat, tt.sp_pos, tt.pat_stop_ptr, tt.pat_stops, tt.pat_trip_ptr, tt.trip_st_ptr,
            tt.st_arr, tt.st_dep, tt.st_board, tt.st_alight, fp_ptr, fp_to, fp_time, tt.slack)


@pytest.mark.parametrize("seed", range(40))
def test_rraptor_equals_raptor_per_departure(seed):
    rng = np.random.default_rng(seed)
    tt, fp_ptr, fp_to, fp_time = _random_net(rng)
    n = tt.n_stops
    # docházka jako ve skutečnosti: nejkratší chůze, tedy konzistentní s pěšími přestupy
    # (acc[s2] <= acc[s] + přestup) - jinak by i samostatný RAPTOR nebyl monotónní v čase odjezdu
    seeds = rng.choice(n, int(rng.integers(1, 5)), replace=False)
    g = csr_matrix((fp_time.astype(float), fp_to, fp_ptr), shape=(n, n))
    d = sp_dijkstra(g, indices=seeds, min_only=True) + rng.integers(0, 300)
    budget = int(rng.integers(20, 120)) * 60
    acc_s = np.flatnonzero(np.isfinite(d) & (d <= budget)).astype(np.int64)
    acc_t = np.round(d[acc_s]).astype(np.int32)
    rounds = int(rng.integers(1, 6))
    deps = np.array(departure_times(7 * H + int(rng.integers(0, 3600)), int(rng.integers(0, 40)) * 60), np.int32)
    rel = rraptor(deps, np.int32(budget), acc_s, acc_t, n, rounds, *_args(tt, fp_ptr, fp_to, fp_time))
    for i, t0 in enumerate(deps):
        tau, r = raptor(np.int32(t0), np.int32(t0 + budget), acc_s, acc_t, n, rounds,
                        *_args(tt, fp_ptr, fp_to, fp_time))
        want = np.where((tau < INF32) & (r > 0), tau - t0, INF32)
        assert np.array_equal(rel[i], want), (seed, i, np.flatnonzero(rel[i] != want))


def test_departure_times():
    assert departure_times(28800, 0) == [28800]
    assert departure_times(28800, 600) == [28800 + 60 * i for i in range(10)]
    d = departure_times(28800, 7200)   # 2 h -> krok 4 min, 30 odjezdů
    assert len(d) == 30 and d[1] - d[0] == 240 and d[-1] < 28800 + 7200
