"""Výškopis ČÚZK (DMR 5G - digitální model reliéfu, terén bez budov a stromů).

Stahuje se z ImageServeru ČÚZK v blocích 20 x 20 km v rozlišení 10 m (S-JTSK, LERC
s tolerancí 5 cm, ~3,4 MB na blok) a ukládá se tak, jak přišel - dekóduje se až při
vzorkování. Bloky se stahují jen tam, kde leží uzly sítě (celá ČR ~ 230 bloků, ~0,8 GB).

    python -m izochrony.dem --region cz     # stáhne chybějící bloky pro pěší síť regionu
"""
from __future__ import annotations

import argparse
import time
import urllib.request
from functools import lru_cache

import numpy as np
from pyproj import Transformer

from . import config as C

URL = "https://ags.cuzk.gov.cz/arcgis2/rest/services/dmr5g/ImageServer/exportImage"
DEM_DIR = C.DATA / "dem" / "dmr5g_10m"
BLOCK = 20_000.0          # m (S-JTSK)
RES = 10.0                # m
NPX = int(BLOCK / RES)    # 2000 px
X0, Y0 = -910_000.0, -1_230_000.0   # počátek mřížky bloků (JZ roh, s rezervou kolem ČR)
NODATA = -9999.0

_to_sjtsk = Transformer.from_crs("EPSG:4326", "EPSG:5514", always_xy=True)
_merc_to_sjtsk = Transformer.from_crs("EPSG:3857", "EPSG:5514", always_xy=True)


def block_path(i: int, j: int):
    return DEM_DIR / f"b{i:03d}_{j:03d}.lerc"


def block_ij(x, y):
    return (np.floor((np.asarray(x) - X0) / BLOCK).astype(np.int64),
            np.floor((np.asarray(y) - Y0) / BLOCK).astype(np.int64))


def fetch_block(i: int, j: int, retries: int = 4) -> bool:
    """Stáhne blok, pokud chybí. Vrací True, když byl stažen teď."""
    path = block_path(i, j)
    if path.exists():
        return False
    x0, y0 = X0 + i * BLOCK, Y0 + j * BLOCK
    q = (f"?bbox={x0:.0f},{y0:.0f},{x0 + BLOCK:.0f},{y0 + BLOCK:.0f}&bboxSR=5514&imageSR=5514"
         f"&size={NPX},{NPX}&format=lerc&compressionTolerance=0.05&pixelType=F32"
         f"&interpolation=RSP_BilinearInterpolation&noData={NODATA:.0f}&f=image")
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(URL + q, headers={"User-Agent": "izochrony/0.1"})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
            # chyba = JSON - jinak LERC1 ("CntZImage", i malý blok bez dat za hranicí) nebo Lerc2
            if data[:1] == b"{" or not (data.startswith(b"Lerc2") or data.startswith(b"CntZImage")):
                raise RuntimeError(data[:200].decode("utf-8", "replace"))
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)
            return True
        except Exception as e:  # síť / server - zkusit znovu s prodlevou
            if attempt == retries - 1:
                raise RuntimeError(f"blok {i},{j}: {e}") from e
            time.sleep(5 * (attempt + 1))
    return False


@lru_cache(maxsize=16)
def _decode(i: int, j: int) -> np.ndarray | None:
    import lerc
    path = block_path(i, j)
    if not path.exists():
        return None
    # server vrací LERC1 ("CntZImage") - blok úplně mimo data (za hranicí) se nemusí dekódovat
    try:
        res = lerc.decode(path.read_bytes())
    except Exception:
        return None
    if res[0] != 0:
        return None
    a = np.asarray(res[1], np.float32)
    # pixely bez dat (mimo ČR) dekodér vrací jako 0 - rozhoduje maska platnosti
    if len(res) > 2 and res[2] is not None and getattr(res[2], "shape", None) == a.shape:
        a[~res[2]] = np.nan
    a[a <= NODATA + 1] = np.nan
    return a


