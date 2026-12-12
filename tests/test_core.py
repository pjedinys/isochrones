import datetime as dt

import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra as sp_dijkstra

from izochrony.graph import dijkstra
from izochrony.gtfs import Timetable
from izochrony.raptor import raptor

H = 3600


def test_dijkstra_matches_scipy():
    rng = np.random.default_rng(1)
    n, m = 400, 2400
    u, v = rng.integers(0, n, m), rng.integers(0, n, m)
    w = rng.uniform(1, 50, m)
    keep = u != v
    g = csr_matrix((w[keep], (u[keep], v[keep])), shape=(n, n))
    g.sum_duplicates()
    # scipy bere u duplicit součet - pro srovnání použijeme jen unikátní dvojice
    ref = sp_dijkstra(g, indices=[0, 5], min_only=True, limit=120)
    dist = np.full(n, np.inf)
    vis = dijkstra(g.indptr.astype(np.int64), g.indices.astype(np.int32), g.data.astype(np.float64),
                   np.array([0, 5], np.int64), np.array([0.0, 0.0]), 120.0, dist)
    assert np.allclose(np.where(np.isfinite(ref), ref, -1), np.where(np.isfinite(dist), dist, -1))
    assert set(vis.tolist()) == set(np.flatnonzero(np.isfinite(dist)).tolist())


def test_dijkstra_initial_times():
    # 0 -> 1 -> 2, druhý zdroj ve 2 s pozdějším startem
    g = csr_matrix((np.array([10.0, 10.0]), (np.array([0, 1]), np.array([1, 2]))), shape=(3, 3))
    dist = np.full(3, np.inf)
    dijkstra(g.indptr.astype(np.int64), g.indices.astype(np.int32), g.data, np.array([0, 2], np.int64),
             np.array([0.0, 25.0]), 100.0, dist)
    assert dist.tolist() == [0.0, 10.0, 20.0]


class FakeFeed:
    """Minimální feed: trips = [(stops, arr, dep, pick, drop)], vše jezdí v den 0."""

    def __init__(self, n_stops, trips, min_transfer=None):
        self.n_stops = n_stops
        self.stop_min_transfer = np.zeros(n_stops, np.int32) if min_transfer is None else min_transfer
        st_stop, st_arr, st_dep, pick, drop, ptr = [], [], [], [], [], [0]
        for t in trips:
            stops, arr, dep = t[0], t[1], t[2]
            st_stop += stops
            st_arr += arr
            st_dep += dep
            pick += t[3] if len(t) > 3 else [0] * len(stops)
            drop += t[4] if len(t) > 4 else [0] * len(stops)
            ptr.append(len(st_stop))
        self.st_stop = np.array(st_stop, np.int32)
        self.st_arr = np.array(st_arr, np.int32)
        self.st_dep = np.array(st_dep, np.int32)
        self.st_pick = np.array(pick, np.int8)
        self.st_drop = np.array(drop, np.int8)
        self.trip_ptr = np.array(ptr, np.int64)
        self.trip_service = np.zeros(len(trips), np.int32)
        self.trip_route = np.arange(len(trips), dtype=np.int32)
        self.day0 = dt.date(2026, 12, 11)

    def active_services(self, date):
        return np.array([date == self.day0])


def run(tt, access, t0, fp=None, rounds=4, budget=4 * H):
    n = tt.n_stops
    if fp is None:
        fp_ptr, fp_to, fp_time = np.zeros(n + 1, np.int64), np.zeros(0, np.int32), np.zeros(0, np.int32)
    else:
        fr = np.array([a for a, _, _ in fp], np.int64)
        fp_ptr = np.zeros(n + 1, np.int64)
        np.add.at(fp_ptr, fr + 1, 1)
        fp_ptr = np.cumsum(fp_ptr)
        o = np.argsort(fr, kind="stable")
        fp_to = np.array([b for _, b, _ in fp], np.int32)[o]
        fp_time = np.array([c for _, _, c in fp], np.int32)[o]
    stops = np.array([s for s, _ in access], np.int64)
    times = np.array([t for _, t in access], np.int32)
    tau, r = raptor(np.int32(t0), np.int32(t0 + budget), stops, times, n, rounds, tt.sp_ptr, tt.sp_pat,
                    tt.sp_pos, tt.pat_stop_ptr, tt.pat_stops, tt.pat_trip_ptr, tt.trip_st_ptr, tt.st_arr,
                    tt.st_dep, tt.st_board, tt.st_alight, fp_ptr, fp_to, fp_time, tt.slack)
    return tau, r


