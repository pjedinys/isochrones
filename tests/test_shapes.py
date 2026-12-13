"""Tvary jízd MHD (izochrony/shapes.py): cesta mezi zastávkami vede po síti svého druhu, nesmyslná
oklika ani zastávka daleko od sítě tvar nemají (jízda pak zůstane rovná). Engine kreslí vlak po kolejích."""
import json
import shutil
import subprocess

import numpy as np
import pytest

from izochrony import config as C
from izochrony import shapes as SH

SITE = C.ROOT / "site"


def test_kind_of():
    assert SH.kind_of(0) == SH.K_TRAM and SH.kind_of(1) == SH.K_METRO and SH.kind_of(2) == SH.K_RAIL
    assert SH.kind_of(3) == SH.K_ROAD and SH.kind_of(11) == SH.K_ROAD and SH.kind_of(800) == SH.K_ROAD
    assert SH.kind_of(7) == -1 and SH.kind_of(4) == -1   # lanovka a přívoz rovně


def _net(xs, ys, edges, name="road", flag=1):
    n = len(xs)
    src = np.array([e[0] for e in edges] + [e[1] for e in edges], np.int64)
    dst = np.array([e[1] for e in edges] + [e[0] for e in edges], np.int64)
    # cena jako v sítích: silnice čas (s) při 8 m/s, koleje délka (m) - jednotky 3857 / 1,56 = metry
    w = (np.hypot(np.array(xs)[src] - np.array(xs)[dst], np.array(ys)[src] - np.array(ys)[dst]) / 1.56
         / (8.0 if name == "road" else 1.0)).astype(np.float32)
    o = np.lexsort((dst, src))
    src, dst, w = src[o], dst[o], w[o]
    ptr = np.zeros(n + 1, np.int64)
    np.add.at(ptr, src + 1, 1)
    return {f"{name}_x": np.array(xs, np.int32), f"{name}_y": np.array(ys, np.int32), f"{name}_ptr": np.cumsum(ptr),
            f"{name}_idx": dst.astype(np.int32), f"{name}_w": w, f"{name}_eflag": np.full(len(dst), flag, np.uint8),
            f"{name}_nflag": np.full(n, flag, np.uint8)}


def test_path_follows_network():
    y0 = 6_400_000   # ~50° s. š.
    # silnice do L: (0,0) -> (2000,0) -> (2000,2000), zastávky na koncích; třetí zastávka daleko od sítě
    xs, ys = [0, 1000, 2000, 2000, 2000], [y0, y0, y0, y0 + 1000, y0 + 2000]
    net = _net(xs, ys, [(0, 1), (1, 2), (2, 3), (3, 4)])
    net.update(_net([0], [0], [], "rail", 4))
    sx = np.array([0.0, 2000.0, 50_000.0])
    sy = np.array([y0, y0 + 2000.0, y0])
    A, B, K = np.array([0, 0]), np.array([1, 2]), np.array([SH.K_ROAD, SH.K_ROAD], np.int8)
    out = SH.compute_shapes(net, sx, sy, A, B, K)
    assert [o[0] for o in out] == [0]                 # zastávka mimo síť: bez tvaru
    _, px, py = out[0]
    assert (px[0], py[0]) == (0, y0) and (px[-1], py[-1]) == (2000, y0 + 2000)
    assert any(x == 2000 and y == y0 for x, y in zip(px, py))   # roh L, ne úhlopříčka


def test_detour_rejected():
    y0 = 6_400_000
    # zastávky 500 m od sebe, síť mezi nimi jen oklikou přes 20 km -> rovně (bez tvaru)
    xs, ys = [0, 0, 500, 500], [y0, y0 + 10_000, y0 + 10_000, y0]
    net = _net(xs, ys, [(0, 1), (1, 2), (2, 3)])
    net.update(_net([0], [0], [], "rail", 4))
    out = SH.compute_shapes(net, np.array([0.0, 500.0]), np.array([y0, y0 + 0.0]), np.array([0]), np.array([1]),
                            np.array([SH.K_ROAD], np.int8))
    assert out == []


@pytest.mark.skipif(not (SITE / "data" / "transit" / "shapes").exists() or shutil.which("node") is None,
                    reason="chybí export s tvary jízd nebo Node")
def test_engine_rides_follow_shapes():
    meta = json.loads((SITE / "data" / "meta.json").read_text(encoding="utf-8"))
    day = meta["transit"]["dates"][min(3, len(meta["transit"]["dates"]) - 1)]
    q = {"mode": "transit", "lat": 50.06958, "lon": 14.42946, "minutes": 60, "date": day, "depS": 8 * 3600,
         "to": [50.02750, 15.20130]}   # Praha -> Kolín: metro a vlak
    res = subprocess.run(["node", str(C.ROOT / "tests" / "shape_route_check.mjs"), str(SITE), json.dumps(q)],
                         capture_output=True, text=True, encoding="utf-8", check=True, timeout=600)
    rides = json.loads(res.stdout)
    assert rides, rides
    train = [r for r in rides if r["type"] == 2]
    assert train and all(r["points"] > 5 * (r["stops"] + 1) for r in train), rides   # po kolejích, ne rovně