def sample_sjtsk(x, y) -> np.ndarray:
    """Bilineární výška (m) v bodech S-JTSK - NaN mimo stažené bloky / bez dat."""
    x = np.asarray(x, np.float64)
    y = np.asarray(y, np.float64)
    out = np.full(len(x), np.nan, np.float32)
    bi, bj = block_ij(x, y)
    key = bi * 100_000 + bj
    order = np.argsort(key, kind="stable")
    ks = key[order]
    bounds = np.flatnonzero(np.r_[True, ks[1:] != ks[:-1], True])
    for a, b in zip(bounds[:-1], bounds[1:]):
        idx = order[a:b]
        i, j = int(bi[idx[0]]), int(bj[idx[0]])
        arr = _decode(i, j)
        if arr is None:
            continue
        x0, y1 = X0 + i * BLOCK, Y0 + (j + 1) * BLOCK
        fc = np.clip((x[idx] - x0) / RES - 0.5, 0, NPX - 1.001)   # středy pixelů
        fr = np.clip((y1 - y[idx]) / RES - 0.5, 0, NPX - 1.001)   # řádky shora (sever)
        c0 = fc.astype(np.int64)
        r0 = fr.astype(np.int64)
        dc, dr = (fc - c0).astype(np.float32), (fr - r0).astype(np.float32)
        out[idx] = ((arr[r0, c0] * (1 - dc) + arr[r0, c0 + 1] * dc) * (1 - dr)
                    + (arr[r0 + 1, c0] * (1 - dc) + arr[r0 + 1, c0 + 1] * dc) * dr)
    return out


def sample_wgs(lon, lat) -> np.ndarray:
    x, y = _to_sjtsk.transform(np.asarray(lon, np.float64), np.asarray(lat, np.float64))
    return sample_sjtsk(x, y)


def available() -> bool:
    return DEM_DIR.exists() and any(DEM_DIR.glob("*.lerc"))


BLOCK_LIST = C.ROOT / "izochrony" / "dem_blocks.json"   # bloky s uzly sítě ČR (v repozitáři)


def blocks_for_graph(region: str = C.DEFAULT_REGION, mode: str = "walk") -> list[tuple[int, int]]:
    from .graph import Graph
    g = Graph.load(region, mode)
    x, y = _merc_to_sjtsk.transform(g.x.astype(np.float64), g.y.astype(np.float64))
    bi, bj = block_ij(x, y)
    return sorted(set(zip(bi.tolist(), bj.tolist())))


def download(blocks=None, pause: float = 0.2):
    """Stáhne chybějící bloky - bez seznamu podle izochrony/dem_blocks.json (CI nemá graf
    dřív než výškopis - graf se staví až s ním)."""
    import json
    if blocks is None:
        blocks = [tuple(b) for b in json.loads(BLOCK_LIST.read_text())]
    missing = [b for b in blocks if not block_path(*b).exists()]
    print(f"DEM: {len(blocks)} bloků, chybí {len(missing)}", flush=True)
    t0 = time.time()
    for n, (i, j) in enumerate(missing, 1):
        fetch_block(i, j)
        if n % 10 == 0 or n == len(missing):
            mb = sum(p.stat().st_size for p in DEM_DIR.glob("*.lerc")) / 1e6
            print(f"  {n}/{len(missing)} bloků, {mb:.0f} MB, {time.time() - t0:.0f} s", flush=True)
        time.sleep(pause)


def main():
    import json
    ap = argparse.ArgumentParser(description="Stažení výškopisu ČÚZK DMR 5G (10 m) pro síť ČR.")
    ap.add_argument("--from-graph", metavar="REGION", choices=list(C.REGIONS),
                    help="seznam bloků z hotového pěšího grafu regionu a uložit ho do dem_blocks.json")
    a = ap.parse_args()
    if a.from_graph:
        blocks = blocks_for_graph(a.from_graph)
        BLOCK_LIST.write_text(json.dumps(blocks))
        print(f"{len(blocks)} bloků uloženo do {BLOCK_LIST}", flush=True)
        download(blocks)
    else:
        download()


if __name__ == "__main__":
    main()
