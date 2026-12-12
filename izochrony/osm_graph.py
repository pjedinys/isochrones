"""OSM .pbf -> routovací grafy (CSR) pro chůzi, kolo a auto.

Jeden průchod souborem (pyosmium, uzly s polohou), pak vše vektorově v numpy:
  * hrany = každý úsek cesty mezi dvěma po sobě jdoucími uzly,
  * váha = čas průjezdu v sekundách podle profilu,
  * ponechá se jen největší silně souvislá komponenta (ostrovy by kazily přichycení),
  * uzly se přerovnají po Mortonově křivce (lokalita paměti v Dijkstrovi).

Výstup: data/graph/<region>/<mode>.npz
"""
from __future__ import annotations

import argparse
import gc
import subprocess
import sys
import time
from array import array

import numpy as np
import osmium
from pyproj import Transformer
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import connected_components

from . import config as C
from . import dem
from .contract import contract
from .grade import SMOOTH_M, WAY_FLAT, WAY_STEPS, smooth_ref_heights
from .grade import apply as apply_grade
from .profiles import PROFILES, TAG_KEYS
from .turns import apply as apply_turns
from .turns import read_restrictions

MODES = ("walk", "bike", "car")
WAY_SIDEWALK = 4   # footway=sidewalk: na mapě skrýt, když vedle vede pochozí silnice
WAY_CROSSING = 8   # footway=crossing (přechod)
WAY_FOOTWAY = 16   # highway=footway bez footway=* (často neoznačený chodník podél ulice)

# Příznaky hran (eflag, uint8): bit 0 = chodník podél silnice - bity 1..5 = třída silnice tak, že
# bit k znamená "aspoň tak důležitá jako úroveň k" (1 dálnice/silnice pro motorová vozidla,
# 2 silnice I. tř., 3 II. tř., 4 III. tř., 5 místní a obytné ulice - ostatní žádný) - bit 6 = přechod,
# bit 7 = pěšina highway=footway bez upřesnění (jen pro kreslení). Kontrakce řetězců
# skládá příznaky bitovým AND -> řetězec dostane nejméně důležitou třídu (bez děr v hlavních silnicích
# to nevadí: třída se mění v křižovatkách, které se nekontrahují).
EF_SIDEWALK = 1
EF_CROSSING = 64
EF_FOOTWAY = 128
ROAD_CLASS = {"motorway": 1, "motorway_link": 1, "trunk": 1, "trunk_link": 1,
              "primary": 2, "primary_link": 2, "secondary": 3, "secondary_link": 3,
              "tertiary": 4, "tertiary_link": 4,
              "unclassified": 5, "residential": 5, "living_street": 5, "road": 5}
CLASS_BITS = np.array([0] + [sum(1 << k for k in range(c, 6)) for c in range(1, 7)], np.uint8)


def class_bit(level: int) -> int:
    """Bit eflag: hrana je aspoň tak důležitá jako úroveň `level` (1..5)."""
    return 1 << level


