"""Výpočet dosažitelnosti z bodu a jeho výstupy.

compute()        -> Job: časy v uzlech sítě, uložené v LRU cache
lines_payload()  -> binární balík dosažených úseků ulic pro kreslení v prohlížeči
polygons()       -> GeoJSON plochy (export), počítá se až na vyžádání
"""
from __future__ import annotations

import datetime as dt
import gzip
import json
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from numba import njit

from . import config as C
from .graph import Graph, merc_scale
from .gtfs import default_feed, load_feed, timetable
from .polygons import isochrone_polygons
from .transit import TransitLinks, access_links, transit_times

MODES = ("walk", "bike", "car", "transit")
MAX_MINUTES = {"walk": 120, "bike": 120, "car": 180, "transit": 120}
# rastr pro export ploch: buňka a poloměr šíření mimo síť (m na zemi)
RASTER = {"walk": (15.0, 120.0), "bike": (25.0, 120.0), "car": (40.0, 300.0), "transit": (20.0, 120.0)}
NONE16 = 65535

_lock = threading.Lock()


@lru_cache(maxsize=8)
def graph(region: str, mode: str) -> Graph:
    t0 = time.time()
    g = Graph.load(region, mode)
    print(f"graf {region}/{mode}: {g.n:,} uzlů, {len(g.indices):,} hran ({time.time() - t0:.1f} s)", flush=True)
    return g


@lru_cache(maxsize=2)
def links(region: str) -> TransitLinks:
    return TransitLinks(graph(region, "walk"), load_feed(), C.GRAPH_DIR / region / "transit_links.npz")


@lru_cache(maxsize=2)
def _access_links(region: str, mode: str):
    return access_links(graph(region, mode), load_feed(), mode)


def _graph_ready(path) -> bool:
    """Graf v aktuálním formátu (s prostorovým indexem) - rozepsaný nebo starý soubor ne."""
    try:
        with np.load(path) as z:
            return "gi_ptr" in z.files
    except Exception:
        return False


def available(region: str) -> list[str]:
    d = C.GRAPH_DIR / region
    out = [m for m in ("walk", "bike", "car") if _graph_ready(d / f"{m}.npz")]
    if "walk" in out and (C.GTFS_DIR / default_feed() / "feed.npz").exists():
        out.append("transit")
    return out


@dataclass
class Job:
    key: tuple
    region: str
    mode: str
    lat: float
    lon: float
    budget: int
    g: Graph
    dist: np.ndarray
    visited: np.ndarray
    origin_xy: tuple
    meta: dict
    stop_t: np.ndarray | None = None
    tt: object = None
    _payload: bytes | None = field(default=None, repr=False)
    _payload_gz: bytes | None = field(default=None, repr=False)


_jobs: "OrderedDict[tuple, Job]" = OrderedDict()
_JOBS_MAX = 6


