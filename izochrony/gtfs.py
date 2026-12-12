"""GTFS (PID) -> kompaktní pole a jízdní řád pro konkrétní den ve tvaru pro RAPTOR.

prepare(): jednorázově rozparsuje zip do data/gtfs/<feed>/feed.npz (~ sekundy načtení).
Timetable.for_date(): vybere spoje platné v daný den (calendar + calendar_dates),
přidá spoje z předchozího dne po půlnoci (časy > 24:00) a ranní spoje dne
následujícího, seskupí je do vzorů (stejná posloupnost zastávek) a rozdělí vzory,
kde by se spoje předjížděly (RAPTOR předpokládá, že se nepředjíždějí).
"""
from __future__ import annotations

import datetime as dt
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

from . import config as C

DAY = 86400
TRANSFER_SLACK_S = 60          # minimální rezerva na přestup
NEXT_DAY_CUTOFF_S = 6 * 3600   # z následujícího dne bereme spoje odjíždějící do 6:00


def _hms(s: pd.Series) -> np.ndarray:
    parts = s.str.split(":", expand=True).astype(np.int32)
    return (parts[0] * 3600 + parts[1] * 60 + parts[2]).to_numpy(np.int32)


def base_route_type(t) -> np.ndarray:
    """Rozšířené typy GTFS (100-1499) na základní: 800 trolejbus -> 11, 900 tram -> 0 ap."""
    t = np.asarray(pd.to_numeric(t, errors="coerce"), float)
    out = t.copy()
    for lo, hi, base in ((100, 200, 2), (200, 300, 3), (400, 500, 1), (700, 800, 3), (800, 900, 11),
                         (900, 1000, 0), (1000, 1100, 4), (1300, 1400, 6), (1400, 1500, 7)):
        out[(t >= lo) & (t < hi)] = base
    return out.astype(np.int16)


def _u(a) -> np.ndarray:
    return np.asarray(pd.Series(a).fillna("").astype(str).to_numpy(), dtype=str)


