"""Export statické stránky (GitHub Pages): dlaždice grafů + jízdní řády po dnech.

Výpočet běží v prohlížeči (engine/engine.js ve Web Workeru) - tady se jen připraví data
(formáty podrobně v engine/DOCS.md):

  site/index.html, site/sw.js            - aplikace (kopie z web/)
  site/engine/*.js                       - engine (kopie z engine/)
  site/data/meta.json                    - módy, parametry, dny s jízdními řády
  site/data/<mode>/index.json            - dlaždice: [start, počet, x0, y0, x1, y1]
  site/data/<mode>/t<i>.bin.gz           - uzly a hrany jedné dlaždice (formát IT02)
  site/data/transit/stops.bin.gz         - napojení zastávek, pěší přestupy, kolo/auto k zastávce (TR04)
  site/data/transit/tt-YYYYMMDD.bin.gz   - jízdní řád jednoho dne (TT03 - příznaky 2 druh dopravy, 4 linka, 8 zhuštěno)

Dlaždice = listy kvadrantového stromu nad globálním Z-pořadím uzlů: uzly jedné
dlaždice tvoří souvislý rozsah id, takže hrana míří na globální id a prohlížeč najde
dlaždici cíle binárním hledáním. Husté město = malé dlaždice, venkov = velké.
Formáty dekóduje engine/engine.js (parseTile, parseCore, loadStops, loadTT, getNames).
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
from .osm_graph import EF_CROSSING, EF_FOOTWAY, EF_SIDEWALK
from .core import build_core
from .declutter import hidden_edges, sidewalk_midlines
from .gtfs import TRANSFER_SLACK_S, Timetable, default_feed, load_feed
from .transit import TransitLinks, access_links

MAX_TILE_NODES = 16_000
# jádro sítě pro auto (izochrony/core.py): uzly na hranici dlaždic + silnice do II. třídy - v malém
# měřítku se kreslí jen ty (a dálnice, I. tř.), detail dlaždic se dotahuje pro výřez mapy
CORE = {"car": {"level": 3, "draw": 3, "detail_zoom": 12},
        "bike": {"level": 4, "draw": 4, "detail_zoom": 12}}   # kolo: i silnice III. třídy
# pevný rozsah pro Z-pořadí (EPSG:3857, s rezervou kolem ČR) - stejný pro všechny módy
EXTENT = (1_300_000.0, 6_150_000.0, 2_150_000.0, 6_650_000.0)
MAX_MINUTES = {"walk": 120, "bike": 120, "car": 180, "transit": 120}


def _planes(a: np.ndarray) -> bytes:
    """Bajtové roviny: nejdřív všechny nejnižší bajty, pak další... - gzip pak čísla zkomprimuje
    o ~5 % líp (s rozdíly souřadnic celkem -11 až -12 % na dlaždici)."""
    a = np.ascontiguousarray(a)
    return a.view(np.uint8).reshape(-1, a.itemsize).T.tobytes()


def _delta(v: np.ndarray, base: int) -> np.ndarray:
    """Rozdíly po sobě jdoucích hodnot (první od `base`) - uzly jsou v Z-pořadí, rozdíly jsou malé."""
    return np.diff(np.r_[np.int64(base), v.astype(np.int64)]).astype(np.int32)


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
    """Horní mez rychlosti postupu vzdušnou čarou (m/s) - určuje, které dlaždice načíst.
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
    # souběžné čáry (chodník podél silnice ap.) jen skrýt v mapě - auto: dvojice jednosměrek
    # u frontu dosahu nesedí, proto jen chůze a kolo
    hide, mid = None, None
    if mode in ("walk", "bike") and ef is not None:
        sc = 1 / np.cos(np.radians(49.8))
        swl = (ef & (EF_SIDEWALK | (EF_FOOTWAY if mode == "walk" else 0))) != 0
        hide = hidden_edges(indptr, dst, x.astype(np.float64), y.astype(np.float64), sc, swl)
        print(f"  [{mode}] skryté souběžné čáry: {hide.mean():.1%} hran", flush=True)
        if mode == "walk":
            # i neoznačené pěšiny (highway=footway bez footway=*) se chovají jako chodník: u široké
            # ulice se skryjí, dvojice po stranách ulice bez pochozí vozovky -> jedna čára v ose ulice
            h2, segs = sidewalk_midlines(indptr, dst, w, x.astype(np.float64), y.astype(np.float64), sc,
                                         swl, hide, C.WALK_KMH, C.OFFNET_DETOUR)
            hide = hide | h2
            hide |= _hidden_crossings(indptr, dst, x, y, sc, ef, hide & swl)
            mid = _midline_arrays(segs)
            print(f"  [{mode}] dvojice chodníků -> osa ulice: {len(segs):,} úseků, skryto celkem {hide.mean():.1%} hran",
                  flush=True)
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
    # třída silnice u hran (bity osm_graph.CLASS_BITS) - kreslení podle měřítka - jen módy s jádrem
    cls = ef if (mode in CORE and ef is not None) else None
    core_info = None
    tile_of = np.empty(g.n, np.int64)
    for i, (lo, hi) in enumerate(tiles):
        tile_of[lo:hi] = i
    # hrany do dlaždice z jiných dlaždic (obrácený výpočet - izochrony podle příjezdu): podle cíle
    cross = np.flatnonzero(tile_of[src] != tile_of[dst])
    cross = cross[np.argsort(dst[cross], kind="stable")]
    cross_dst = dst[cross]
    if cls is not None:
        core_info = _export_core(d, tiles, tile_of, indptr, dst, w, ef, x, y, CORE[mode])
        total += core_info.pop("bytes")
        print(f"  [{mode}] jádro: {core_info['nodes']:,} uzlů, {core_info['edges']:,} hran "
              f"({core_info['edges'] / len(dst):.1%}), {core_info['mb']} MB gz", flush=True)
    for i, (lo, hi) in enumerate(tiles):
        e0, e1 = indptr[lo], indptr[hi]
        tdst = dst[e0:e1]
        tsrc = src[e0:e1]
        ext = np.flatnonzero((tdst < lo) | (tdst >= hi)).astype(np.uint32)
        flags = (0 if snap[lo:hi].all() else 1) | (2 if hide is not None else 0) | (4 if cls is not None else 0)
        flags |= (8 if mid is not None else 0) | 16 | 64
        x0, y0 = int(x[lo:hi].min()), int(y[lo:hi].min())   # = obálka v index.json
        # příznak 64: souřadnice jako rozdíly od rohu obálky, souřadnice/cíle/časy v bajtových rovinách
        parts = [b"IT02" + struct.pack("<IIII", hi - lo, e1 - e0, len(ext), flags),
                 _planes(_delta(x[lo:hi], x0)), _planes(_delta(y[lo:hi], y0)),
                 np.diff(indptr[lo:hi + 1]).astype(np.uint8).tobytes(),
                 _planes((tdst - tsrc).astype(np.int32)),
                 _planes(w_ds[e0:e1]),
                 ext.tobytes(), x[tdst[ext]].tobytes(), y[tdst[ext]].tobytes()]
        if flags & 1:
            parts.append(snap[lo:hi].astype(np.uint8).tobytes())
        if flags & 2:
            parts.append(np.packbits(hide[e0:e1], bitorder="little").tobytes())
        if flags & 4:
            parts.append(cls[e0:e1].astype(np.uint8).tobytes())
        if flags & 8:   # úseky osy ulice (jen kreslení): patří dlaždici prvního uzlu chodníku
            sel = slice(*np.searchsorted(mid["tile_key"], [lo, hi]))
            parts.append(struct.pack("<I", sel.stop - sel.start))
            parts += [mid[k][sel].tobytes() for k in ("x1", "y1", "x2", "y2", "na1", "nb1", "na2", "nb2",
                                                      "oa1", "ob1", "oa2", "ob2", "t")]
        if flags & 16:  # vjezdy z jiných dlaždic: zdroj (id, souřadnice), cíl (místní), čas
            ce = cross[np.searchsorted(cross_dst, lo):np.searchsorted(cross_dst, hi)]
            parts += [struct.pack("<I", len(ce)), src[ce].astype(np.int32).tobytes(),
                      (dst[ce] - lo).astype(np.uint16).tobytes(), w_ds[ce].tobytes(),
                      x[src[ce]].tobytes(), y[src[ce]].tobytes()]
        total += _gz(d / f"t{i}.bin.gz", parts)
        index.append([int(lo), int(hi - lo), int(x[lo:hi].min()), int(y[lo:hi].min()),
                      int(x[lo:hi].max()), int(y[lo:hi].max())])
    idx = {"n": int(g.n), "e": int(len(dst)), "vmax": round(v_bound, 4), "tiles": index}
    if core_info:
        idx["core"] = {**CORE[mode], **core_info}
    (d / "index.json").write_text(json.dumps(idx, separators=(",", ":")))
    print(f"  [{mode}] {g.n:,} uzlů, {len(tiles)} dlaždic, {total / 1e6:.1f} MB gz, "
          f"vmax {v_bound:.2f} m/s ({time.time() - t0:.0f} s)", flush=True)
    info = {"n": int(g.n), "e": int(len(dst)), "tiles": len(tiles), "mb": round(total / 1e6, 1), "vmax": round(v_bound, 4)}
    if core_info:
        info["core"] = idx["core"]
    return rank, info


