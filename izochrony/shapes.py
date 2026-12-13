"""Tvary jízd MHD z OSM: úsek mezi dvěma po sobě jdoucími zastávkami spoje vede po kolejích (vlak,
tramvaj, metro) nebo po silnicích (autobus, trolejbus) místo rovné čáry od zastávky k zastávce.

  python -m izochrony.shapes [--region cz]   sítě z OSM -> data/shapes/<region>/net.npz (týdně, s grafy)

Export (export_shapes) pak pro každou dvojici po sobě jdoucích zastávek ze sloučeného jízdního řádu najde
nejkratší cestu po síti svého druhu dopravy a zapíše ji po buňkách do site/data/transit/shapes/c<i>.bin.gz
(formát SH01). Zdroje bez tvarů (CIS JŘ, IDS JMK) i PID tak mají stejné čáry. Když zastávku nejde přichytit
k síti nebo je cesta nesmyslně dlouhá, úsek zůstane rovný.
"""
from __future__ import annotations

import argparse
import gc
import heapq
import struct
import time
from array import array
from pathlib import Path

import numpy as np
import osmium
from numba import njit
from pyproj import Transformer
from scipy.spatial import cKDTree

from . import config as C
from .contract import contract

KINDS = ("road", "tram", "metro", "rail")   # index = druh tvaru v SH01
K_ROAD, K_TRAM, K_METRO, K_RAIL = range(4)
BIT = {K_TRAM: 1, K_METRO: 2, K_RAIL: 4}    # druhy kolejí na hraně sítě kolejí
RAILWAY = {"rail": 4, "narrow_gauge": 4, "light_rail": 4 | 1, "tram": 1, "subway": 2}
RAIL_SERVICE_COST = {"siding": 1.5, "spur": 1.5, "yard": 3.0}   # vlečky a nádraží jen když jinudy nejde
# autobus: rychlost podle třídy silnice (m/s) - cestu vybírá podle času, jako řidič
ROAD_SPEED = {"motorway": 28, "motorway_link": 16, "trunk": 24, "trunk_link": 14, "primary": 17,
              "primary_link": 12, "secondary": 15, "secondary_link": 11, "tertiary": 13, "tertiary_link": 10,
              "unclassified": 11, "residential": 8, "living_street": 4, "road": 8, "service": 5,
              "busway": 13, "bus_guideway": 13}
NO_SNAP = {"motorway", "motorway_link", "trunk", "trunk_link"}   # zastávka se k dálnici nepřichytí
MAX_CHAIN_M = 30.0   # kontrakce: zatáčky zůstanou (tětiva nejvýš 30 m)
SNAP_M = {K_ROAD: 150.0, K_TRAM: 120.0, K_METRO: 350.0, K_RAIL: 400.0}
CELL = 40_000        # buňka souborů tvarů (jednotky EPSG:3857, ~26 km)
SIMPLIFY_M = 3.0     # zjednodušení čáry (Douglas-Peucker)
NET_DIR = C.GRAPH_DIR.parent / "shapes"   # data/shapes/<region>/net.npz (v CI vlastní cache)


def kind_of(route_type: int) -> int:
    """Druh sítě pro route_type (GTFS i rozšířené typy) - -1 = rovně (lanovka, přívoz...)."""
    t = int(route_type)
    if t in (0, 900) or 900 <= t < 1000:
        return K_TRAM
    if t == 1 or 400 <= t < 500:
        return K_METRO
    if t == 2 or 100 <= t < 200:
        return K_RAIL
    if t in (3, 11) or 200 <= t < 300 or 700 <= t < 900:
        return K_ROAD
    return -1


# ---------------------------------------------------------------- sítě z OSM
def _oneway(tags) -> int:
    """1 = jen po směru, -1 = jen proti, 0 = oběma směry (autobus)."""
    if tags.get("oneway:bus") == "no" or tags.get("oneway:psv") == "no" or tags.get("busway") == "opposite_lane":
        return 0
    v = tags.get("oneway")
    if v in ("yes", "1", "true"):
        return 1
    if v == "-1":
        return -1
    if v is None and (tags.get("junction") == "roundabout" or tags.get("highway") in ("motorway", "motorway_link")):
        return 1
    return 0


