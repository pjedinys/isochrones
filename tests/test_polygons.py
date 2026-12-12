import numpy as np

from izochrony import config as C
from izochrony.graph import Graph
from izochrony.osm_graph import grid_index
from izochrony.polygons import isochrone_polygons


def lattice(n=81, step=10.0, speed=1.0):
    """Čtvercová mřížka nxn uzlů, krok 10 m, 1 m/s, obousměrné hrany.

    Leží u rovníku na nultém poledníku: měřítko Mercatoru je tam 1, takže
    jednotky EPSG:3857 = metry a plochy přes EPSG:3035 se dají srovnat přímo.
    """
    idx = np.arange(n * n).reshape(n, n)
    pairs = np.concatenate([np.column_stack([idx[:, :-1].ravel(), idx[:, 1:].ravel()]),
                            np.column_stack([idx[:-1, :].ravel(), idx[1:, :].ravel()])])
    src = np.r_[pairs[:, 0], pairs[:, 1]]
    dst = np.r_[pairs[:, 1], pairs[:, 0]]
    o = np.lexsort((dst, src))
    src, dst = src[o], dst[o]
    indptr = np.zeros(n * n + 1, np.int64)
    np.add.at(indptr, src + 1, 1)
    yy, xx = np.divmod(np.arange(n * n), n)
    x = (xx * step).astype(np.float32)
    y = (yy * step).astype(np.float32)
    snap = np.ones(n * n, bool)
    gi = grid_index(x, y, snap, cell=100.0)
    g = Graph("walk", x, y, snap, np.cumsum(indptr), dst.astype(np.int32),
              np.full(len(dst), step / speed, np.float32),
              (float(gi["gi_x0"]), float(gi["gi_y0"]), float(gi["gi_cell"]), int(gi["gi_nx"]), int(gi["gi_ny"]),
               gi["gi_ptr"], gi["gi_nodes"]))
    return g, idx[n // 2, n // 2]


def test_lattice_isochrone_is_diamond():
    g, c = lattice()
    dist, vis = g.run(np.array([c]), np.array([0.0]), 300.0)
    radius = 30.0
    fc = isochrone_polygons(g, dist, vis, [200 / 60], (float(g.x[c]), float(g.y[c])), cell=5.0, radius=radius)
    area = fc["features"][0]["properties"]["area_km2"] * 1e6
    diamond = 2 * 200.0 ** 2            # |x| + |y| <= 200 m po mřížce
    v_off = C.WALK_KMH / 3.6 / C.OFFNET_DETOUR
    grow = min(radius, 200 * v_off)
    upper = 2 * (200.0 + grow) ** 2
    assert diamond * 0.97 <= area <= upper * 1.03, (area, diamond, upper)


def test_bands_sum_to_cumulative():
    g, c = lattice()
    dist, vis = g.run(np.array([c]), np.array([0.0]), 400.0)
    o = (float(g.x[c]), float(g.y[c]))
    cum = isochrone_polygons(g, dist, vis, [1, 2, 3], o, cell=5.0)
    bands = isochrone_polygons(g, dist, vis, [1, 2, 3], o, cell=5.0, bands=True)
    for a, b in zip(cum["features"], bands["features"]):
        assert abs(a["properties"]["area_km2"] - b["properties"]["area_km2"]) <= 0.0005


def test_nearest_grid_index():
    g, c = lattice()
    # bod 3 m od uzlu (400, 400) -> ten uzel - vzdálenost na rovníku = metry
    lon, lat = 400 / 6378137 * 180 / np.pi, 0.0
    lat = np.degrees(2 * np.arctan(np.exp(403 / 6378137)) - np.pi / 2)
    nodes, d = g.nearest(lon, lat, k=2, max_dist=50)
    assert g.x[nodes[0, 0]] == 400 and g.y[nodes[0, 0]] == 400
    assert abs(d[0, 0] - 3.0) < 0.05
