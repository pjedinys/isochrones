"""CLI:  python -m izochrony {download,gtfs,build,export,serve} ...

  download          stáhne OSM extrakt ČR (Geofabrik) a GTFS PID
  gtfs              předzpracuje GTFS PID (po každém stažení nového feedu)
  build --region R  postaví grafy (cz = celá ČR, praha = malý region pro vývoj)
  export            vyrobí statickou stránku do site/ (dlaždice grafů, jízdní řády po dnech)
  serve             statický server nad site/ - totéž, co pak běží na GitHub Pages
"""
from __future__ import annotations

import argparse
import functools
import http.server
import os
import shutil
import sys
import urllib.request

from . import config as C


def _prefer_ipv4():
    """Stroje GitHub Actions nemají IPv6 - když server vrací i AAAA záznamy, zkusit IPv4 první."""
    import socket
    orig = socket.getaddrinfo

    def gai(host, *a, **kw):
        res = orig(host, *a, **kw)
        return sorted(res, key=lambda r: r[0] != socket.AF_INET)
    socket.getaddrinfo = gai


def _fetch(url: str, path, attempts: int = 4) -> None:
    """Stažení s opakováním (prodleva 10, 30, 60 s) a kontrolou délky - zapisuje přes .part."""
    import time
    tmp = path.with_suffix(path.suffix + ".part")
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "izochrony/0.1"})
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                expected = int(r.headers.get("Content-Length") or 0)
                shutil.copyfileobj(r, f, length=1 << 20)
            if expected and tmp.stat().st_size != expected:
                raise OSError(f"neúplné stažení {tmp.stat().st_size} z {expected} B")
            tmp.replace(path)
            return
        except OSError as e:   # URLError, HTTP chyby, sockety i neúplná data
            print(f"  pokus {i + 1}/{attempts} selhal: {e}", flush=True)
            if i < attempts - 1:
                time.sleep((10, 30, 60)[min(i, 2)])
    raise OSError(f"nepodařilo se stáhnout {url}")


def download(force: bool = False, what: str = "all"):
    C.RAW.mkdir(parents=True, exist_ok=True)
    _prefer_ipv4()
    files = [("gtfs", [C.PID_GTFS_URL], C.PID_GTFS_ZIP), ("gtfs", [C.IDSJMK_GTFS_URL], C.IDSJMK_GTFS_ZIP),
             ("osm", C.OSM_URLS, C.OSM_PBF)]
    for key, urls, path in files:
        if what not in ("all", key):
            continue
        if path.exists() and not force:
            print(f"{path.name}: už existuje (--force pro nové stažení)")
            continue
        for n, url in enumerate(urls):   # hlavní zdroj, pak zrcadla
            print(f"stahuji {url} ...", flush=True)
            try:
                _fetch(url, path)
                break
            except OSError as e:
                if n == len(urls) - 1:
                    raise
                print(f"  {e} - zkouším zrcadlo", flush=True)
        print(f"  -> {path} ({path.stat().st_size / 1e6:.0f} MB)")


def serve(port: int, root):
    class Handler(http.server.SimpleHTTPRequestHandler):
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                          ".js": "text/javascript", ".json": "application/json", ".gz": "application/gzip"}

        def end_headers(self):
            # vývoj: vždy čerstvá aplikace a engine - data se smí cachovat jako na Pages
            if not self.path.startswith("/data/"):
                self.send_header("Cache-Control", "no-cache")
            super().end_headers()

    handler = functools.partial(Handler, directory=str(root))
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), handler) as httpd:
        print(f"http://127.0.0.1:{port}  ({root})", flush=True)
        httpd.serve_forever()


def main(argv=None):
    # konzole Windows (cp1252) jinak spadne na české diakritice ve výpisech
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="izochrony", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("download")
    d.add_argument("--force", action="store_true")
    d.add_argument("--what", choices=["all", "gtfs", "osm"], default="all")
    sub.add_parser("gtfs")
    b = sub.add_parser("build")
    b.add_argument("--region", default=C.DEFAULT_REGION, choices=list(C.REGIONS))
    b.add_argument("--modes", nargs="*", choices=["walk", "bike", "car"])
    e = sub.add_parser("export")
    e.add_argument("--region", default=C.DEFAULT_REGION, choices=list(C.REGIONS))
    e.add_argument("--out", default=str(C.ROOT / "site"))
    e.add_argument("--app-only", action="store_true", help="jen zkopírovat aplikaci (web/) a engine (engine/*.js)")
    e.add_argument("--transit-only", action="store_true", help="jen jízdní řády (grafy beze změny)")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    s.add_argument("--root", default=str(C.ROOT / "site"))
    a = ap.parse_args(argv)

    if a.cmd == "download":
        download(a.force, a.what)
    elif a.cmd == "gtfs":
        import shutil as _sh

        from .gtfs import INTEGRATED_SYSTEMS, MERGED_FEED, cis_without, merge, prepare, without_rail
        prepare()
        merged = C.GTFS_DIR / MERGED_FEED
        if C.CISJR_GTFS_ZIP.exists():
            # regionální feedy bez vlaků - jejich linky se z CIS JŘ vynechají (bez duplicit)
            regional = {"pid": C.PID_GTFS_ZIP, "idsjmk": C.IDSJMK_GTFS_ZIP}
            parts, systems = [], []
            for name, zp in regional.items():
                if zp.exists():
                    prepare(zp, feed=f"{name}_bez_vlaku", route_filter=without_rail)
                    parts.append(f"{name}_bez_vlaku")
                    systems += [k for k, v in INTEGRATED_SYSTEMS.items() if v == name]
            prepare(C.CISJR_GTFS_ZIP, feed="cisjr", route_filter=cis_without(systems))
            try:
                merge(parts + ["cisjr"])
            except RuntimeError as e:   # např. příliš starý převod bez společných dní s PID
                print(f"VAROVÁNÍ: {e} - MHD jen PID", flush=True)
                if merged.exists():
                    _sh.rmtree(merged)
        elif merged.exists():
            _sh.rmtree(merged)   # bez celostátních dat jen PID (nenechat zastaralý sloučený feed)
        # pěší přestupy závisí na zastávkách feedu -> po novém feedu přepočítat
        for p in C.GRAPH_DIR.glob("*/transit_links.npz"):
            p.unlink()
    elif a.cmd == "build":
        from .osm_graph import build
        build(a.region, a.modes)
        link = C.GRAPH_DIR / a.region / "transit_links.npz"
        if link.exists():
            link.unlink()
    elif a.cmd == "export":
        from pathlib import Path

        from .export import export
        export(a.region, Path(a.out), app_only=a.app_only, transit_only=a.transit_only)
    elif a.cmd == "serve":
        serve(a.port, a.root)


if __name__ == "__main__":
    main()