def _road_speed(tags) -> float:
    hw = tags.get("highway")
    bus = tags.get("bus") in ("yes", "designated") or tags.get("psv") in ("yes", "designated")
    if hw in ROAD_SPEED:
        if tags.get("access") in ("no", "private") or tags.get("motor_vehicle") in ("no", "private"):
            return ROAD_SPEED[hw] if bus else 0.0
        if hw == "service" and tags.get("service") in ("parking_aisle", "driveway") and not bus:
            return 0.0
        return float(ROAD_SPEED[hw])
    return 6.0 if bus and hw is not None else 0.0   # pěší zóna s autobusem apod.


def read_osm(pbf, bbox):
    """Jeden průchod: cesty pro autobus a koleje (id uzlů, souřadnice, vlastnosti cest)."""
    nets = {k: dict(ids=array("q"), xs=array("i"), ys=array("i"), ptr=array("q", [0]),
                    cost=array("f"), dirn=array("b"), flag=array("B")) for k in ("road", "rail")}
    if bbox:
        bx0, by0 = int(round(bbox[0] * 1e7)), int(round(bbox[1] * 1e7))
        bx1, by1 = int(round(bbox[2] * 1e7)), int(round(bbox[3] * 1e7))
    fp = (osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
          .with_locations("flex_mem")
          .with_filter(osmium.filter.KeyFilter("highway", "railway")))
    t0 = time.time()
    for obj in fp:
        if obj.is_node():
            continue
        tags = obj.tags
        rw = tags.get("railway")
        targets = []
        if rw in RAILWAY:
            targets.append(("rail", RAIL_SERVICE_COST.get(tags.get("service"), 1.0), 0, RAILWAY[rw]))
        sp = _road_speed(tags) if "highway" in tags else 0.0
        if sp > 0:
            targets.append(("road", 1.0 / sp, _oneway(tags), 0 if tags.get("highway") in NO_SNAP else 1))
        if not targets or len(obj.nodes) < 2:
            continue
        loc = [(n.ref, n.x, n.y) for n in obj.nodes]
        if bbox and not any(bx0 <= x <= bx1 and by0 <= y <= by1 for _, x, y in loc):
            continue
        for name, cost, dirn, flag in targets:
            d = nets[name]
            for ref, x, y in loc:
                d["ids"].append(ref)
                d["xs"].append(x)
                d["ys"].append(y)
            d["ptr"].append(len(d["ids"]))
            d["cost"].append(cost)
            d["dirn"].append(dirn)
            d["flag"].append(flag)
    print(f"  OSM pro tvary: {len(nets['road']['ptr']) - 1:,} silnic pro autobus, "
          f"{len(nets['rail']['ptr']) - 1:,} kolejí ({time.time() - t0:.0f} s)", flush=True)
    return {k: {f: np.frombuffer(v, {"ids": np.int64, "xs": np.int32, "ys": np.int32, "ptr": np.int64,
                                      "cost": np.float32, "dirn": np.int8, "flag": np.uint8}[f])
                for f, v in d.items()} for k, d in nets.items()}


