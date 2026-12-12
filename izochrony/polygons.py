"""Časy v uzlech sítě -> polygony izochron (export ploch - mapa kreslí čáry).

Souřadnice jsou v EPSG:3857 - `scale` = jednotek Mercatoru na 1 m na zemi (1/cos φ).

1. Každá dosažená hrana se projde po krocích ~ velikost buňky a čas v každém bodě
   (čas výchozího uzlu + poměrná část času hrany) se zapíše do rastru jako minimum.
   Částečně projeté hrany se tak uříznou přesně na limitu, ne až na dalším uzlu.
2. Šíření mimo síť: pro každou dosaženou buňku min(t + vzdálenost * zajížďka / chůze)
   do poloměru R (řídká min-plus konvoluce, počítá jen z obsazených buněk).
3. Vyplněné izolinie (contourpy) -> polygony s dírami -> WGS84 GeoJSON.
"""
from __future__ import annotations

import contourpy
import numpy as np
import shapely
from numba import njit

from . import config as C
from .graph import Graph, merc_to_metric, merc_to_wgs

BIG = np.float32(1e9)


@njit(cache=True, nogil=True)
def _bounds(indptr, indices, weights, x, y, dist, nodes, t_max, mask, use_mask):
    x0 = y0 = np.inf
    x1 = y1 = -np.inf
    for u in nodes:
        du = dist[u]
        if du > t_max:
            continue
        x0 = min(x0, x[u]); x1 = max(x1, x[u])
        y0 = min(y0, y[u]); y1 = max(y1, y[u])
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            if use_mask and not (mask[u] and mask[v]):
                continue
            f = min(1.0, (t_max - du) / max(weights[k], 1e-6))
            px = x[u] + f * (x[v] - x[u])
            py = y[u] + f * (y[v] - y[u])
            x0 = min(x0, px); x1 = max(x1, px)
            y0 = min(y0, py); y1 = max(y1, py)
    return x0, y0, x1, y1


@njit(cache=True, nogil=True)
def _splat(grid, x0, y0, cell, step, indptr, indices, weights, x, y, dist, nodes, t_max, mask, use_mask):
    ny, nx = grid.shape
    for u in nodes:
        du = dist[u]
        if du > t_max:
            continue
        ix = int((x[u] - x0) / cell + 0.5)
        iy = int((y[u] - y0) / cell + 0.5)
        if du < grid[iy, ix]:
            grid[iy, ix] = du
        for k in range(indptr[u], indptr[u + 1]):
            v = indices[k]
            if use_mask and not (mask[u] and mask[v]):
                continue
            w = max(weights[k], 1e-6)
            fmax = min(1.0, (t_max - du) / w)
            dx = x[v] - x[u]
            dy = y[v] - y[u]
            n = max(1, int(np.ceil(np.hypot(dx, dy) * fmax / step)))
            for j in range(1, n + 1):
                f = fmax * j / n
                t = du + w * f
                ix = int((x[u] + dx * f - x0) / cell + 0.5)
                iy = int((y[u] + dy * f - y0) / cell + 0.5)
                if t < grid[iy, ix]:
                    grid[iy, ix] = t


@njit(cache=True, nogil=True)
def _spread(grid, out, r, kernel, t_max):
    """out = min přes okolí (grid + kernel) - kernel je (2r+1)^2, mimo kruh +inf."""
    ny, nx = grid.shape
    for iy in range(ny):
        for ix in range(nx):
            v = grid[iy, ix]
            if v > t_max:
                continue
            for dy in range(-r, r + 1):
                yy = iy + dy
                if yy < 0 or yy >= ny:
                    continue
                for dx in range(-r, r + 1):
                    xx = ix + dx
                    if xx < 0 or xx >= nx:
                        continue
                    t = v + kernel[dy + r, dx + r]
                    if t < out[yy, xx]:
                        out[yy, xx] = t


