"""Export statické stránky (GitHub Pages): dlaždice grafů + jízdní řády po dnech.

Výpočet běží v prohlížeči (web/worker.js); tady se jen připraví data:

  site/index.html, site/worker.js        – aplikace (kopie z web/)
  site/data/meta.json                    – módy, parametry, dny s jízdními řády
  site/data/<mode>/index.json            – dlaždice: [start, počet, x0, y0, x1, y1]
  site/data/<mode>/t<i>.bin.gz           – uzly a hrany jedné dlaždice (formát IT02)
  site/data/transit/stops.bin.gz         – napojení zastávek, pěší přestupy, kolo/auto k zastávce (TR03)
  site/data/transit/tt-YYYYMMDD.bin.gz   – jízdní řád jednoho dne (TT03)

Dlaždice = listy kvadrantového stromu nad globálním Z-pořadím uzlů: uzly jedné
dlaždice tvoří souvislý rozsah id, takže hrana míří na globální id a prohlížeč najde
dlaždici cíle binárním hledáním. Husté město = malé dlaždice, venkov = velké.
Formáty dekóduje web/worker.js (funkce parseTile, parseStops, parseTT).
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import shutil
import struct
import time
from pathlib import Path

import numpy as np

from . import config as C
from .graph import Graph, to_merc
from .declutter import hidden_edges
from .gtfs import TRANSFER_SLACK_S, Timetable, default_feed, load_feed
from .transit import TransitLinks, access_links

MAX_TILE_NODES = 16_000
# pevný rozsah pro Z-pořadí (EPSG:3857, s rezervou kolem ČR) – stejný pro všechny módy
EXTENT = (1_300_000.0, 6_150_000.0, 2_150_000.0, 6_650_000.0)
MAX_MINUTES = {"walk": 120, "bike": 120, "car": 180, "transit": 120}


def _pad(b: bytes) -> bytes:
    return b + b"\0" * (-len(b) % 4)


def _gz(path: Path, parts: list[bytes]) -> int:
    data = gzip.compress(b"".join(_pad(p) for p in parts), compresslevel=9, mtime=0)
    path.write_bytes(data)
    return len(data)


def _spread(v):
    v = (v | (v << np.uint64(8))) & np.uint64(0x00FF00FF)
    v = (v | (v << np.uint64(4))) & np.uint64(0x0F0F0F0F)
    v = (v | (v << np.uint64(2))) & np.uint64(0x33333333)
    v = (v | (v << np.uint64(1))) & np.uint64(0x55555555)
    return v


def morton_codes(x, y):
    x0, y0, x1, y1 = EXTENT
    qx = np.clip((x.astype(np.float64) - x0) / (x1 - x0) * 65535, 0, 65535).astype(np.uint64)
    qy = np.clip((y.astype(np.float64) - y0) / (y1 - y0) * 65535, 0, 65535).astype(np.uint64)
    return _spread(qx) | (_spread(qy) << np.uint64(1))


def quadtree_tiles(codes, max_nodes=MAX_TILE_NODES):
    """Listy kvadrantového stromu nad seřazenými 32bitovými Z-kódy -> [(lo, hi)]."""
    tiles = []
    stack = [(0, 0, 0, len(codes))]
    while stack:
        level, prefix, lo, hi = stack.pop()
        if hi - lo <= max_nodes or level == 16:
            tiles.append((lo, hi))
            continue
        shift = np.uint64(2 * (15 - level))
        base = prefix << 2
        starts = [lo + int(np.searchsorted(codes[lo:hi], np.uint64(base + c) << shift)) for c in range(4)] + [hi]
        for c in range(4):
            if starts[c + 1] > starts[c]:
                stack.append((level + 1, base + c, starts[c], starts[c + 1]))
    return sorted(tiles)


def _v_bound(g: Graph) -> float:
    """Horní mez rychlosti postupu vzdušnou čarou (m/s) – určuje, které dlaždice načíst.
    Hrany kratší než 20 m mají čas zaokrouhlený tak, že by mez zkreslily."""
    deg = np.diff(g.indptr)
    src = np.repeat(np.arange(g.n), deg)
    dx = g.x[g.indices].astype(np.float64) - g.x[src]
    dy = g.y[g.indices].astype(np.float64) - g.y[src]
    lat = np.degrees(2 * np.arctan(np.exp(g.y[src].astype(np.float64) / 6378137.0)) - np.pi / 2)
    ground = np.hypot(dx, dy) * np.cos(np.radians(lat))
    ok = ground >= 20
    return float((ground[ok] / np.maximum(g.weights[ok], 1e-3)).max() * 1.02)


def export_graph(region: str, mode: str, out: Path):
    t0 = time.time()
    g = Graph.load(region, mode)
    v_bound = _v_bound(g)
    codes = morton_codes(g.x, g.y)
    order = np.argsort(codes, kind="stable")
    codes = codes[order]
    rank = np.empty(g.n, np.int64)
    rank[order] = np.arange(g.n)
    # přeuspořádat CSR do globálního Z-pořadí
    deg = np.diff(g.indptr)
    src = rank[np.repeat(np.arange(g.n), deg)]
    dst = rank[g.indices]
    w = g.weights
    o = np.lexsort((dst, src))
    src, dst, w = src[o], dst[o], w[o]
    ef = g.eflag[o] if g.eflag is not None else None
    del o
    indptr = np.zeros(g.n + 1, np.int64)
    np.add.at(indptr, src + 1, 1)
    indptr = np.cumsum(indptr)
    x = np.round(g.x[order].astype(np.float64)).astype(np.int32)
    y = np.round(g.y[order].astype(np.float64)).astype(np.int32)
    snap = g.snap[order]
    w_ds = np.clip(np.round(w * 10), 1, 65535).astype(np.uint16)
    # souběžné čáry (chodník podél silnice ap.) jen skrýt v mapě; auto: dvojice jednosměrek
    # u frontu dosahu nesedí, proto jen chůze a kolo
    hide = None
    if mode in ("walk", "bike") and ef is not None:
        hide = hidden_edges(indptr, dst, x.astype(np.float64), y.astype(np.float64),
                            1 / np.cos(np.radians(49.8)), ef)
        print(f"  [{mode}] skryté souběžné čáry: {hide.mean():.1%} hran", flush=True)
    if (w * 10 > 65535).any():
        raise RuntimeError(f"{mode}: hrana delší než 6553 s")
    if deg.max() > 255:
        raise RuntimeError(f"{mode}: uzel se stupněm > 255")

    d = out / mode
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    tiles = quadtree_tiles(codes)
    index, total = [], 0
    for i, (lo, hi) in enumerate(tiles):
        e0, e1 = indptr[lo], indptr[hi]
        tdst = dst[e0:e1]
        tsrc = src[e0:e1]
        ext = np.flatnonzero((tdst < lo) | (tdst >= hi)).astype(np.uint32)
        flags = (0 if snap[lo:hi].all() else 1) | (2 if hide is not None else 0)
        parts = [b"IT02" + struct.pack("<IIII", hi - lo, e1 - e0, len(ext), flags),
                 x[lo:hi].tobytes(), y[lo:hi].tobytes(),
                 np.diff(indptr[lo:hi + 1]).astype(np.uint8).tobytes(),
                 (tdst - tsrc).astype(np.int32).tobytes(),
                 w_ds[e0:e1].tobytes(),
                 ext.tobytes(), x[tdst[ext]].tobytes(), y[tdst[ext]].tobytes()]
        if flags & 1:
            parts.append(snap[lo:hi].astype(np.uint8).tobytes())
        if flags & 2:
            parts.append(np.packbits(hide[e0:e1], bitorder="little").tobytes())
        total += _gz(d / f"t{i}.bin.gz", parts)
        index.append([int(lo), int(hi - lo), int(x[lo:hi].min()), int(y[lo:hi].min()),
                      int(x[lo:hi].max()), int(y[lo:hi].max())])
    (d / "index.json").write_text(json.dumps({"n": int(g.n), "e": int(len(dst)), "vmax": round(v_bound, 4),
                                              "tiles": index}, separators=(",", ":")))
    print(f"  [{mode}] {g.n:,} uzlů, {len(tiles)} dlaždic, {total / 1e6:.1f} MB gz, "
          f"vmax {v_bound:.2f} m/s ({time.time() - t0:.0f} s)", flush=True)
    return rank, {"n": int(g.n), "e": int(len(dst)), "tiles": len(tiles), "mb": round(total / 1e6, 1),
                  "vmax": round(v_bound, 4)}


def export_transit(region: str, ranks: dict, out: Path):
    t0 = time.time()
    feed = load_feed()
    links = TransitLinks(Graph.load(region, "walk"), feed, C.GRAPH_DIR / region / "transit_links.npz")
    d = out / "transit"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    def ranked(mode, nodes):
        return np.where(nodes >= 0, ranks[mode][np.maximum(nodes, 0)], -1).astype(np.int32)

    node = ranked("walk", links.stop_node)
    off = np.clip(np.round(links.stop_off * 10), 0, 65535).astype(np.uint16)
    # kolo/auto k zastávce (kombinovaná docházka); chybí-li graf, nikam se nenapojí
    acc_parts = []
    for m in ("bike", "car"):
        if m in ranks:
            an, ao = access_links(Graph.load(region, m), feed, m)
            acc_parts += [ranked(m, an).tobytes(), np.clip(np.round(ao * 10), 0, 65535).astype(np.uint16).tobytes()]
        else:
            acc_parts += [np.full(feed.n_stops, -1, np.int32).tobytes(), np.zeros(feed.n_stops, np.uint16).tobytes()]
    slack = np.maximum(feed.stop_min_transfer, TRANSFER_SLACK_S).astype(np.uint16)
    sx, sy = to_merc(feed.stop_lon, feed.stop_lat)
    total = _gz(d / "stops.bin.gz", [
        b"TR03" + struct.pack("<II", feed.n_stops, len(links.fp_to)),
        node.tobytes(), off.tobytes(), slack.tobytes(),
        np.round(np.asarray(sx)).astype(np.int32).tobytes(), np.round(np.asarray(sy)).astype(np.int32).tobytes(),
        links.fp_ptr.astype(np.uint32).tobytes(), links.fp_to.astype(np.uint32).tobytes(),
        np.clip(links.fp_time, 0, 65535).astype(np.uint16).tobytes(), *acc_parts])
    lo, hi = feed.valid_range()
    dates = []
    day = lo
    while day <= hi:
        tt = Timetable.for_date(feed, day)
        n_pat = tt.n_patterns
        plen = np.diff(tt.pat_stop_ptr)
        trips_per = np.diff(tt.pat_trip_ptr)
        st_len = np.repeat(plen, trips_per)                    # délka každého spoje
        first = tt.trip_st_ptr[:-1]
        t0_trip = tt.st_arr[first].astype(np.int64)
        base = np.repeat(t0_trip, st_len)
        arr_off = tt.st_arr.astype(np.int64) - base
        dep_off = tt.st_dep.astype(np.int64) - base
        if arr_off.min() < 0:
            raise RuntimeError(f"{day}: čas zastávky před začátkem spoje")
        # mezinárodní dálkové autobusy jedou přes 18 h -> takový den má časy v uint32
        wide = int(max(arr_off.max(), dep_off.max()) > 65535)
        off_t = np.uint32 if wide else np.uint16
        flags = (tt.st_board.astype(np.uint8) | (tt.st_alight.astype(np.uint8) << 1))
        total += _gz(d / f"tt-{day:%Y%m%d}.bin.gz", [
            b"TT03" + struct.pack("<IIIII", feed.n_stops, n_pat, tt.n_trips, len(tt.st_arr), wide),
            tt.pat_stop_ptr.astype(np.uint32).tobytes(), tt.pat_stops.astype(np.uint32).tobytes(),
            tt.pat_trip_ptr.astype(np.uint32).tobytes(), t0_trip.astype(np.int32).tobytes(),
            arr_off.astype(off_t).tobytes(), dep_off.astype(off_t).tobytes(), flags.tobytes()])
        dates.append(day.isoformat())
        day += dt.timedelta(days=1)
    print(f"  [transit] {feed.n_stops:,} zastávek, {len(dates)} dní, {total / 1e6:.1f} MB gz "
          f"({time.time() - t0:.0f} s)", flush=True)
    return {"from": lo.isoformat(), "to": hi.isoformat(), "dates": dates, "stops": int(feed.n_stops),
            "area": "celá ČR (CIS JŘ, PID, IDS JMK)" if feed.name == "cz" else "PID (Praha a Středočeský kraj)",
            "feed": feed.name, "mb": round(total / 1e6, 1)}


def graph_rank(region: str, mode: str) -> np.ndarray:
    """Pořadí uzlů v exportu (globální Z-pořadí) – stejné jako v export_graph."""
    g = Graph.load(region, mode)
    order = np.argsort(morton_codes(g.x, g.y), kind="stable")
    rank = np.empty(g.n, np.int64)
    rank[order] = np.arange(g.n)
    return rank


def export(region: str = C.DEFAULT_REGION, out: Path = C.ROOT / "site", modes=("walk", "bike", "car"),
           transit: bool = True, app_only: bool = False, transit_only: bool = False):
    out = Path(out)
    data = out / "data"
    data.mkdir(parents=True, exist_ok=True)
    for f in ("index.html", "worker.js", "sw.js"):
        shutil.copy2(C.ROOT / "web" / f, out / f)
    (out / ".nojekyll").write_text("")
    if app_only:
        return
    if transit_only:   # dlaždice grafů beze změny (stejné grafy) – jen jízdní řády a napojení zastávek
        meta = json.loads((data / "meta.json").read_text(encoding="utf-8"))
        meta["built"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        meta["transit"] = export_transit(region, {m: graph_rank(region, m) for m in meta["modes"]}, data)
        (data / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"Hotovo (jen MHD): {out}", flush=True)
        return
    meta = {"version": 1, "built": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "region": region, "center": C.REGIONS[region]["center"], "modes": {},
            "params": {"walk_kmh": C.WALK_KMH, "offnet_detour": C.OFFNET_DETOUR, "snap_max_m": 600,
                       "max_minutes": MAX_MINUTES, "transfer_slack_s": TRANSFER_SLACK_S}}
    osm = C.OSM_PBF
    if osm.exists():
        meta["osm_file_date"] = dt.datetime.fromtimestamp(osm.stat().st_mtime, dt.timezone.utc).date().isoformat()
    ranks = {}
    for mode in modes:
        ranks[mode], meta["modes"][mode] = export_graph(region, mode, data)
    if transit and "walk" in ranks and (C.GTFS_DIR / default_feed() / "feed.npz").exists():
        meta["transit"] = export_transit(region, ranks, data)
    (data / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    print(f"Hotovo: {out} ({size / 1e6:.0f} MB)", flush=True)


def main():
    ap = argparse.ArgumentParser(description="Export statické stránky pro GitHub Pages.")
    ap.add_argument("--region", default=C.DEFAULT_REGION, choices=list(C.REGIONS))
    ap.add_argument("--out", default=str(C.ROOT / "site"))
    ap.add_argument("--modes", nargs="*", default=["walk", "bike", "car"])
    ap.add_argument("--no-transit", action="store_true")
    ap.add_argument("--app-only", action="store_true", help="jen zkopírovat index.html a worker.js")
    a = ap.parse_args()
    export(a.region, Path(a.out), a.modes, not a.no_transit, a.app_only)


if __name__ == "__main__":
    main()