def build_net(d, name):
    """Cesty -> síť (CSR, orientované hrany), řetězce zkontrahované po MAX_CHAIN_M, souřadnice EPSG:3857."""
    t0 = time.time()
    uniq, first, inv = np.unique(d["ids"], return_index=True, return_inverse=True)
    lon, lat = d["xs"][first] * 1e-7, d["ys"][first] * 1e-7
    inv = inv.astype(np.int32)
    nw = len(d["ptr"]) - 1
    seg_way = np.repeat(np.arange(nw, dtype=np.int32), np.diff(d["ptr"]))
    keep = np.ones(len(inv), bool)
    keep[d["ptr"][1:] - 1] = False   # poslední uzel cesty nezačíná úsek
    u, v, w_of = inv[:-1][keep[:-1]], inv[1:][keep[:-1]], seg_way[:-1][keep[:-1]]
    mx, my = Transformer.from_crs("EPSG:4326", C.METRIC_CRS, always_xy=True).transform(lon, lat)
    ln = np.hypot(mx[u] - mx[v], my[u] - my[v]).astype(np.float32)
    cost = ln * d["cost"][w_of]
    dirn, flag = d["dirn"][w_of], d["flag"][w_of]
    fw, bw = dirn >= 0, dirn <= 0
    src = np.concatenate([u[fw], v[bw]])
    dst = np.concatenate([v[fw], u[bw]])
    w = np.concatenate([cost[fw], cost[bw]])
    fl = np.concatenate([flag[fw], flag[bw]])
    ok = src != dst
    src, dst, w, fl = src[ok], dst[ok], w[ok], fl[ok]
    n0 = len(uniq)
    del uniq, first, inv, seg_way, keep, u, v, w_of, ln, cost, dirn, flag
    gc.collect()
    kept, src, dst, w, fl = contract(n0, src, dst, w, mx, my, MAX_CHAIN_M, edge_flag=fl)
    x, y = Transformer.from_crs("EPSG:4326", C.GRAPH_CRS, always_xy=True).transform(lon[kept], lat[kept])
    n = len(kept)
    o = np.lexsort((dst, src))
    src, dst, w, fl = src[o], dst[o], w[o], fl[o]
    ptr = np.zeros(n + 1, np.int64)
    np.add.at(ptr, src.astype(np.int64) + 1, 1)
    ptr = np.cumsum(ptr)
    nflag = np.zeros(n, np.uint8)   # příznaky uzlu = OR hran (přichycení u silnic, druhy kolejí)
    np.bitwise_or.at(nflag, src, fl)
    np.bitwise_or.at(nflag, dst, fl)
    print(f"  [{name}] {n0:,} -> {n:,} uzlů, {len(dst):,} hran ({time.time() - t0:.0f} s)", flush=True)
    return {f"{name}_x": np.round(x).astype(np.int32), f"{name}_y": np.round(y).astype(np.int32),
            f"{name}_ptr": ptr, f"{name}_idx": dst.astype(np.int32), f"{name}_w": w.astype(np.float32),
            f"{name}_eflag": fl.astype(np.uint8), f"{name}_nflag": nflag}


def build(region: str, pbf=C.OSM_PBF):
    out = NET_DIR / region / "net.npz"
    out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    raw = read_osm(pbf, C.REGIONS[region]["bbox"])
    res = {}
    for name in ("road", "rail"):
        res.update(build_net(raw.pop(name), name))
        gc.collect()
    tmp = out.with_suffix(".part")
    with open(tmp, "wb") as fh:
        np.savez(fh, **res)
    tmp.replace(out)
    print(f"Sítě pro tvary jízd: {out} ({out.stat().st_size / 1e6:.0f} MB, {time.time() - t0:.0f} s)", flush=True)


# ---------------------------------------------------------------- cesty mezi zastávkami
@njit(cache=True)
def _dijkstra(ptr, idx, w, eflag, need, src, targets, limit, dist, pred, touched):
    """Dijkstra ze src, dokud nejsou hotové všechny cíle (nebo cena nepřesáhne limit). need = bity hrany,
    které musí mít (0 = všechny). Vrací počet dotčených uzlů (dist/pred se pak vrací do výchozího stavu)."""
    nt = 0
    left = targets.shape[0]
    dist[src] = 0.0
    touched[nt] = src
    nt += 1
    h = [(0.0, np.int64(src))]
    while h:
        d, u = heapq.heappop(h)
        if d > dist[u]:
            continue
        if d > limit:
            break
        for i in range(targets.shape[0]):
            if targets[i] == u:
                left -= 1
        if left <= 0:
            break
        for e in range(ptr[u], ptr[u + 1]):
            if need and not (eflag[e] & need):
                continue
            v = np.int64(idx[e])
            nd = d + np.float64(w[e])
            if nd < dist[v]:
                if dist[v] == np.inf:
                    touched[nt] = v
                    nt += 1
                dist[v] = nd
                pred[v] = u
                heapq.heappush(h, (nd, v))
    return nt


@njit(cache=True)
def _path(pred, t, buf):
    n = 0
    u = t
    while u >= 0 and n < buf.shape[0]:
        buf[n] = u
        n += 1
        u = pred[u]
    return n