def time_raster(g: Graph, dist, visited, t_max, origin_xy, cell, radius, mask_nodes=None,
                max_cells=3_000_000, origin_t=0.0, scale=1.0):
    """Rastr časů (s) včetně šíření mimo síť - vrací (gx, gy, grid, cell)."""
    use_mask = mask_nodes is not None
    mask = mask_nodes if use_mask else np.zeros(1, np.bool_)
    nodes = np.asarray(visited, np.int64)
    bx0, by0, bx1, by1 = _bounds(g.indptr, g.indices, g.weights, g.x, g.y, dist, nodes, float(t_max),
                                 mask, use_mask)
    ox, oy = origin_xy
    bx0, by0 = min(bx0, ox), min(by0, oy)
    bx1, by1 = max(bx1, ox), max(by1, oy)
    pad = radius + 2 * cell
    area = (bx1 - bx0 + 2 * pad) * (by1 - by0 + 2 * pad)
    cell = max(cell, float(np.sqrt(area / max_cells)))
    pad = radius + 2 * cell
    x0, y0 = bx0 - pad, by0 - pad
    nx = int(np.ceil((bx1 + pad - x0) / cell)) + 1
    ny = int(np.ceil((by1 + pad - y0) / cell)) + 1
    grid = np.full((ny, nx), BIG, np.float32)
    _splat(grid, x0, y0, cell, cell * 0.7, g.indptr, g.indices, g.weights, g.x, g.y, dist, nodes,
           float(t_max), mask, use_mask)
    ix, iy = int((ox - x0) / cell + 0.5), int((oy - y0) / cell + 0.5)
    grid[iy, ix] = min(grid[iy, ix], origin_t)

    # při hrubé buňce (velké izochrony) musí šíření sahat aspoň přes sousední buňky,
    # jinak polygon pokryje jen samotné silnice a plocha vyjde nesmyslně malá
    radius = max(radius, 2.0 * cell)
    r = max(int(np.ceil(radius / cell)), 1)
    oy_, ox_ = np.mgrid[-r:r + 1, -r:r + 1]
    d = np.hypot(ox_, oy_) * cell
    kernel = np.where(d <= radius + 1e-6, d / scale * C.OFFNET_DETOUR / (C.WALK_KMH / 3.6),
                      np.inf).astype(np.float32)
    out = np.full_like(grid, BIG)
    _spread(grid, out, r, kernel, np.float32(t_max))
    gx = x0 + np.arange(nx) * cell
    gy = y0 + np.arange(ny) * cell
    return gx, gy, out, cell


def contour_polygons(gx, gy, grid, levels_s, cell, bands=False):
    """Polygony pro každou úroveň v metrických souřadnicích: kumulativní (0..T),
    nebo s bands=True pásma (T_předchozí..T) - ta se nepřekrývají."""
    gen = contourpy.contour_generator(gx, gy, grid, fill_type=contourpy.FillType.OuterOffset,
                                      name="serial")
    raw = []  # (index úrovně, Polygon)
    prev = -1.0
    for li, t in enumerate(levels_s):
        # částečně projeté hrany končí přesně na t_max - izolinie přesně v té hodnotě
        # dává degenerované (samodotykové) prstence -> o 0,25 s níž
        upper = float(t) - 0.25
        pts_list, offs_list = gen.filled(prev if bands else -1.0, upper)
        prev = upper
        for pts, offs in zip(pts_list, offs_list):
            rings = [pts[offs[i]:offs[i + 1]] for i in range(len(offs) - 1)]
            if len(rings[0]) < 4 or abs(_ring_area(rings[0])) < (2 * cell) ** 2:
                continue
            if bands:
                # díra v pásmu = bližší pásmo - zahodit ji by pásma překrylo
                holes = [r for r in rings[1:] if len(r) >= 4]
            else:
                holes = [r for r in rings[1:] if len(r) >= 4 and abs(_ring_area(r)) > (3 * cell) ** 2]
            raw.append((li, shapely.Polygon(rings[0], holes)))
    if not raw:
        return [shapely.MultiPolygon() for _ in levels_s]
    lvl = np.array([li for li, _ in raw])
    arr = np.array([p for _, p in raw], dtype=object)
    # Surový výstup contourpy je validní. Zjednodušení po prstencích (Douglas-Peucker)
    # ale kříží blízké hranice - obrys pásma a jeho díru: u auta na 2 h po ČR ~1 500
    # vadných kusů - shapely.simplify zase opravuje přes buffer(0) a s tisíci děr trvá
    # sekundy. coverage_simplify (topologii zachovávající Visvalingam-Whyatt) po
    # jednotlivých polygonech nekříží prstence téhož polygonu. Společně přes všechna
    # pásma to nejde: hranice sousedních pásem nejsou bod po bodu totožné.
    tol = cell * 0.35
    for i in range(len(arr)):
        arr[i] = shapely.coverage_simplify(arr[i:i + 1], tol)[0]
    out = []
    for li in range(len(levels_s)):
        parts = [q for g in arr[lvl == li] for q in _polygons_of(g)]
        out.append(shapely.MultiPolygon(parts) if parts else shapely.MultiPolygon())
    return out