def _hidden_crossings(indptr, dst, x, y, sc, ef, hidden_sw) -> np.ndarray:
    """Přechod (do 30 m), jehož konec leží na skrytém chodníku, se taky skryje - ulici už kreslí
    vozovka nebo osa ulice a přechod by z ní trčel jako krátká příčka."""
    n = len(indptr) - 1
    src = np.repeat(np.arange(n, dtype=np.int64), np.diff(indptr))
    touch = np.zeros(n, bool)
    touch[src[hidden_sw]] = True
    touch[dst[hidden_sw]] = True
    ln = np.hypot(x[dst].astype(np.float64) - x[src], y[dst].astype(np.float64) - y[src]) / sc
    return ((ef & EF_CROSSING) != 0) & (touch[src] | touch[dst]) & (ln <= 30.0)


def _midline_arrays(segs) -> dict:
    """Úseky osy ulice do polí seřazených podle uzlu chodníku, který je vytvořil (= dlaždice)."""
    def ds(v):
        return np.clip(np.round(np.asarray(v, np.float64) * 10), 0, 65535).astype(np.uint16)

    if not segs:
        z = np.zeros(0)
        return {k: z.astype(np.int32) for k in ("tile_key", "x1", "y1", "x2", "y2", "na1", "nb1", "na2", "nb2")} | \
               {k: z.astype(np.uint16) for k in ("oa1", "ob1", "oa2", "ob2", "t")}
    e1 = [s[0] for s in segs]
    e2 = [s[1] for s in segs]
    key = np.array([e[2] for e in e1], np.int64)
    o = np.argsort(key, kind="stable")
    out = {"tile_key": key[o],
           "x1": np.round([e[0] for e in e1]).astype(np.int32)[o], "y1": np.round([e[1] for e in e1]).astype(np.int32)[o],
           "x2": np.round([e[0] for e in e2]).astype(np.int32)[o], "y2": np.round([e[1] for e in e2]).astype(np.int32)[o],
           "na1": np.array([e[2] for e in e1], np.int32)[o], "nb1": np.array([e[4] for e in e1], np.int32)[o],
           "na2": np.array([e[2] for e in e2], np.int32)[o], "nb2": np.array([e[4] for e in e2], np.int32)[o],
           "oa1": ds([e[3] for e in e1])[o], "ob1": ds([e[5] for e in e1])[o],
           "oa2": ds([e[3] for e in e2])[o], "ob2": ds([e[5] for e in e2])[o],
           "t": ds([s[2] for s in segs])[o]}
    return out