@njit(cache=True)
def _simplify(xs, ys, tol, keep):
    """Douglas-Peucker (zásobník) - keep[i] = bod zůstane."""
    n = xs.shape[0]
    keep[:] = False
    keep[0] = True
    keep[n - 1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        ax, ay, bx, by = xs[a], ys[a], xs[b], ys[b]
        dx, dy = bx - ax, by - ay
        L = (dx * dx + dy * dy) ** 0.5
        best, bi = -1.0, -1
        for i in range(a + 1, b):
            if L > 0:
                dd = abs(dy * (xs[i] - ax) - dx * (ys[i] - ay)) / L
            else:
                dd = ((xs[i] - ax) ** 2 + (ys[i] - ay) ** 2) ** 0.5
            if dd > best:
                best, bi = dd, i
        if best > tol:
            keep[bi] = True
            stack.append((a, bi))
            stack.append((bi, b))


def stop_pairs(feed):
    """Jedinečné dvojice (a, b, druh) po sobě jdoucích zastávek spojů."""
    ptr, st = feed.trip_ptr, feed.st_stop
    kinds = np.array([kind_of(t) for t in feed.route_type], np.int8)[feed.trip_route]
    seg_trip = np.repeat(np.arange(len(ptr) - 1), np.diff(ptr))
    same = np.ones(len(st) - 1, bool)
    same[ptr[1:-1] - 1] = False
    a, b, k = st[:-1][same], st[1:][same], kinds[seg_trip[:-1][same]]
    m = (k >= 0) & (a != b)
    key = np.unique((a[m].astype(np.int64) << 20 | b[m].astype(np.int64)) << 3 | k[m].astype(np.int64))
    return (key >> 23).astype(np.int32), ((key >> 3) & ((1 << 20) - 1)).astype(np.int32), (key & 7).astype(np.int8)


def compute_shapes(net, sx, sy, A, B, K):
    """Čáry pro dvojice zastávek: seznam (i, xs, ys) jen pro úseky s cestou po síti."""
    lat = np.degrees(2 * np.arctan(np.exp(np.mean(sy) / 6378137.0)) - np.pi / 2)
    sc = 1 / np.cos(np.radians(lat))   # jednotek 3857 na metr
    out = []
    for kind in (K_ROAD, K_TRAM, K_METRO, K_RAIL):
        sel = np.flatnonzero(K == kind)
        if not len(sel):
            continue
        name = "road" if kind == K_ROAD else "rail"
        x, y = net[f"{name}_x"].astype(np.float64), net[f"{name}_y"].astype(np.float64)
        ptr, idx, w, ef, nf = (net[f"{name}_ptr"], net[f"{name}_idx"], net[f"{name}_w"], net[f"{name}_eflag"],
                               net[f"{name}_nflag"])
        need = 0 if kind == K_ROAD else BIT[kind]
        cand = np.flatnonzero((nf & 1) if kind == K_ROAD else (nf & need))
        if not len(cand):
            continue
        tree = cKDTree(np.c_[x[cand], y[cand]])
        stops = np.unique(np.r_[A[sel], B[sel]])
        dd, ii = tree.query(np.c_[sx[stops], sy[stops]], distance_upper_bound=SNAP_M[kind] * sc)
        snap = np.full(len(sx), -1, np.int64)
        okq = np.isfinite(dd)
        snap[stops[okq]] = cand[ii[okq]]
        n = len(x)
        dist = np.full(n, np.inf)
        pred = np.full(n, -1, np.int64)
        touched = np.empty(n, np.int64)
        buf = np.empty(200_000, np.int64)
        speed = 8.0 if kind == K_ROAD else 1.0   # cena silnice = čas (s), kolejí = délka (m)
        t0, found = time.time(), 0
        order = sel[np.argsort(A[sel], kind="stable")]
        starts = np.flatnonzero(np.r_[True, A[order][1:] != A[order][:-1]])
        for gi, s0 in enumerate(starts):
            grp = order[s0:starts[gi + 1] if gi + 1 < len(starts) else len(order)]
            a = A[grp[0]]
            if snap[a] < 0:
                continue
            grp = grp[snap[B[grp]] >= 0]
            if not len(grp):
                continue
            tg = snap[B[grp]]
            straight = np.hypot(sx[B[grp]] - sx[a], sy[B[grp]] - sy[a]) / sc   # m
            limit = (3.0 * straight.max() + 3000.0) / speed
            nt = _dijkstra(ptr, idx, w, ef, need, snap[a], tg, limit, dist, pred, touched)
            for j, t in zip(grp, tg):
                if dist[t] == np.inf:
                    continue
                m = _path(pred, t, buf)
                path = buf[:m][::-1]
                xs = np.r_[sx[a], x[path], sx[B[j]]]
                ys = np.r_[sy[a], y[path], sy[B[j]]]
                L = np.hypot(np.diff(xs), np.diff(ys)).sum() / sc
                s = np.hypot(sx[B[j]] - sx[a], sy[B[j]] - sy[a]) / sc
                if L > 2.5 * s + 1000.0:   # nesmyslná oklika (špatné přichycení, chybějící kolej)
                    continue
                keep = np.empty(len(xs), np.bool_)
                _simplify(xs, ys, SIMPLIFY_M * sc, keep)
                out.append((int(j), np.round(xs[keep]).astype(np.int64), np.round(ys[keep]).astype(np.int64)))
                found += 1
            dist[touched[:nt]] = np.inf
            pred[touched[:nt]] = -1
        print(f"  [tvary {KINDS[kind]}] {found:,} z {len(sel):,} úseků po síti ({time.time() - t0:.0f} s)", flush=True)
    return out


def export_shapes(region: str, feed, d: Path) -> dict | None:
    """Tvary úseků do site/data/transit/shapes/c<i>.bin.gz (buňky CELL podle první zastávky úseku)."""
    path = NET_DIR / region / "net.npz"
    if not path.exists():
        print("  [tvary] chybí sítě (python -m izochrony.shapes) - jízdy rovně mezi zastávkami", flush=True)
        return None
    t0 = time.time()
    net = dict(np.load(path))
    from .graph import to_merc
    sx, sy = (np.asarray(v, np.float64) for v in to_merc(feed.stop_lon, feed.stop_lat))
    A, B, K = stop_pairs(feed)
    res = compute_shapes(net, sx, sy, A, B, K)
    del net
    x0, y0 = int(np.floor(sx.min() / CELL) * CELL), int(np.floor(sy.min() / CELL) * CELL)
    nx = int((sx.max() - x0) // CELL) + 1
    cell_of = lambda s: int((sy[s] - y0) // CELL) * nx + int((sx[s] - x0) // CELL)
    cells: dict[int, list] = {}
    for j, xs, ys in res:
        cells.setdefault(cell_of(A[j]), []).append((j, xs, ys))
    sd = d / "shapes"
    sd.mkdir(parents=True, exist_ok=True)
    from .export import _gz, _planes
    total, npts = 0, 0
    for c, items in cells.items():
        items.sort(key=lambda r: (A[r[0]], B[r[0]], K[r[0]]))
        js = np.array([r[0] for r in items])
        cnt = np.array([len(r[1]) for r in items], np.uint32)
        xs = np.concatenate([r[1] for r in items])
        ys = np.concatenate([r[2] for r in items])
        dx = np.diff(np.r_[0, xs]).astype(np.int32)
        dy = np.diff(np.r_[0, ys]).astype(np.int32)
        total += _gz(sd / f"c{c}.bin.gz", [
            b"SH01" + struct.pack("<II", len(items), len(xs)),
            _planes(A[js].astype(np.uint32)), _planes(B[js].astype(np.uint32)), K[js].astype(np.uint8).tobytes(),
            _planes(cnt), _planes(dx), _planes(dy)])
        npts += len(xs)
    print(f"  [tvary] {len(res):,} z {len(A):,} úseků, {npts:,} bodů, {len(cells)} buněk, "
          f"{total / 1e6:.1f} MB gz ({time.time() - t0:.0f} s)", flush=True)
    return {"cell": CELL, "x0": x0, "y0": y0, "nx": nx, "cells": sorted(cells), "pairs": len(res), "of": len(A)}


def main():
    ap = argparse.ArgumentParser(description="Sítě kolejí a silnic pro tvary jízd MHD z OSM.")
    ap.add_argument("--region", default=C.DEFAULT_REGION, choices=list(C.REGIONS))
    a = ap.parse_args()
    build(a.region)


if __name__ == "__main__":
    main()