def prepare(zip_path: Path = C.PID_GTFS_ZIP, feed: str = "pid", route_filter=None) -> Path:
    """route_filter(routes DataFrame) -> bool maska linek, které zůstanou (spoje ostatních se vynechají)."""
    out = C.GTFS_DIR / feed
    out.mkdir(parents=True, exist_ok=True)
    z = zipfile.ZipFile(zip_path)

    def rd(name, **kw):
        return pd.read_csv(z.open(name), encoding="utf-8-sig", low_memory=False, **kw)

    stops = rd("stops.txt", dtype={"stop_id": str, "parent_station": str, "stop_name": str})
    routes = rd("routes.txt", dtype={"route_id": str, "route_short_name": str, "route_color": str})
    trips = rd("trips.txt", dtype={"route_id": str, "service_id": str, "trip_id": str},
               usecols=["route_id", "service_id", "trip_id"])
    st = rd("stop_times.txt",
            usecols=["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                     "pickup_type", "drop_off_type"],
            dtype={"trip_id": str, "stop_id": str, "arrival_time": str, "departure_time": str})
    cal = rd("calendar.txt", dtype={"service_id": str})
    cdates = rd("calendar_dates.txt", dtype={"service_id": str})
    transfers = rd("transfers.txt", dtype={"from_stop_id": str, "to_stop_id": str})
    feed_info = rd("feed_info.txt", dtype=str) if "feed_info.txt" in z.namelist() else None
    if feed_info is None:   # např. IDS JMK: platnost z kalendáře
        dates = pd.concat([cal["start_date"], cal["end_date"], cdates["date"]]).astype(int)
        feed_info = pd.DataFrame({"feed_start_date": [str(dates.min())], "feed_end_date": [str(dates.max())]})
    routes["route_type"] = base_route_type(routes["route_type"])
    if route_filter is not None:
        keep = np.asarray(route_filter(routes), bool)
        routes = routes[keep].reset_index(drop=True)
        trips = trips[trips["route_id"].isin(routes["route_id"])].reset_index(drop=True)

    # zastávky: jen ty, které se v jízdních řádech vyskytují
    used = pd.Index(st["stop_id"].unique())
    stops = stops[stops["stop_id"].isin(used)].reset_index(drop=True)
    stop_idx = pd.Series(np.arange(len(stops)), index=stops["stop_id"])

    route_idx = pd.Series(np.arange(len(routes)), index=routes["route_id"])
    services = pd.Index(sorted(set(trips["service_id"]) | set(cal["service_id"]) | set(cdates["service_id"])))
    trip_idx = pd.Series(np.arange(len(trips)), index=trips["trip_id"])

    st["t"] = trip_idx.reindex(st["trip_id"]).to_numpy()
    st = st.dropna(subset=["t"])
    st = st.sort_values(["t", "stop_sequence"], kind="stable")
    st_trip = st["t"].to_numpy(np.int32)
    st_stop = stop_idx.reindex(st["stop_id"]).to_numpy(np.int32)
    arr = st["arrival_time"].fillna(st["departure_time"])
    dep = st["departure_time"].fillna(st["arrival_time"])
    st_arr = _hms(arr)
    st_dep = _hms(dep)
    st_pick = st["pickup_type"].fillna(0).to_numpy(np.int8)
    st_drop = st["drop_off_type"].fillna(0).to_numpy(np.int8)

    trip_ptr = np.zeros(len(trips) + 1, np.int64)
    np.add.at(trip_ptr, st_trip.astype(np.int64) + 1, 1)
    trip_ptr = np.cumsum(trip_ptr)

    days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    cal_svc = services.get_indexer(cal["service_id"]).astype(np.int32)
    cal_days = cal[days].to_numpy(np.int8)
    cal_start = cal["start_date"].to_numpy(np.int32)
    cal_end = cal["end_date"].to_numpy(np.int32)
    cd_svc = services.get_indexer(cdates["service_id"]).astype(np.int32)
    cd_date = cdates["date"].to_numpy(np.int32)
    cd_type = cdates["exception_type"].to_numpy(np.int8)

    # minimální přestupní doba na téže zastávce (transfer_type 2)
    min_tr = np.zeros(len(stops), np.int32)
    t2 = transfers[(transfers["transfer_type"] == 2) & (transfers["from_stop_id"] == transfers["to_stop_id"])]
    for sid, mt in zip(t2["from_stop_id"], t2["min_transfer_time"].fillna(0)):
        if sid in stop_idx.index:
            min_tr[stop_idx[sid]] = max(min_tr[stop_idx[sid]], int(mt))

    np.savez_compressed(
        out / "feed.npz",
        stop_id=_u(stops["stop_id"]), stop_name=_u(stops["stop_name"]),
        stop_lat=stops["stop_lat"].to_numpy(float), stop_lon=stops["stop_lon"].to_numpy(float),
        stop_parent=_u(stops.get("parent_station")), stop_min_transfer=min_tr,
        route_id=_u(routes["route_id"]), route_short=_u(routes["route_short_name"]),
        route_type=routes["route_type"].to_numpy(np.int16), route_color=_u(routes.get("route_color")),
        trip_id=_u(trips["trip_id"]),
        trip_route=route_idx.reindex(trips["route_id"]).to_numpy(np.int32),
        trip_service=services.get_indexer(trips["service_id"]).astype(np.int32),
        trip_ptr=trip_ptr, st_stop=st_stop, st_arr=st_arr, st_dep=st_dep,
        st_pick=st_pick, st_drop=st_drop,
        service_id=_u(services), cal_svc=cal_svc, cal_days=cal_days, cal_start=cal_start,
        cal_end=cal_end, cd_svc=cd_svc, cd_date=cd_date, cd_type=cd_type,
        feed_start=np.int32(feed_info["feed_start_date"].iloc[0]),
        feed_end=np.int32(feed_info["feed_end_date"].iloc[0]),
    )
    print(f"GTFS {feed}: {len(stops):,} zastávek, {len(trips):,} spojů, {len(st_trip):,} zastavení, "
          f"platnost {feed_info['feed_start_date'].iloc[0]}-{feed_info['feed_end_date'].iloc[0]}")
    return out / "feed.npz"


MERGED_FEED = "cz"

# Sloučení PID + CIS JŘ bez duplicit: linky integrované do PID (kód systému 30001 v cis_ids)
# bere PID ze svých dat - vlaky naopak z CIS JŘ (celostátně, i odřeknutí), PID vlaky se vynechají.
PID_SYSTEM_ID = "30001"


# integrované systémy s vlastními (podrobnějšími) daty: kód systému v CIS JŘ -> feed
INTEGRATED_SYSTEMS = {PID_SYSTEM_ID: "pid", "30621": "idsjmk"}


def cis_without(system_ids):
    """Filtr CIS JŘ: vynechat linky systémů, které bereme z jejich vlastních dat."""
    pat = "|".join(system_ids)

    def keep(routes):
        ids = routes["cis_ids"].fillna("") if "cis_ids" in routes else pd.Series("", index=routes.index)
        return ~ids.str.contains(rf"(?:^|[;,| ])(?:{pat})(?:$|[;,| ])")
    return keep


cis_without_pid = cis_without([PID_SYSTEM_ID])


def without_rail(routes):
    """Vlaky bereme z CIS JŘ (celostátně, i odřeknutí) - z regionálních feedů je vynechat."""
    return routes["route_type"].astype(int) != 2


pid_without_rail = without_rail


def merge(feeds: list[str], out_feed: str = MERGED_FEED) -> Path:
    """Spojí připravené feedy do jednoho (id s předponou zdroje, posunuté indexy).

    Platnost = průnik platností (v každém dni musí být k dispozici všechny zdroje).
    Přestupy mezi zdroji (např. vlak z celostátních dat -> tramvaj PID) vzniknou samy
    pěšími přestupy mezi blízkými zastávkami.
    """
    parts = [np.load(C.GTFS_DIR / f / "feed.npz") for f in feeds]
    out: dict[str, list] = {}
    n_stops = n_routes = n_trips = n_svc = n_st = 0
    for name, z in zip(feeds, parts):
        def add(key, val):
            out.setdefault(key, []).append(val)
        pre = f"{name}:"
        add("stop_id", np.char.add(pre, z["stop_id"]))
        for k in ("stop_name", "stop_lat", "stop_lon", "stop_min_transfer", "route_short", "route_type",
                  "route_color", "st_arr", "st_dep", "st_pick", "st_drop", "cal_days", "cal_start", "cal_end",
                  "cd_date", "cd_type"):
            add(k, z[k])
        parent = z["stop_parent"]
        add("stop_parent", np.where(parent != "", np.char.add(pre, parent), ""))
        add("route_id", np.char.add(pre, z["route_id"]))
        add("trip_id", np.char.add(pre, z["trip_id"]))
        add("service_id", np.char.add(pre, z["service_id"]))
        add("trip_route", z["trip_route"] + n_routes)
        add("trip_service", z["trip_service"] + n_svc)
        add("st_stop", z["st_stop"] + n_stops)
        add("trip_ptr", (z["trip_ptr"] if n_trips == 0 else z["trip_ptr"][1:]) + n_st)
        add("cal_svc", z["cal_svc"] + n_svc)
        add("cd_svc", z["cd_svc"] + n_svc)
        n_stops += len(z["stop_id"])
        n_routes += len(z["route_id"])
        n_trips += len(z["trip_id"])
        n_svc += len(z["service_id"])
        n_st += len(z["st_stop"])
    merged = {k: np.concatenate(v) for k, v in out.items()}
    merged["feed_start"] = np.int32(max(int(z["feed_start"]) for z in parts))
    merged["feed_end"] = np.int32(min(int(z["feed_end"]) for z in parts))
    if merged["feed_start"] > merged["feed_end"]:
        raise RuntimeError(f"feedy {feeds} nemají společné období platnosti")
    d = C.GTFS_DIR / out_feed
    d.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(d / "feed.npz", **merged)
    print(f"GTFS {out_feed} = {' + '.join(feeds)}: {n_stops:,} zastávek, {n_trips:,} spojů, {n_st:,} zastavení, "
          f"platnost {int(merged['feed_start'])}-{int(merged['feed_end'])}")
    return d / "feed.npz"


def default_feed() -> str:
    """Sloučený celostátní feed, pokud je připravený, jinak samotné PID."""
    return MERGED_FEED if (C.GTFS_DIR / MERGED_FEED / "feed.npz").exists() else "pid"


class Feed:
    def __init__(self, feed: str | None = None):
        feed = feed or default_feed()
        self.name = feed
        z = np.load(C.GTFS_DIR / feed / "feed.npz")
        for k in z.files:
            setattr(self, k, z[k])
        self.n_stops = len(self.stop_id)

    def active_services(self, date: dt.date) -> np.ndarray:
        d = int(date.strftime("%Y%m%d"))
        wd = date.weekday()
        on = np.zeros(len(self.service_id), bool)
        m = (self.cal_start <= d) & (d <= self.cal_end) & (self.cal_days[:, wd] == 1)
        on[self.cal_svc[m]] = True
        e = self.cd_date == d
        on[self.cd_svc[e & (self.cd_type == 1)]] = True
        on[self.cd_svc[e & (self.cd_type == 2)]] = False
        return on

    def valid_range(self) -> tuple[dt.date, dt.date]:
        f = lambda v: dt.datetime.strptime(str(int(v)), "%Y%m%d").date()
        return f(self.feed_start), f(self.feed_end)


@dataclass
class Timetable:
    date: dt.date
    n_stops: int
    pat_stop_ptr: np.ndarray
    pat_stops: np.ndarray
    pat_trip_ptr: np.ndarray
    pat_route: np.ndarray
    trip_st_ptr: np.ndarray
    trip_gtfs: np.ndarray
    st_arr: np.ndarray
    st_dep: np.ndarray
    st_board: np.ndarray
    st_alight: np.ndarray
    sp_ptr: np.ndarray
    sp_pat: np.ndarray
    sp_pos: np.ndarray
    slack: np.ndarray

    @property
    def n_patterns(self) -> int:
        return len(self.pat_route)

    @property
    def n_trips(self) -> int:
        return len(self.trip_gtfs)

    @classmethod
    def for_date(cls, feed: Feed, date: dt.date) -> "Timetable":
        chosen = []  # (gtfs trip, offset s)
        for off in (-1, 0, 1):
            on = feed.active_services(date + dt.timedelta(days=off))
            tr = np.flatnonzero(on[feed.trip_service])
            first = feed.st_dep[feed.trip_ptr[tr]]
            last = feed.st_arr[feed.trip_ptr[tr + 1] - 1]
            if off == -1:
                tr = tr[last >= DAY]
            elif off == 1:
                tr = tr[first < NEXT_DAY_CUTOFF_S]
            chosen.append(np.column_stack([tr, np.full(len(tr), off * DAY)]))
        chosen = np.concatenate(chosen)

        # vzor = posloupnost zastávek + kde se smí nastoupit/vystoupit: ve vzoru pak platí,
        # že nejdřívější spoj, na který se dá nastoupit, je nejlepší pro každý výstup dál
        groups: dict[tuple, list[int]] = {}
        ptr = feed.trip_ptr
        for i, (t, _) in enumerate(chosen):
            sl = slice(ptr[t], ptr[t + 1])
            key = (feed.st_stop[sl].tobytes(), (feed.st_pick[sl] != 1).tobytes(), (feed.st_drop[sl] != 1).tobytes())
            groups.setdefault(key, []).append(i)

        pat_stops, pat_stop_ptr, pat_trip_ptr, pat_route = [], [0], [0], []
        trip_gtfs, trip_st_ptr = [], [0]
        arr_l, dep_l, board_l, alight_l = [], [], [], []
        for key, members in groups.items():
            stops = np.frombuffer(key[0], np.int32)
            n = len(stops)
            if n < 2:
                continue
            rows = []
            for i in members:
                t, off = chosen[i]
                a = feed.st_arr[ptr[t]:ptr[t + 1]] + off
                d = feed.st_dep[ptr[t]:ptr[t + 1]] + off
                rows.append((d[0], t, a, d))
            rows.sort(key=lambda r: (r[0], r[1]))
            # rozdělení na podvzory bez předjíždění (greedy)
            subs: list[list] = []
            for r in rows:
                for sub in subs:
                    pa, pd_ = sub[-1][2], sub[-1][3]
                    if np.all(r[2] >= pa) and np.all(r[3] >= pd_):
                        sub.append(r)
                        break
                else:
                    subs.append([r])
            for sub in subs:
                pat_stops.append(stops)
                pat_stop_ptr.append(pat_stop_ptr[-1] + n)
                pat_route.append(feed.trip_route[sub[0][1]])
                for (_, t, a, d) in sub:
                    trip_gtfs.append(t)
                    arr_l.append(a)
                    dep_l.append(d)
                    board_l.append(feed.st_pick[ptr[t]:ptr[t + 1]] != 1)
                    alight_l.append(feed.st_drop[ptr[t]:ptr[t + 1]] != 1)
                    trip_st_ptr.append(trip_st_ptr[-1] + n)
                pat_trip_ptr.append(pat_trip_ptr[-1] + len(sub))

        pat_stops_a = np.concatenate(pat_stops).astype(np.int32)
        pat_stop_ptr_a = np.asarray(pat_stop_ptr, np.int64)
        n_pat = len(pat_route)
        pat_of = np.repeat(np.arange(n_pat, dtype=np.int32), np.diff(pat_stop_ptr_a))
        pos_of = (np.arange(len(pat_stops_a)) - np.repeat(pat_stop_ptr_a[:-1], np.diff(pat_stop_ptr_a))).astype(np.int32)
        o = np.argsort(pat_stops_a, kind="stable")
        sp_ptr = np.zeros(feed.n_stops + 1, np.int64)
        np.add.at(sp_ptr, pat_stops_a.astype(np.int64) + 1, 1)
        sp_ptr = np.cumsum(sp_ptr)
        slack = np.maximum(feed.stop_min_transfer, TRANSFER_SLACK_S).astype(np.int32)
        return cls(
            date=date, n_stops=feed.n_stops,
            pat_stop_ptr=pat_stop_ptr_a, pat_stops=pat_stops_a,
            pat_trip_ptr=np.asarray(pat_trip_ptr, np.int64), pat_route=np.asarray(pat_route, np.int32),
            trip_st_ptr=np.asarray(trip_st_ptr, np.int64), trip_gtfs=np.asarray(trip_gtfs, np.int32),
            st_arr=np.concatenate(arr_l).astype(np.int32), st_dep=np.concatenate(dep_l).astype(np.int32),
            st_board=np.concatenate(board_l), st_alight=np.concatenate(alight_l),
            sp_ptr=sp_ptr, sp_pat=pat_of[o], sp_pos=pos_of[o], slack=slack,
        )


@lru_cache(maxsize=2)
def load_feed(feed: str | None = None) -> Feed:
    return Feed(feed or default_feed())


@lru_cache(maxsize=4)
def timetable(date: dt.date, feed: str | None = None) -> Timetable:
    return Timetable.for_date(load_feed(feed or default_feed()), date)


if __name__ == "__main__":
    prepare()