def _export_core(d: Path, tiles, tile_of, indptr, dst, w, ef, x, y, cfg) -> dict:
    """Jádro po dlaždicích: CT01 = uzly jádra dlaždice (místní index, souřadnice, stupeň), jejich
    hrany (cíl jako rozdíl od začátku dlaždice, čas 0,1 s, třída u přímé hrany / 0 u zkratky) a
    souřadnice cílů mimo dlaždici."""
    core, cs, cd, cw, cf = build_core(indptr, dst, w, ef, tile_of, cfg["level"])
    # zkratky delší než 6553 s (polní cesty přes velkou dlaždici) se do formátu nevejdou a do žádné
    # izochrony nepatří (nejdelší čas je 2 h u kola - přímé hrany sítě jsou vždy kratší)
    ok = (cw * 10 <= 65535) | (cf != 0)
    cs, cd, cw, cf = cs[ok], cd[ok], cw[ok], cf[ok]
    deg_all = np.bincount(cs, minlength=len(core))
    if deg_all.max() > 255:
        raise RuntimeError("jádro: uzel se stupněm > 255")
    w_ds = np.clip(np.round(cw * 10), 1, 65535)
    if (cw * 10 > 65535).any():
        raise RuntimeError("jádro: zkratka delší než 6553 s")
    total = 0
    # hrany jádra do dlaždice z jiných dlaždic (obrácený výpočet), podle cíle
    cin = np.flatnonzero(tile_of[cs] != tile_of[cd])
    cin = cin[np.argsort(cd[cin], kind="stable")]
    cin_dst = cd[cin]
    for i, (lo, hi) in enumerate(tiles):
        nodes = lo + np.flatnonzero(core[lo:hi])
        e0, e1 = np.searchsorted(cs, lo), np.searchsorted(cs, hi)
        tgt = cd[e0:e1]
        ext = np.flatnonzero((tgt < lo) | (tgt >= hi)).astype(np.uint32)
        ce = cin[np.searchsorted(cin_dst, lo):np.searchsorted(cin_dst, hi)]
        x0, y0 = int(x[lo:hi].min()), int(y[lo:hi].min())
        total += _gz(d / f"c{i}.bin.gz", [
            b"CT01" + struct.pack("<IIII", len(nodes), e1 - e0, len(ext), 1 | 2),
            (nodes - lo).astype(np.uint16).tobytes(), _planes(_delta(x[nodes], x0)), _planes(_delta(y[nodes], y0)),
            deg_all[nodes].astype(np.uint8).tobytes(),
            _planes((tgt - lo).astype(np.int32)), _planes(w_ds[e0:e1].astype(np.uint16)),
            cf[e0:e1].astype(np.uint8).tobytes(),
            ext.tobytes(), x[tgt[ext]].tobytes(), y[tgt[ext]].tobytes(),
            struct.pack("<I", len(ce)), cs[ce].astype(np.int32).tobytes(), (cd[ce] - lo).astype(np.uint16).tobytes(),
            w_ds[ce].astype(np.uint16).tobytes(), x[cs[ce]].tobytes(), y[cs[ce]].tobytes()])
    return {"nodes": int(core.sum()), "edges": int(len(cs)), "mb": round(total / 1e6, 2), "bytes": total}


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
    # kolo/auto k zastávce (kombinovaná docházka) - chybí-li graf, nikam se nenapojí
    acc_parts = []
    for m in ("bike", "car"):
        if m in ranks:
            an, ao = access_links(Graph.load(region, m), feed, m)
            acc_parts += [_planes(ranked(m, an)), _planes(np.clip(np.round(ao * 10), 0, 65535).astype(np.uint16))]
        else:
            acc_parts += [_planes(np.full(feed.n_stops, -1, np.int32)), _planes(np.zeros(feed.n_stops, np.uint16))]
    slack = np.maximum(feed.stop_min_transfer, TRANSFER_SLACK_S).astype(np.uint16)
    sx, sy = to_merc(feed.stop_lon, feed.stop_lat)
    # TR04: vše po bajtových rovinách, souřadnice jako rozdíly po sobě jdoucích zastávek, ukazatele
    # přestupů jako počty (-12 % proti TR03)
    sxi, syi = np.round(np.asarray(sx)).astype(np.int64), np.round(np.asarray(sy)).astype(np.int64)
    total = _gz(d / "stops.bin.gz", [
        b"TR04" + struct.pack("<II", feed.n_stops, len(links.fp_to)),
        _planes(node), _planes(off), _planes(slack), _planes(_delta(sxi, 0)), _planes(_delta(syi, 0)),
        _planes(np.diff(links.fp_ptr).astype(np.uint32)), _planes(links.fp_to.astype(np.uint32)),
        _planes(np.clip(links.fp_time, 0, 65535).astype(np.uint16)), *acc_parts])
    # názvy zastávek a linek (NM01) - načte se až s první trasou: zastávky, pak linky (číslo, druh, barva)
    def strs(a):
        return "\n".join(str(v) if v is not None and str(v) != "nan" else "" for v in a).encode("utf-8")

    rtype = feed.route_type.astype(np.uint8)
    rcolor = [("" if (c is None or str(c) in ("nan", "")) else str(c)) for c in feed.route_color] \
        if feed.route_color is not None else [""] * len(rtype)
    total += _gz(d / "names.bin.gz", [
        b"NM01" + struct.pack("<II", feed.n_stops, len(rtype)),
        struct.pack("<I", len(strs(feed.stop_name))), strs(feed.stop_name),
        struct.pack("<I", len(strs(feed.route_short))), strs(feed.route_short),
        rtype.tobytes(), struct.pack("<I", len(strs(rcolor))), strs(rcolor)])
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
        flags = (tt.st_board.astype(np.uint8) | (tt.st_alight.astype(np.uint8) << 1))
        # druh dopravy vzoru (route_type: 2 = vlak) - kolo s sebou jen do vlaku
        pat_type = feed.route_type[tt.pat_route].astype(np.uint8)
        # příznak 8 (zhuštěno, -45 % gz): délky vzorů místo ukazatelů, id zastávek u16, začátky spojů jako
        # rozdíl od předchozího spoje vzoru, místo časů od začátku spoje jízdní doba úseku a stání,
        # vše po bajtových rovinách. Příznak 4: linka vzoru (index do names.bin).
        t0d = np.diff(np.r_[np.int64(0), t0_trip])
        tstart = tt.pat_trip_ptr[:-1][trips_per > 0]
        t0d[tstart] = t0_trip[tstart]
        seg = arr_off.copy()
        seg[1:] = arr_off[1:] - dep_off[:-1]
        seg[first] = arr_off[first]
        stop_t = np.uint16 if feed.n_stops < 65536 else np.uint32
        total += _gz(d / f"tt-{day:%Y%m%d}.bin.gz", [
            b"TT03" + struct.pack("<IIIII", feed.n_stops, n_pat, tt.n_trips, len(tt.st_arr), wide | 2 | 4 | 8),
            _planes(plen.astype(np.uint32)), _planes(tt.pat_stops.astype(stop_t)),
            _planes(trips_per.astype(np.uint32)), _planes(t0d.astype(np.int32)),
            _planes(seg.astype(np.int32)), _planes((dep_off - arr_off).astype(np.int32)), flags.tobytes(),
            pat_type.tobytes(), _planes(tt.pat_route.astype(np.uint32))])
        dates.append(day.isoformat())
        day += dt.timedelta(days=1)
    print(f"  [transit] {feed.n_stops:,} zastávek, {len(dates)} dní, {total / 1e6:.1f} MB gz "
          f"({time.time() - t0:.0f} s)", flush=True)
    from .shapes import export_shapes   # tvary jízd po kolejích a silnicích (bez sítí rovně)
    shapes = export_shapes(region, feed, d)
    return {"from": lo.isoformat(), "to": hi.isoformat(), "dates": dates, "stops": int(feed.n_stops),
            **({"shapes": shapes} if shapes else {}),
            "area": "celá ČR (CIS JŘ, PID, IDS JMK)" if feed.name == "cz" else "PID (Praha a Středočeský kraj)",
            "feed": feed.name, "mb": round(total / 1e6, 1)}