def _ring_area(r):
    # prstence z contourpy jsou uzavřené (poslední bod = první)
    x, y = r[:, 0] - r[0, 0], r[:, 1] - r[0, 1]
    return 0.5 * float(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1]))


def _polygons_of(geom):
    if geom.is_empty:
        return
    if geom.geom_type == "Polygon":
        yield geom
    elif hasattr(geom, "geoms"):
        for g in geom.geoms:
            yield from _polygons_of(g)


def _round_valid(p, grid):
    try:
        return shapely.set_precision(p, grid)
    except shapely.errors.GEOSException:
        try:
            return shapely.set_precision(shapely.make_valid(p), grid)
        except shapely.errors.GEOSException:
            return p


def geom_to_wgs_geojson(geom, grid=1e-6):
    """Do WGS84 a na mřížku 1e-6° (~0,1 m). Prosté zaokrouhlení souřadnic by blízké
    prstence zkřížilo nebo zkolabovalo - set_precision po polygonech zachová validitu."""
    parts = list(_polygons_of(geom))
    if not parts:
        return {"type": "MultiPolygon", "coordinates": []}
    arr = shapely.transform(np.array(parts, dtype=object),
                            lambda c: np.column_stack(merc_to_wgs(c[:, 0], c[:, 1])))
    try:
        arr = shapely.set_precision(arr, grid)
    except shapely.errors.GEOSException:
        arr = [_round_valid(p, grid) for p in arr]

    def ring(r):
        return np.round(np.asarray(r.coords), 6).tolist()

    return {"type": "MultiPolygon",
            "coordinates": [[ring(q.exterior)] + [ring(h) for h in q.interiors]
                            for p in arr for q in _polygons_of(p)]}


def isochrone_polygons(g: Graph, dist, visited, minutes, origin_xy, cell=20.0, radius=120.0,
                       mask_nodes=None, bands=False, scale=1.0):
    """GeoJSON FeatureCollection, prvky od největšího času po nejmenší.

    Plocha `area_km2` je vždy kumulativní (vše do T minut) - u pásem je navíc `band_km2`.
    """
    levels = sorted(set(float(m) * 60 for m in minutes))
    gx, gy, grid, cell_used = time_raster(g, dist, visited, levels[-1], origin_xy, cell, radius, mask_nodes,
                                          scale=scale)
    polys = contour_polygons(gx, gy, grid, levels, cell_used, bands=bands)
    # plocha v plochojevném EPSG:3035 (Mercator by ji v ČR zvětšil ~2,4x)
    areas = np.array([shapely.transform(p, lambda c: np.column_stack(merc_to_metric(c[:, 0], c[:, 1]))).area / 1e6
                      if not p.is_empty else 0.0 for p in polys])
    cum = np.cumsum(areas) if bands else areas
    feats = []
    for i, (t, p) in enumerate(zip(levels, polys)):
        props = {"minutes": t / 60, "area_km2": round(float(cum[i]), 3)}
        if bands:
            props["from_minutes"] = levels[i - 1] / 60 if i else 0.0
            props["band_km2"] = round(float(areas[i]), 3)
        feats.append({"type": "Feature", "properties": props, "geometry": geom_to_wgs_geojson(p)})
    return {"type": "FeatureCollection", "features": feats[::-1],
            "meta": {"cell_m": round(cell_used / scale, 1), "grid": list(grid.shape),
                     "shape": "bands" if bands else "cumulative"}}