def compute(region: str, mode: str, lat: float, lon: float, minutes: float,
            departure: dt.datetime | None = None, window_min: float = 10,
            percentile: float = 50, max_rounds: int = 5, access: str = "walk") -> Job:
    if mode not in MODES:
        raise ValueError(f"Neznámý mód {mode}")
    minutes = float(minutes)
    if not (0 < minutes <= MAX_MINUTES[mode]):
        raise ValueError(f"Čas musí být 1-{MAX_MINUTES[mode]} min.")
    budget = int(round(minutes * 60))
    dep_key = departure.isoformat(timespec="minutes") if (mode == "transit" and departure) else None
    key = (region, mode, round(lat, 6), round(lon, 6), budget, dep_key,
           window_min, percentile, max_rounds, access) if mode == "transit" else \
          (region, mode, round(lat, 6), round(lon, 6), budget)
    with _lock:
        if key in _jobs:
            _jobs.move_to_end(key)
            return _jobs[key]

    t_start = time.time()
    meta: dict = {"mode": mode, "region": region, "origin": [lon, lat], "minutes": minutes}
    g = graph(region, "walk" if mode == "transit" else mode)
    src_nodes, src_times, oxy = g.origin_sources(lon, lat)
    stop_t, tt = None, None
    if mode == "transit":
        if departure is None:
            raise ValueError("MHD potřebuje čas odjezdu.")
        feed = load_feed()
        lo, hi = feed.valid_range()
        if not (lo <= departure.date() <= hi):
            raise ValueError(f"Jízdní řády PID platí {lo:%d.%m.%Y}-{hi:%d.%m.%Y}.")
        tt = timetable(departure.date())
        dep_s = departure.hour * 3600 + departure.minute * 60
        extra = None
        if access != "walk":   # kolo/auto k zastávce - přímý dosah kolem/autem je v meta["direct"]
            g2 = graph(region, access)
            n2, t2, _ = g2.origin_sources(lon, lat)
            dist2, vis2 = g2.run(n2, t2, budget)
            an, ao = _access_links(region, access)
            extra = np.where(an >= 0, dist2[np.maximum(an, 0)] + ao, np.inf)
            meta["direct"] = (g2, dist2.astype(np.float32), vis2)
        dist, visited, stop_t, tmeta = transit_times(
            g, links(region), tt, src_nodes, src_times, dep_s, budget,
            window_s=int(window_min * 60), percentile=percentile, max_rounds=max_rounds, extra_access=extra)
        meta["departures"] = [f"{d // 3600 % 24:02d}:{d % 3600 // 60:02d}" for d in tmeta["departures"]]
        meta["access_stops"] = tmeta["access_stops"]
        meta["stops_reached"] = int(np.sum(stop_t <= budget))
    else:
        dist, visited = g.run(src_nodes, src_times, budget)
    dist = dist.astype(np.float32)  # v cache stačí float32 (u celé ČR 20 MB místo 40 MB)
    meta["ms_routing"] = round((time.time() - t_start) * 1000)
    meta["clipped"] = _touches_edge(g, dist, visited, budget, lat)
    job = Job(key, region, mode, lat, lon, budget, g, dist, visited, oxy, meta, stop_t, tt)
    with _lock:
        _jobs[key] = job
        while len(_jobs) > _JOBS_MAX:
            _jobs.popitem(last=False)
    return job


def _touches_edge(g: Graph, dist, visited, budget, lat, margin_m=1500.0) -> bool:
    """Dosáhla dostupnost okraje dat (u celé ČR = státní hranice)?"""
    v = visited[dist[visited] <= budget]
    if not len(v):
        return False
    m = margin_m * merc_scale(lat)
    x0, x1, y0, y1 = g.extent
    xs, ys = g.x[v], g.y[v]
    return bool((xs.min() < x0 + m) | (xs.max() > x1 - m) | (ys.min() < y0 + m) | (ys.max() > y1 - m))


# ------------------------------------------------------------------ čáry
@njit(cache=True)
def _emit_edges(indptr, indices, weights, dist, budget, reached):
    """Dosažené úseky, každý neorientovaný jednou, orientovaný od dřív dosaženého konce.

    reached: dosažené uzly vzestupně. Vrací počet úseků na uzel (v pořadí `reached`),
    cílové uzly a časy hran. Úsek u->v se vydá z u, když v je nedosažený, dosažený později
    (shoda: menší id), nebo když opačná hrana v->u neexistuje (jednosměrka).
    """
    nr = reached.shape[0]
    cnt = np.zeros(nr, np.int32)
    cap = 0
    for i in range(nr):
        u = reached[i]
        cap += indptr[u + 1] - indptr[u]
    ev = np.empty(cap, np.int64)
    ew = np.empty(cap, np.float32)
    m = 0
    for i in range(nr):
        u = reached[i]
        tu = dist[u]
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            tv = dist[v]
            keep = True
            if tv <= budget and not (tu < tv or (tu == tv and u < v)):
                for kk in range(indptr[v], indptr[v + 1]):
                    if indices[kk] == u:
                        keep = False
                        break
            if keep:
                ev[m] = v
                ew[m] = weights[k]
                m += 1
                cnt[i] += 1
    return cnt, ev[:m], ew[:m]


def _delta16(qx, qy):
    """Souřadnice (celé jednotky EPSG:3857) -> int16 rozdíly po sobě jdoucích bodů;
    skok mimo rozsah = (-32768, 0) a absolutní hodnota v poli výjimek."""
    dx = np.diff(np.r_[0, qx])
    dy = np.diff(np.r_[0, qy])
    esc = (np.abs(dx) > 32767) | (np.abs(dy) > 32767)
    dx[esc] = -32768
    dy[esc] = 0
    return dx.astype(np.int16), dy.astype(np.int16), qx[esc].astype(np.int32), qy[esc].astype(np.int32)