T8 = 8 * H


def _net(min_transfer=None):
    # A=0 B=1 C=2 D=3 - linka 1: A->B->C (8:00, 8:10) - linka 2: B->D (8:06, 8:20)
    trips = [
        ([0, 1, 2], [T8, T8 + 300, T8 + 600], [T8, T8 + 300, T8 + 600]),
        ([0, 1, 2], [T8 + 600, T8 + 900, T8 + 1200], [T8 + 600, T8 + 900, T8 + 1200]),
        ([1, 3], [T8 + 360, T8 + 900], [T8 + 360, T8 + 900]),
        ([1, 3], [T8 + 1200, T8 + 1800], [T8 + 1200, T8 + 1800]),
    ]
    return Timetable.for_date(FakeFeed(4, trips, min_transfer), dt.date(2026, 12, 11))


def test_raptor_transfer_with_slack():
    tt = _net()
    assert tt.n_patterns == 2
    tau, r = run(tt, [(0, 0)], T8 - 120)
    assert tau[1] == T8 + 300 and tau[2] == T8 + 600
    assert tau[3] == T8 + 900 and r[3] == 2  # přestup 60 s rezervy stačí na spoj 8:06


def test_raptor_min_transfer_time_misses_connection():
    tt = _net(min_transfer=np.array([0, 120, 0, 0], np.int32))
    tau, _ = run(tt, [(0, 0)], T8 - 120)
    assert tau[3] == T8 + 1800  # 120 s na B -> spoj 8:06 ujede, až 8:20


def test_raptor_footpath_and_rounds():
    tt = _net()
    # pěší přestup C -> D 3 min - s 1 kolem nelze D dosáhnout vozidlem z B
    tau, r = run(tt, [(0, 0)], T8 - 120, fp=[(2, 3, 180)], rounds=1)
    assert tau[3] == T8 + 600 + 180 and r[3] == 1


def test_raptor_no_pickup_respected():
    trips = [([0, 1, 2], [T8, T8 + 300, T8 + 600], [T8, T8 + 300, T8 + 600], [0, 1, 0], [0, 0, 0])]
    tt = Timetable.for_date(FakeFeed(3, trips), dt.date(2026, 12, 11))
    tau, _ = run(tt, [(1, 0)], T8)  # na B se nesmí nastoupit
    assert tau[2] >= 2 ** 30


def test_overtaking_split_and_express_found():
    # osobák 8:00 A->C za 30 min, rychlík 8:05 A->C za 10 min (předjíždí) - stejné zastávky
    trips = [([0, 1, 2], [T8, T8 + 900, T8 + 1800], [T8, T8 + 900, T8 + 1800]),
             ([0, 1, 2], [T8 + 300, T8 + 600, T8 + 900], [T8 + 300, T8 + 600, T8 + 900])]
    tt = Timetable.for_date(FakeFeed(3, trips), dt.date(2026, 12, 11))
    assert tt.n_patterns == 2
    tau, _ = run(tt, [(0, 0)], T8 - 60)
    assert tau[2] == T8 + 900


def test_after_midnight_trip_from_previous_day():
    # spoj dne D jede 24:30 -> 24:50 - v jízdním řádu dne D+1 musí být 00:30 -> 00:50
    trips = [([0, 1], [24 * H + 1800, 24 * H + 3000], [24 * H + 1800, 24 * H + 3000])]
    feed = FakeFeed(2, trips)
    tt = Timetable.for_date(feed, feed.day0 + dt.timedelta(days=1))
    tau, _ = run(tt, [(0, 0)], 1800 - 60)
    assert tau[1] == 3000
    # a v jízdním řádu dne D zůstává ve 24:30
    tt0 = Timetable.for_date(feed, feed.day0)
    tau0, _ = run(tt0, [(0, 0)], 24 * H)
    assert tau0[1] == 24 * H + 3000