def graph_rank(region: str, mode: str) -> np.ndarray:
    """Pořadí uzlů v exportu (globální Z-pořadí) - stejné jako v export_graph."""
    g = Graph.load(region, mode)
    order = np.argsort(morton_codes(g.x, g.y), kind="stable")
    rank = np.empty(g.n, np.int64)
    rank[order] = np.arange(g.n)
    return rank


def copy_pois(region: str, data: Path):
    """Index míst pro hledání (izochrony/pois.py, staví se s grafy) - bez něj aplikace hledá jen souřadnice."""
    src = C.GRAPH_DIR / region / "pois.json.gz"
    if src.exists():
        shutil.copy2(src, data / "pois.json.gz")
    else:
        print(f"  index míst {src} chybí (python -m izochrony.pois) - hledání podle názvu nebude", flush=True)


def export(region: str = C.DEFAULT_REGION, out: Path = C.ROOT / "site", modes=("walk", "bike", "car"),
           transit: bool = True, app_only: bool = False, transit_only: bool = False):
    out = Path(out)
    data = out / "data"
    data.mkdir(parents=True, exist_ok=True)
    for f in ("index.html", "sw.js", "icon.svg"):  # aplikace (web/)
        shutil.copy2(C.ROOT / "web" / f, out / f)
    (out / "engine").mkdir(exist_ok=True)           # engine (modul, worker, klient) - viz engine/README.md
    for f in (C.ROOT / "engine").glob("*.js"):
        shutil.copy2(f, out / "engine" / f.name)
    (out / "worker.js").unlink(missing_ok=True)     # před rozdělením na engine/ a web/
    (out / ".nojekyll").write_text("")
    copy_pois(region, data)
    if app_only:
        return
    if transit_only:   # dlaždice grafů beze změny (stejné grafy) - jen jízdní řády a napojení zastávek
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
    ap.add_argument("--app-only", action="store_true", help="jen zkopírovat aplikaci (web/) a engine (engine/*.js)")
    a = ap.parse_args()
    export(a.region, Path(a.out), a.modes, not a.no_transit, a.app_only)


if __name__ == "__main__":
    main()