def lines_payload(job: Job) -> bytes:
    """Binární balík pro prohlížeč (popis formátu v README, čtení v web/index.html: parse).

    'ISO2' | uint32 délka hlavičky | JSON hlavička | pole (zarovnaná na 4 B) v pořadí z hlavičky.
    Uzly: nejdřív dosažené (vzestupně podle id = Z-křivka), za nimi vzdálené konce úseků
    dosažených jen zčásti. Souřadnice v celých jednotkách EPSG:3857 relativně k výchozímu
    bodu jako int16 rozdíly - časy uint16 s (65535 = nedosaženo). Úseky po uzlech:
    nc = počet úseků uzlu, eb = index cílového uzlu, pw = čas hrany jen u úseků do
    nedosaženého uzlu (jinde se zlomek dopočítá z časů obou konců).
    """
    if job._payload is not None:
        return job._payload
    t0 = time.time()
    g, dist, budget = job.g, job.dist, job.budget
    reached = np.sort(job.visited[dist[job.visited] <= budget])
    cnt, ev, ew = _emit_edges(g.indptr, g.indices, g.weights, dist, np.float32(budget), reached)
    far_mask = ~(dist[ev] <= budget)
    far = np.unique(ev[far_mask])
    nodes = np.concatenate([reached, far])
    eb = np.where(far_mask, len(reached) + np.searchsorted(far, ev), np.searchsorted(reached, ev))
    ox, oy = job.origin_xy
    qx = np.round(g.x[nodes].astype(np.float64) - ox).astype(np.int64)
    qy = np.round(g.y[nodes].astype(np.float64) - oy).astype(np.int64)
    cdx, cdy, cex, cey = _delta16(qx, qy)
    t = dist[nodes]
    if cnt.max(initial=0) > 255:
        raise RuntimeError("uzel s víc než 255 úseky")
    arrays = {
        "cdx": cdx, "cdy": cdy, "cex": cex, "cey": cey,
        "nt": np.where(t <= budget, np.ceil(t), NONE16).astype(np.uint16),
        "nc": cnt.astype(np.uint8),
        "eb": eb.astype(np.uint32),
        "pw": np.clip(np.ceil(ew[far_mask]), 1, NONE16 - 1).astype(np.uint16),
    }
    header = {"origin_merc": [ox, oy], "budget": budget, "meta": job.meta,
              "arrays": [{"name": k, "dtype": str(a_.dtype), "length": int(len(a_))} for k, a_ in arrays.items()]}
    header["meta"]["ms_payload"] = round((time.time() - t0) * 1000)
    header["meta"]["segments"] = int(len(ev))
    hb = json.dumps(header, ensure_ascii=False).encode("utf-8")
    hb += b" " * (-(len(hb) + 8) % 4)
    parts = [b"ISO2", struct.pack("<I", len(hb)), hb]
    for a_ in arrays.values():
        raw = a_.tobytes()
        parts.append(raw + b"\0" * (-len(raw) % 4))
    job._payload = b"".join(parts)
    return job._payload


def lines_payload_gzip(job: Job) -> bytes:
    """Zkomprimovaný balík (jednou na výpočet - úroveň 1 - rychlá, poměr skoro jako 6)."""
    if job._payload_gz is None:
        job._payload_gz = gzip.compress(lines_payload(job), compresslevel=1, mtime=0)
    return job._payload_gz


# ------------------------------------------------------------------ plochy (export)
def polygons(job: Job, minutes: list[float], shape: str = "cumulative") -> dict:
    mins = sorted({float(m) for m in minutes if 0 < float(m) * 60 <= job.budget})
    if not mins:
        raise ValueError("Žádný čas v rozsahu výpočtu.")
    cell, radius = RASTER[job.mode]
    k = merc_scale(job.lat)
    mask = job.g.snap if job.mode == "car" else None
    t0 = time.time()
    fc = isochrone_polygons(job.g, job.dist, job.visited, mins, job.origin_xy, cell=cell * k,
                            radius=radius * k, mask_nodes=mask, bands=(shape == "bands"), scale=k)
    fc["meta"].update(job.meta)
    fc["meta"]["ms_polygons"] = round((time.time() - t0) * 1000)
    return fc