def haversine_m(lon1, lat1, lon2, lat2):
    r = 6371008.8
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dphi = p2 - p1
    dl = np.radians(lon2 - lon1)
    a = np.sin(dphi / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * r * np.arcsin(np.sqrt(a))


def read_osm(pbf, bbox, modes):
    """Vrátí surová pole cest: id uzlů, souřadnice (1e-7°), hranice cest a rychlosti."""
    node_ids = array("q")
    xs = array("i")
    ys = array("i")
    way_ptr = array("q", [0])
    speeds = {m: (array("f"), array("f")) for m in modes}
    no_snap = array("b")  # cesta, na kterou se nelze připojit z boku (dálnice)
    wflag = array("b")    # grade.WAY_FLAT (most/tunel), grade.WAY_STEPS (schody)
    wclass = array("b")   # ROAD_CLASS (1..6)
    way_ids = array("q")  # id cesty v OSM (zákazy odbočení)
    signals = array("q")

    if bbox:
        bx0, by0 = int(round(bbox[0] * 1e7)), int(round(bbox[1] * 1e7))
        bx1, by1 = int(round(bbox[2] * 1e7)), int(round(bbox[3] * 1e7))

    fp = (osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
          .with_locations("flex_mem")
          .with_filter(osmium.filter.KeyFilter("highway")))
    n_ways = 0
    t0 = time.time()
    for obj in fp:
        if obj.is_node():
            if obj.tags.get("highway") == "traffic_signals":
                signals.append(obj.id)
            continue
        tags = {k: obj.tags.get(k) for k in TAG_KEYS if k in obj.tags}
        sp = {m: PROFILES[m](tags) for m in modes}
        if not any(f > 0 or b > 0 for f, b in sp.values()):
            continue
        refs = obj.nodes
        if len(refs) < 2:
            continue
        loc = [(n.ref, n.x, n.y) for n in refs]
        if bbox and not any(bx0 <= x <= bx1 and by0 <= y <= by1 for _, x, y in loc):
            continue
        for ref, x, y in loc:
            node_ids.append(ref)
            xs.append(x)
            ys.append(y)
        way_ptr.append(len(node_ids))
        for m in modes:
            speeds[m][0].append(sp[m][0])
            speeds[m][1].append(sp[m][1])
        no_snap.append(1 if tags.get("highway") in C.CAR_NO_SNAP else 0)
        wflag.append((WAY_FLAT if tags.get("bridge", "no") != "no" or tags.get("tunnel", "no") != "no" else 0)
                     | (WAY_STEPS if tags.get("highway") == "steps" else 0)
                     | (WAY_SIDEWALK if tags.get("footway") == "sidewalk" else 0)
                     | (WAY_CROSSING if tags.get("footway") == "crossing" else 0)
                     | (WAY_FOOTWAY if tags.get("highway") == "footway" and "footway" not in tags else 0))
        wclass.append(ROAD_CLASS.get(tags.get("highway"), 6))
        way_ids.append(obj.id)
        n_ways += 1
        if n_ways % 500_000 == 0:
            print(f"  {n_ways:,} cest, {len(node_ids):,} uzlů, {time.time() - t0:.0f} s", flush=True)
    print(f"  OSM načteno: {n_ways:,} cest, {len(node_ids):,} odkazů na uzly, "
          f"{len(signals):,} semaforů, {time.time() - t0:.0f} s", flush=True)
    return (np.frombuffer(node_ids, np.int64), np.frombuffer(xs, np.int32),
            np.frombuffer(ys, np.int32), np.frombuffer(way_ptr, np.int64),
            {m: (np.frombuffer(f, np.float32), np.frombuffer(b, np.float32))
             for m, (f, b) in speeds.items()},
            np.frombuffer(no_snap, np.int8), np.frombuffer(signals, np.int64), np.frombuffer(wflag, np.int8),
            np.frombuffer(wclass, np.int8), np.frombuffer(way_ids, np.int64))


def morton_order(x, y):
    """Pořadí uzlů po Z-křivce (16 bitů na osu)."""
    def q(v):
        v = (v - v.min()) / max(np.ptp(v), 1e-9)
        return (v * 65535).astype(np.uint64)

    def spread(v):
        v = (v | (v << np.uint64(8))) & np.uint64(0x00FF00FF)
        v = (v | (v << np.uint64(4))) & np.uint64(0x0F0F0F0F)
        v = (v | (v << np.uint64(2))) & np.uint64(0x33333333)
        v = (v | (v << np.uint64(1))) & np.uint64(0x55555555)
        return v

    code = spread(q(x)) | (spread(q(y)) << np.uint64(1))
    return np.argsort(code, kind="stable")


def _seg_lengths(u, v, x7, y7, chunk=2_000_000):
    """Délky úseků (m, float32) po blocích - plný haversine by na celé ČR zabral GB."""
    out = np.empty(len(u), np.float32)
    for i in range(0, len(u), chunk):
        a, b = u[i:i + chunk], v[i:i + chunk]
        out[i:i + chunk] = haversine_m(x7[a] * 1e-7, y7[a] * 1e-7, x7[b] * 1e-7, y7[b] * 1e-7)
    return out


def build_mode(mode, inv, x7, y7, way_ptr, fwd, bwd, way_no_snap, is_sig, h_ref=None, wflag=None, wclass=None,
               restr=None):
    """inv: index unikátního uzlu pro každý odkaz cesty - x7/y7: souřadnice uzlů v 1e-7°."""
    n = len(x7)
    way_of = np.repeat(np.arange(len(way_ptr) - 1, dtype=np.int32), np.diff(way_ptr))
    allowed = (fwd > 0) | (bwd > 0)
    # úseky (i, i+1) uvnitř jedné cesty, jen cesty povolené tomuto módu
    seg = np.flatnonzero((way_of[:-1] == way_of[1:]) & allowed[way_of[:-1]]).astype(np.int32)
    w_of = way_of[seg]
    del way_of
    u = inv[seg]
    v = inv[seg + 1]
    nz = u != v
    u, v, w_of, seg = u[nz], v[nz], w_of[nz], seg[nz]
    del nz
    length = _seg_lengths(u, v, x7, y7)
    f = fwd[w_of]
    b = bwd[w_of]
    if h_ref is not None and mode in ("walk", "bike"):
        # sklon z vyhlazených výšek - stoupání ve směru cesty kladné
        slope = (h_ref[seg + 1] - h_ref[seg]) / np.maximum(length, 1.0)
        f, b = apply_grade(mode, f, b, slope, wflag[w_of])
        up = np.nan_to_num(slope) > 0.03
        print(f"  [{mode}] sklon: {np.isfinite(slope).mean():.1%} úseků s výškou, "
              f"{up.mean():.1%} stoupá přes 3 %", flush=True)
        del slope, up

    # uzel je "přichytitelný", když leží na aspoň jedné ne-dálniční cestě
    snap = np.zeros(n, bool)
    if mode == "car":
        ok = way_no_snap[w_of] == 0
        snap[u[ok]] = True
        snap[v[ok]] = True
        del ok
    else:
        snap[u] = True
        snap[v] = True
    sw_seg = ((wflag[w_of] & WAY_SIDEWALK) != 0) if wflag is not None else np.zeros(len(w_of), bool)
    sw_seg = sw_seg.astype(np.uint8) * np.uint8(EF_SIDEWALK)
    if wflag is not None:
        wf = wflag[w_of]
        sw_seg |= np.where((wf & WAY_CROSSING) != 0, np.uint8(EF_CROSSING), np.uint8(0))
        sw_seg |= np.where((wf & WAY_FOOTWAY) != 0, np.uint8(EF_FOOTWAY), np.uint8(0))
        del wf
    if wclass is not None:
        sw_seg |= CLASS_BITS[wclass[w_of]]
    way_seg = w_of if restr is not None else None   # cesta každého úseku (zákazy odbočení)
    del w_of
    del seg
    fm, bm = f > 0, b > 0
    sw = np.concatenate([sw_seg[fm], sw_seg[bm]]).astype(np.uint8)
    del sw_seg
    src = np.concatenate([u[fm], v[bm]])
    dst = np.concatenate([v[fm], u[bm]])
    way_e = np.concatenate([way_seg[fm], way_seg[bm]]) if way_seg is not None else None
    del way_seg
    sec = np.concatenate([length[fm] / (f[fm] / np.float32(3.6)), length[bm] / (b[bm] / np.float32(3.6))])
    del u, v, f, b, fm, bm, length
    if mode == "car":
        sec += np.where(is_sig[dst], np.float32(C.CAR_SIGNAL_DELAY_S), np.float32(0))
    if way_e is not None:
        # zákazy odbočení: uzel se zákazem se pro vjezdy ze zakázaných směrů rozdělí (turns.py)
        add_from, add_src, new_dst, copy_of = apply_turns(n, src, dst, way_e, restr)
        del way_e
        if len(copy_of):
            src = np.concatenate([src, add_src.astype(src.dtype)])
            dst = np.concatenate([new_dst, new_dst[add_from]]).astype(src.dtype)
            sec = np.concatenate([sec, sec[add_from]])
            sw = np.concatenate([sw, sw[add_from]])
            x7 = np.concatenate([x7, x7[copy_of]])
            y7 = np.concatenate([y7, y7[copy_of]])
            snap = np.concatenate([snap, np.zeros(len(copy_of), bool)])
            n += len(copy_of)
        del add_from, add_src, new_dst, copy_of

    # jen uzly použité tímto módem
    used = np.zeros(n, bool)
    used[src] = True
    used[dst] = True
    old = np.flatnonzero(used).astype(np.int32)
    del used
    remap = np.full(n, -1, np.int32)
    remap[old] = np.arange(len(old), dtype=np.int32)
    src, dst = remap[src], remap[dst]
    del remap
    m = len(old)

    g = csr_matrix((np.ones(len(src), np.int8), (src, dst)), shape=(m, m))
    ncomp, labels = connected_components(g, directed=True, connection="strong")
    del g
    gc.collect()
    keep_n = labels == np.bincount(labels).argmax()
    del labels
    print(f"  [{mode}] {m:,} uzlů, {len(src):,} hran, {ncomp:,} komponent; "
          f"největší {keep_n.sum():,} uzlů ({keep_n.mean():.1%})", flush=True)
    ek = keep_n[src] & keep_n[dst]
    src, dst, sec, sw = src[ek], dst[ek], sec[ek], sw[ek]
    del ek
    remap = np.full(m, -1, np.int32)
    remap[keep_n] = np.arange(int(keep_n.sum()), dtype=np.int32)
    src, dst = remap[src], remap[dst]
    old = old[keep_n]
    del remap, keep_n
    snap = snap[old]
    lon = x7[old] * 1e-7
    lat = y7[old] * 1e-7
    del old
    gc.collect()

    # kontrakce řetězců (délky v plochojevném EPSG:3035)
    mx, my = Transformer.from_crs("EPSG:4326", C.METRIC_CRS, always_xy=True).transform(lon, lat)
    n0 = len(lon)
    kept, src, dst, sec, sw = contract(n0, src, dst, sec, mx, my, C.MAX_CHAIN_M[mode], edge_flag=sw)
    del mx, my
    gc.collect()
    lon, lat, snap = lon[kept], lat[kept], snap[kept]
    del kept
    print(f"  [{mode}] kontrakce: {n0:,} -> {len(lon):,} uzlů ({len(lon) / n0:.0%}), {len(src):,} hran",
          flush=True)

    # souřadnice v Web Mercatoru (stejná projekce jako mapa)
    x, y = Transformer.from_crs("EPSG:4326", C.GRAPH_CRS, always_xy=True).transform(lon, lat)
    del lon, lat
    order = morton_order(x, y)
    rank = np.empty(len(order), np.int32)
    rank[order] = np.arange(len(order), dtype=np.int32)
    src, dst = rank[src], rank[dst]
    x, y, snap = x[order], y[order], snap[order]
    del order, rank

    o = np.lexsort((dst, src))
    src, dst, sec, sw = src[o], dst[o], sec[o], sw[o]
    del o
    nn = len(x)
    indptr = np.zeros(nn + 1, np.int64)
    np.add.at(indptr, src.astype(np.int64) + 1, 1)
    indptr = np.cumsum(indptr)
    out = dict(x=x.astype(np.float32), y=y.astype(np.float32), snap=snap, indptr=indptr,
               indices=dst.astype(np.int32), weights=sec.astype(np.float32), eflag=sw.astype(np.uint8))
    out.update(grid_index(x, y, snap))
    return out


def grid_index(x, y, snap, cell=C.SNAP_GRID_M):
    """Mřížkový prostorový index přichytitelných uzlů (místo KD-stromu: nic se
    nestaví při načtení a zabere zlomek paměti)."""
    idx = np.flatnonzero(snap)
    x0, y0 = float(x.min()) - 1, float(y.min()) - 1
    nx = int((x.max() - x0) // cell) + 1
    ny = int((y.max() - y0) // cell) + 1
    cid = ((y[idx] - y0) // cell).astype(np.int64) * nx + ((x[idx] - x0) // cell).astype(np.int64)
    o = np.argsort(cid, kind="stable")
    ptr = np.zeros(nx * ny + 1, np.int64)
    np.add.at(ptr, cid + 1, 1)
    return dict(gi_x0=np.float64(x0), gi_y0=np.float64(y0), gi_cell=np.float64(cell), gi_nx=np.int64(nx),
                gi_ny=np.int64(ny), gi_ptr=np.cumsum(ptr), gi_nodes=idx[o].astype(np.int32))


def _restriction_indices(restr, uniq, way_ids):
    """OSM id -> indexy uzlů (uniq je seřazené) a cest - zákazy mimo načtené cesty se vynechají."""
    if not restr:
        return None
    wo = np.argsort(way_ids, kind="stable")
    ws = way_ids[wo]

    def widx(ids):
        i = np.clip(np.searchsorted(ws, ids), 0, len(ws) - 1)
        return np.where(ws[i] == ids, wo[i], -1)

    kind = np.array([1 if r[0] == "only" else 0 for r in restr], np.int8)
    fw, tw = widx(np.array([r[1] for r in restr], np.int64)), widx(np.array([r[3] for r in restr], np.int64))
    via = np.array([r[2] for r in restr], np.int64)
    vi = np.clip(np.searchsorted(uniq, via), 0, len(uniq) - 1)
    vn = np.where(uniq[vi] == via, vi, -1)
    ok = (fw >= 0) & (tw >= 0) & (vn >= 0)
    return kind[ok], fw[ok], vn[ok], tw[ok]


def build(region: str, modes=None, pbf=C.OSM_PBF, separate: bool = True):
    """Postaví grafy - víc módů = každý v samostatném procesu (paměť se mezi nimi vrátí)."""
    reg = C.REGIONS[region]
    modes = list(modes or reg["modes"])
    if separate and len(modes) > 1:
        for m in modes:
            subprocess.run([sys.executable, "-m", "izochrony.osm_graph", "--region", region, "--modes", m],
                           check=True)
        return
    out = C.GRAPH_DIR / region
    out.mkdir(parents=True, exist_ok=True)
    print(f"Region {region}: {reg['label']}, módy {modes}", flush=True)
    ids, xs, ys, way_ptr, speeds, no_snap, signals, wflag, wclass, way_ids = read_osm(pbf, reg["bbox"], modes)
    uniq, first_idx, inv = np.unique(ids, return_index=True, return_inverse=True)
    del ids
    restr = None
    if "car" in modes:
        restr = _restriction_indices(read_restrictions(pbf), uniq, way_ids)
    del way_ids
    inv = inv.astype(np.int32)
    x7, y7 = xs[first_idx], ys[first_idx]
    del xs, ys, first_idx
    is_sig = np.isin(uniq, signals)
    del uniq, signals
    gc.collect()
    h_ref = None
    if any(m in ("walk", "bike") for m in modes):
        if dem.available():
            t0 = time.time()
            h_node = dem.sample_wgs(x7 * 1e-7, y7 * 1e-7)
            seglen = _seg_lengths(inv[:-1], inv[1:], x7, y7)
            h_ref = smooth_ref_heights(h_node[inv], seglen, way_ptr, wflag, SMOOTH_M)
            print(f"  výšky: {np.isfinite(h_node).mean():.1%} uzlů z DMR 5G ({time.time() - t0:.0f} s)", flush=True)
            del h_node, seglen
            gc.collect()
        else:
            print("  VAROVÁNÍ: chybí výškopis (python -m izochrony.dem) - chůze a kolo bez sklonu", flush=True)
    for mode in modes:
        t0 = time.time()
        g = build_mode(mode, inv, x7, y7, way_ptr, *speeds[mode], no_snap, is_sig, h_ref, wflag, wclass,
                       restr if mode == "car" else None)
        tmp = out / f"{mode}.npz.part"   # zápis přes dočasný soubor: přerušený build nenechá rozbitý graf
        with open(tmp, "wb") as fh:
            np.savez(fh, **g)
        tmp.replace(out / f"{mode}.npz")
        print(f"  [{mode}] uloženo {out / (mode + '.npz')}: {len(g['x']):,} uzlů, "
              f"{len(g['indices']):,} hran ({time.time() - t0:.0f} s)", flush=True)
        del g
        gc.collect()


def main():
    ap = argparse.ArgumentParser(description="Postaví routovací grafy z OSM.")
    ap.add_argument("--region", default=C.DEFAULT_REGION, choices=list(C.REGIONS))
    ap.add_argument("--modes", nargs="*", choices=MODES)
    args = ap.parse_args()
    build(args.region, args.modes)


if __name__ == "__main__":
    main()
