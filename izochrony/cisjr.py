"""Celostátní jízdní řády CIS JŘ (Ministerstvo dopravy) -> GTFS zip: autobusy, MHD a vlaky celé ČR.

    python -m izochrony.cisjr                          # stáhne/aktualizuje zdroje, zapíše data/raw/CISJR_GTFS.zip
    python -m izochrony.cisjr --start 2026-12-11 --days 21 --out data/raw/CISJR_GTFS.zip
    python -m izochrony.cisjr --offline                # bez sítě, jen ze stažených souborů

Zdroje (ftp://ftp.cisjr.cz, stahují se do data/raw/cisjr/, znovu jen při změně velikosti/času):
  netex/NeTEx_VerejnaLinkovaDoprava.zip    autobusy, JDF -> NeTEx - jeden XML = jedna verze linky
  netex/NeTEx_DrahyMestske.zip             tramvaje, trolejbusy, metro, lanovky (JDF -> NeTEx)
  netex/NeTEx_GVD<r>.zip + _updates_*.zip  vlaky: kmenový JŘ a měsíční změny (CZPTT -> NeTEx)
  draha/celostatni/szdc/<r>/JR<r>.zip      kmenový JŘ vlaků v CZPTT (dokud NeTEx kmen neexistuje)
  draha/celostatni/szdc/<r>/<YYYY-MM>/     jednotlivé zprávy CZPTT (gzip): nové trasy PA_* (bere se
                                           jen měsíc, který ještě nepokrývá NeTEx update) a odřeknutí
                                           cancel_PA_* (jen v NeTEx chybí - bere se začátek v okně)

Souřadnice: oficiální data žádné nemají (JDF je nemá, NeTEx má prázdné <Location/>). Proto
(zdroj je u každé zastávky ve sloupci stops.txt cis_coord_source):
  vlaky    OSM uzly railway=station/halt podle kódu SR70 (railway:ref, uic_ref), pak přesný název
           (i nástupiště a zastavovací místa train=yes), pak stejný název do 15 km od sousedních
           stanic vlaku (*_okoli)
  bus/MHD  1) stops.txt komunitního převodu JrUtil (data.jr.ggu.cz - přes HTTP Range se stáhne jen
           tento soubor ze zipu), pak název v OSM a GTFS PID (lokální soubory v data/raw), vše
           přesně i s rozepsanými zkratkami (nám., hl.nádr., žel.st. ...);
           2) názvy bez obce (MHD menších měst: 'Divadlo') dostanou obec odvozenou z linky;
           3) 'obec,místo' bez shody: místo do 10 km od středu obce (*_obec);
           4) místo do 5 km od sousedních zastávek spoje (*_okoli);
           holý název bez obce se v OSM/PID přímo nehledá (bývá to zastávka MHD jiného města).
  kontrola po spojích: spoj, který by na úseku "letěl" (> 150 km/h na > 3 km), má zastávku
           s polohou stejnojmenné obce jinde - zůstane nejdelší věrohodná posloupnost jeho zastávek,
           ostatní se hledají stejným názvem do 5 km od sousedů v ní (zvláštní zastávka jen pro tyto
           spoje, *_spoj), jinak je spoj vynechá. Zastávka, do/z které by spoje většinou jely
           > 150 km/h, souřadnice ztratí.
Zastávky bez souřadnic se z jízdních řádů vynechají (spoj jede dál, jen tam nelze nastoupit),
s --keep-unlocated zůstanou s prázdnými souřadnicemi.

Pravidla převodu:
  * verze linek JDF (stejná licence = PublicCode): v daný den platí verze s nejpozdějším
    "platnost od" (FromDate <= den <= ToDate) - při shodě má přednost výlukový JŘ, pak delší
    platnost a vyšší číslo souboru. Starší verze v CIS zůstávají s plnou platností, proto to nutné.
  * časy JDF nemají posun dne: pokles času o víc než 12 h = přechod přes půlnoc (+24 h).
  * vlaky: trasa (PA) s novější zprávou nahrazuje starší - odklonová trasa (CZReroute) odečte dny
    CZOriginalCalendar od původní PA - odřeknutí (CZCanceledPTTMessage) odečte své dny, pokud je
    novější než zpráva trasy. Zastávka = místo s úkonem 0001/0028/0029/0030, mimo úsek Sv (C4)
    a služební jízdu - 0028 jen nástup, 0029 jen výstup, 0030 na znamení (pickup/drop_off 3).
  * kalendář: jen calendar_dates.txt (calendar.txt má jen hlavičku) - okno začíná den před --start,
    aby byly noční spoje přes půlnoc (v ten den jen spoje končící po půlnoci).
  * routes.txt má navíc cis_source (bus/mhd/rail), cis_licence a cis_ids (kód IDS z JdfLinExt,
    30001 = PID) - podle nich lze při slučování s GTFS PID vyřadit duplicitní linky.

Stažené soubory jsou nedůvěryhodná data: XML čte expat (bez externích entit), nic se nerozbaluje
na disk, názvy souborů ze serveru se jen očistí a použijí jako jméno v data/raw/cisjr/.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import ftplib
import gzip
import hashlib
import io
import json
import math
import re
import sys
import threading
import time
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "raw"
CIS_DIR = RAW / "cisjr"
DEFAULT_OUT = RAW / "CISJR_GTFS.zip"
OSM_PBF = RAW / "czech-republic-latest.osm.pbf"
PID_GTFS = RAW / "PID_GTFS.zip"

FTP_HOST = "ftp.cisjr.cz"
JRUTIL_URL = "https://data.jr.ggu.cz/results/latest/JDF_merged_GTFS.zip"
USER_AGENT = "izochrony/0.1"

DAY = 86400
MARGIN = 2               # dny navíc na okrajích masek (posun dne u vlaků se zápornými časy)
CANCEL_LOOKBACK = 7      # odřeknutí začínající nejvýš tolik dní před oknem
PEEK_MARGIN = 7          # zprávy vlaků s obdobím dál od okna se nečtou
FTP_WORKERS = 4
NS = "{http://www.netex.org.uk/netex}"

ROUTE_TYPE = {"bus": 3, "coach": 3, "trolleyBus": 11, "tram": 0, "metro": 1, "rail": 2,
              "funicular": 7, "cableway": 6, "telecabin": 6, "water": 4, "ferry": 4}
# druh vlaku (TrafficType) a komerční druh (CommercialTrafficType) podle číselníku KADR
TRAFFIC = {"11": "Os", "C1": "Ex", "C2": "R", "C3": "Sp", "C4": "Sv"}
COMMERCIAL = {"50": "EC", "63": "IC", "69": "Ex", "70": "EN", "84": "Os", "94": "SC", "122": "Sp",
              "157": "R", "209": "rj", "9000": "Rx", "9001": "TLX", "9002": "TL", "9003": "LE",
              "9004": "RJ", "9005": "AEx", "9006": "NJ", "9007": "LET", "9010": "ES"}
STOP_ACTS = {"0001", "0028", "0029", "0030"}   # úkony zastavení pro cestující
SPEED_KMH = 150.0        # bus/MHD: zastávka, do/z které spoje většinou "jedou" rychleji, nemá věrohodnou polohu


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ okno a pomocné funkce
@dataclass(frozen=True)
class Window:
    """Dny v GTFS: start .. start+n-1. Masky dnů jsou int, bit i = den e0 + i (e0 = start - MARGIN)."""
    start: dt.date
    n: int

    @property
    def e0(self) -> dt.date:
        return self.start - dt.timedelta(days=MARGIN)

    @property
    def ne(self) -> int:
        return self.n + 2 * MARGIN

    @property
    def end(self) -> dt.date:
        return self.start + dt.timedelta(days=self.n - 1)

    def day(self, i: int) -> dt.date:
        return self.start + dt.timedelta(days=i)

    def ext_day(self, j: int) -> dt.date:
        return self.e0 + dt.timedelta(days=j)

    def mask(self, from_date: dt.date, bits: str) -> int:
        """Bitmapa dnů ('0'/'1' od from_date) -> maska nad rozšířeným oknem."""
        bits = bits.strip()
        off = (self.e0 - from_date).days
        if off >= 0:
            seg, shift = bits[off:off + self.ne], 0
        else:
            seg, shift = bits[:max(0, self.ne + off)], -off
        if "1" not in seg:
            return 0
        return int(seg[::-1], 2) << shift

    def range_mask(self, d0: dt.date, d1: dt.date) -> int:
        m = 0
        for j in range(self.ne):
            if d0 <= self.ext_day(j) <= d1:
                m |= 1 << j
        return m

    def overlaps(self, d0: dt.date, d1: dt.date, margin: int = 0) -> bool:
        return d0 <= self.end + dt.timedelta(days=margin) and d1 >= self.start - dt.timedelta(days=margin)


def _date(s: str | None) -> dt.date | None:
    return dt.date.fromisoformat(s.strip()[:10]) if s else None


def _hms(s: str | None) -> int | None:
    """'HH:MM:SS' (i s desetinami a zónou: '10:17:00.0000000+01:00') -> sekundy."""
    if not s:
        return None
    s = s.strip()
    return int(s[0:2]) * 3600 + int(s[3:5]) * 60 + int(s[6:8])


def fmt_time(t: int) -> str:
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}"


def gvd_period(year: int) -> tuple[dt.date, dt.date]:
    """Období GVD <year>: od neděle po 2. sobotě prosince předchozího roku do 2. soboty prosince."""
    def second_saturday(y):
        d = dt.date(y, 12, 1)
        d += dt.timedelta(days=(5 - d.weekday()) % 7)
        return d + dt.timedelta(days=7)
    return second_saturday(year - 1) + dt.timedelta(days=1), second_saturday(year)


def gvd_years(win: Window) -> list[int]:
    return [y for y in range(win.e0.year, win.end.year + 2) if win.overlaps(*gvd_period(y), margin=1)]


def name_key(name: str) -> str:
    """Klíč názvu zastávky: casefold, bez prázdných částí 'Obec,Část,Místo' a nadbytečných mezer."""
    s = unicodedata.normalize("NFC", name).casefold()
    return ",".join(p for p in (" ".join(x.split()) for x in s.split(",")) if p)


_ABBR = [(r"\bhl\.\s*n(?:ádr)?\.", "hlavní nádraží"), (r"\baut\.\s*nádr\.", "autobusové nádraží"),
         (r"\baut\.\s*st\.", "autobusové stanoviště"), (r"\bžel\.\s*st\.", "železniční stanice"),
         (r"\bnádr\.", "nádraží"), (r"\bnám\.", "náměstí"), (r"\bsídl\.", "sídliště"), (r"\bzast\.", "zastávka"),
         (r"\brozc\.", "rozcestí"), (r"\bkřiž\.", "křižovatka"), (r"\bnem\.", "nemocnice"), (r"\bul\.", "ulice"),
         (r"\bpoliklin\.", "poliklinika"), (r"\bkost\.", "kostel"), (r"\bžel\.\s*zast\.", "železniční zastávka"),
         (r"\s+ld$", "")]   # 'Újezd LD' (lanová dráha) = 'Újezd' 
_ABBR = [(re.compile(a), b) for a, b in _ABBR]


def loose_key(name: str) -> str:
    """Volný klíč: rozepsané běžné zkratky JDF, bez mezer, teček a pomlček."""
    s = name_key(name)
    for rx, rep in _ABBR:
        s = rx.sub(rep, s)
    return re.sub(r"[\s.\-]", "", s)


def place_key(name: str) -> str:
    return loose_key(name)


def display_name(name: str) -> str:
    return ",".join(p for p in (" ".join(x.split()) for x in name.split(",")) if p)


def pa_id(obj: str, company: str, core: str, variant: str, year: str, start: str = "") -> str:
    """Stejný tvar jako NeTEx keyList: 'PA/0054/KT----62163A/00/2027/'."""
    return f"{obj}/{company}/{core}/{variant}/{year}/{start or ''}"


_PA_NETEX_NAME = re.compile(r"PA-(\w{4})-(.{12})-(\w{2})-(\d{4})_")
_PA_CZPTT_NAME = re.compile(r"PA_(\w{4})_(.{12})_(\w{2})_(\d{4})")


def pa_from_name(name: str) -> str | None:
    m = _PA_NETEX_NAME.search(name) or _PA_CZPTT_NAME.search(name)
    return pa_id("PA", *m.groups()) if m else None


# ------------------------------------------------------------------ data spojů
@dataclass
class Journey:
    """Spoj ze zdroje. stops: [(druh 'J'/'R', klíč, název, příjezd, odjezd, pickup, drop_off)],
    časy v s od půlnoci dne jízdy (u JDF bez posunu dne, unroll=True)."""
    mask: int
    stops: list | None
    route: tuple           # (route_key, short, long, mode, agency_key, cis_source, licence, ids, line_type)
    short_name: str
    cis_id: str
    unroll: bool = False


@dataclass
class RailMsg:
    pa: str
    created: str
    journey: Journey
    related: str | None = None
    orig_mask: int = 0


# ------------------------------------------------------------------ souřadnice
def _spread_m(pts) -> float:
    lat0 = sum(p[0] for p in pts) / len(pts)
    k = math.cos(math.radians(lat0))
    xs = [p[1] * k for p in pts]
    ys = [p[0] for p in pts]
    return math.hypot(max(xs) - min(xs), max(ys) - min(ys)) * 111_320


class CoordIndex:
    """Souřadnice zastávek. Bus/MHD podle názvu: přesná shoda ve vrstvách (v pořadí priority), pak
    volná shoda (rozepsané zkratky, bez mezer a teček), nakonec místo v okolí obce: název za čárkou
    se hledá mezi body všech vrstev do RADIUS_M od středu obce (medián známých zastávek té obce).
    Vlaky podle kódu SR70, pak podle názvu."""
    RADIUS_M = 10_000.0

    def __init__(self):
        self.layers: list[tuple[str, dict, dict]] = []
        self.rail_code: dict[str, tuple] = {}
        self.rail_name: tuple[dict, dict] = ({}, {})
        self.ambiguous = defaultdict(int)
        self._raw: list[tuple[str, str, float, float, str]] = []     # (obec, místo, lat, lon, zdroj)
        self._ready = False

    def _group(self, src, items, max_spread, raw=False):
        g = defaultdict(list)
        for name, lat, lon in items:
            if name and lat and lon and -90 < lat < 90 and lat != 0:
                k = name_key(name)
                g[k].append((lat, lon))
                if raw:
                    parts = [p.strip() for p in name.split(",") if p.strip()]
                    town = parts[0] if len(parts) > 1 else ""
                    self._raw.append((town, place_key(parts[-1] if parts else k), lat, lon, src))
        exact, loose = {}, {}
        for k, pts in g.items():
            if len(pts) > 1 and _spread_m(pts) > max_spread:
                self.ambiguous[src] += 1
                continue
            v = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts), src)
            exact[k] = v
            loose.setdefault(loose_key(k), v)
        return exact, loose

    def add_layer(self, src: str, items, max_spread: float = 1000.0, bare_ok: bool = False):
        """bare_ok: vrstva smí odpovídat i na holý název bez obce ('Senorady') - jen názvy JDF
        (JrUtil) - v OSM/PID je holý název typicky zastávka MHD jednoho z mnoha měst."""
        exact, loose = self._group(src, list(items), max_spread, raw=True)
        self.layers.append((src, exact, loose, bare_ok))
        self._ready = False
        return len(exact)

    def add_rail(self, src: str, code_items, name_items):
        name_items = list(name_items)
        for code, lat, lon in code_items:
            self.rail_code.setdefault(code, (lat, lon, src))
        self.rail_name = self._group(src + "_name", name_items, 1500.0)
        self._rail_raw = [(place_key(n), lat, lon) for n, lat, lon in name_items if n]

    def rail_near(self, name: str, lat: float, lon: float, radius: float = 15000.0):
        """Stanice podle názvu nejblíž sousedním stanicím vlaku (stejnojmenné stanice jinde v ČR)."""
        k, kc = place_key(name), math.cos(math.radians(lat))
        dist = lambda p: math.hypot((p[1] - lat) * 111_320, (p[2] - lon) * 111_320 * kc)
        cands = [p for p in getattr(self, "_rail_raw", ()) if p[0] == k and dist(p) < radius]
        if not cands:
            return None
        n0 = min(cands, key=dist)
        cl = [p for p in cands if math.hypot((p[1] - n0[1]) * 111_320, (p[2] - n0[2]) * 111_320 * kc) < 1000]
        return (sum(p[1] for p in cl) / len(cl), sum(p[2] for p in cl) / len(cl), "osm_stanice_okoli")

    def _prepare(self):
        towns = defaultdict(list)
        self._places = defaultdict(list)
        self._place_towns = defaultdict(set)
        disp = defaultdict(lambda: defaultdict(int))
        for town_name, place, lat, lon, src in self._raw:
            self._places[place].append((lat, lon, src))
            if town_name:
                town = loose_key(town_name)
                disp[town][town_name] += 1
                towns[town].append((lat, lon))
                self._place_towns[place].add(town)
        self._tp = defaultdict(list)    # (obec, místo) -> body - obec "" = holý název
        for town_name, place, lat, lon, src in self._raw:
            self._tp[(loose_key(town_name) if town_name else "", place)].append((lat, lon, src))
        self._town_disp = {t: max(d, key=d.get) for t, d in disp.items()}
        self._town_c = {}
        for t, pts in towns.items():
            la, lo = sorted(p[0] for p in pts), sorted(p[1] for p in pts)
            c = (la[len(la) // 2], lo[len(lo) // 2])
            kc = math.cos(math.radians(c[0]))
            near = sum(math.hypot((p[0] - c[0]) * 111_320, (p[1] - c[1]) * 111_320 * kc) < self.RADIUS_M for p in pts)
            if near >= 0.8 * len(pts):      # stejnojmenné obce (dvoje Rosice) střed nemají
                self._town_c[t] = c
        self._ready = True

    def town_hint(self, bare: list[str], comma_towns: list[str]) -> str | None:
        """Obec pro názvy bez obce (MHD: 'Divadlo') hlasováním: v kterých obcích existuje zastávka
        'obec,název' - obce z ostatních zastávek téže linky mají malou váhu navíc."""
        if not self._ready:
            self._prepare()
        votes = defaultdict(float)
        for n in set(bare):
            for t in self._place_towns.get(place_key(n), ()):
                votes[t] += 1
        disp = {}
        for t in comma_towns:
            k = loose_key(t)
            disp.setdefault(k, t)
            if k in votes:
                votes[k] += 0.3
        if votes:
            ranked = sorted(votes.values(), reverse=True)
            best = max(votes, key=votes.get)
            unique = len(ranked) == 1 or ranked[0] > ranked[1]
            if unique and (votes[best] >= 2 or best in disp):
                return disp.get(best) or self._town_disp.get(best)
        return None

    def bus(self, name: str):
        k = name_key(name)
        bare = "," not in k
        for _, exact, loose, bare_ok in self.layers:
            if k in exact and (bare_ok or not bare):
                return exact[k]
        lk = loose_key(k)
        for _, exact, loose, bare_ok in self.layers:
            if lk in loose and (bare_ok or not bare):
                return loose[lk]
        if bare:
            return None
        if not self._ready:
            self._prepare()
        town, place = loose_key(k.split(",")[0]), place_key(k.split(",", 1)[1].rsplit(",", 1)[-1])
        c = self._town_c.get(town)
        if c is None:
            return None
        kc = math.cos(math.radians(c[0]))
        dist = lambda p, q: math.hypot((p[0] - q[0]) * 111_320, (p[1] - q[1]) * 111_320 * kc)
        cands = [p for p in self._places.get(place, ()) if dist(p, c) < self.RADIUS_M]
        if not cands:
            return None
        near = min(cands, key=lambda p: dist(p, c))
        cl = [p for p in cands if dist(p, near) < 800]
        return (sum(p[0] for p in cl) / len(cl), sum(p[1] for p in cl) / len(cl), near[2] + "_obec")

    def near(self, name: str, lat: float, lon: float, radius: float = 5000.0):
        """Místo (poslední část názvu) nejblíž bodu (lat, lon) do radius - pro zastávky, jejichž
        obec v JDF je jen část města ('Fryštát,aut.nádr.') - bod = sousední zastávky spoje."""
        if not self._ready:
            self._prepare()
        k = name_key(name)
        place = place_key(k.rsplit(",", 1)[-1])
        kc = math.cos(math.radians(lat))
        dist = lambda p: math.hypot((p[0] - lat) * 111_320, (p[1] - lon) * 111_320 * kc)
        cands = [p for p in self._places.get(place, ()) if dist(p) < radius]
        if not cands:
            return None
        n0 = min(cands, key=dist)
        cl = [p for p in cands if math.hypot((p[0] - n0[0]) * 111_320, (p[1] - n0[1]) * 111_320 * kc) < 800]
        return (sum(p[0] for p in cl) / len(cl), sum(p[1] for p in cl) / len(cl), n0[2] + "_okoli")

    def near_name(self, name: str, lat: float, lon: float, radius: float = 5000.0):
        """Stejný název (obec i místo) nejblíž bodu do radius - pak zastávka pojmenovaná jen obcí
        ('Chlumčany' pro 'Chlumčany,obec'), u holého názvu místo v libovolné obci. Pro zastávky,
        jejichž poloha podle názvu patří stejnojmenné obci jinde (bod = sousedé ve spoji)."""
        if not self._ready:
            self._prepare()
        parts = name_key(name).split(",")
        town, place = (loose_key(parts[0]) if len(parts) > 1 else ""), place_key(parts[-1])
        tiers = [self._tp.get((town, place), [])]
        tiers.append(self._tp.get(("", town), []) if town else self._places.get(place, []))
        kc = math.cos(math.radians(lat))
        dist = lambda p: math.hypot((p[0] - lat) * 111_320, (p[1] - lon) * 111_320 * kc)
        for pts in tiers:
            cands = [p for p in pts if dist(p) < radius]
            if cands:
                n0 = min(cands, key=dist)
                cl = [p for p in cands if math.hypot((p[0] - n0[0]) * 111_320, (p[1] - n0[1]) * 111_320 * kc) < 800]
                return (sum(p[0] for p in cl) / len(cl), sum(p[1] for p in cl) / len(cl), n0[2] + "_spoj")
        return None

    def rail(self, code: str, name: str):
        if code in self.rail_code:
            return self.rail_code[code]
        k = name_key(name)
        return self.rail_name[0].get(k) or self.rail_name[1].get(loose_key(k))


def osm_stop_nodes(pbf: Path, cache: Path) -> list[dict]:
    """Uzly zastávek a stanic z OSM (pyosmium, ~10 s) - cache podle velikosti a času .pbf."""
    sig = f"{pbf.stat().st_size}:{int(pbf.stat().st_mtime)}"
    meta = cache.with_name(cache.name + ".meta")
    if cache.exists() and meta.exists() and meta.read_text() == sig:
        with open(cache, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))
    import osmium  # závislost projektu (osm_graph.py)
    log(f"OSM: čtu zastávky z {pbf.name} ...")
    cols = ["lat", "lon", "railway", "public_transport", "highway", "amenity", "train", "name",
            "railway:ref", "uic_ref"]
    rows = []
    fp = osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        osmium.filter.KeyFilter("railway", "public_transport", "highway", "amenity"))
    for o in fp:
        tg = o.tags
        rw, pt, hw, am = tg.get("railway", ""), tg.get("public_transport", ""), tg.get("highway", ""), tg.get("amenity", "")
        if not (rw in ("station", "halt", "stop", "tram_stop") or pt in ("station", "stop_position", "platform")
                or hw == "bus_stop" or am == "bus_station") or not o.location.valid():
            continue
        rows.append({"lat": f"{o.location.lat:.7f}", "lon": f"{o.location.lon:.7f}", "railway": rw,
                     "public_transport": pt, "highway": hw, "amenity": am, "train": tg.get("train", ""),
                     "name": tg.get("name", ""), "railway:ref": tg.get("railway:ref", ""),
                     "uic_ref": tg.get("uic_ref", "")})
    with open(cache, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, cols)
        w.writeheader()
        w.writerows(rows)
    meta.write_text(sig)
    return rows


def sr70_code(row: dict) -> str | None:
    """Kód místa CZPTT 'CZ12345' z OSM railway:ref (SR70 s kontrolní číslicí) nebo uic_ref (54xxxxx)."""
    r = re.sub(r"\D", "", row.get("railway:ref", ""))
    if len(r) in (5, 6):
        return "CZ" + r[:5]
    u = re.sub(r"\D", "", row.get("uic_ref", ""))
    if len(u) == 7 and u.startswith("54"):
        return "CZ" + u[2:]
    return None


def build_coord_index(jrutil_stops: Path | None, osm_pbf: Path | None, pid_zip: Path | None) -> CoordIndex:
    ci = CoordIndex()
    if jrutil_stops and jrutil_stops.exists():
        with open(jrutil_stops, encoding="utf-8-sig", newline="") as f:
            items = [(r["stop_name"], float(r["stop_lat"] or 0), float(r["stop_lon"] or 0)) for r in csv.DictReader(f)]
        log(f"souřadnice JrUtil: {ci.add_layer('jrutil', items, 2000.0, bare_ok=True):,} názvů")
    rows = None
    osm_cache = CIS_DIR / "osm_stops.csv"
    if osm_pbf and osm_pbf.exists():
        rows = osm_stop_nodes(osm_pbf, osm_cache)
    elif osm_cache.exists():   # bez .pbf (CI mezi týdenními buildy grafů): poslední výtah
        with open(osm_cache, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        log(f"OSM: .pbf chybí, používám uložený výtah {osm_cache.name}")
    if rows:
        rail = [r for r in rows if r["railway"] in ("station", "halt")
                or (r["public_transport"] == "station" and r["train"] == "yes")]
        # názvy i z nástupišť a zastavovacích míst vlaků (stanice zakreslené plochou nemají uzel)
        rail_names = rail + [r for r in rows if r["train"] == "yes" and r["railway"] not in ("station", "halt")
                             and (r["railway"] == "stop" or r["public_transport"] in ("stop_position", "platform"))]
        codes = [(c, float(r["lat"]), float(r["lon"])) for r in rail if (c := sr70_code(r))]
        ci.add_rail("osm_sr70", codes, [(r["name"], float(r["lat"]), float(r["lon"])) for r in rail_names])
        bus = [(r["name"], float(r["lat"]), float(r["lon"])) for r in rows
               if r["highway"] == "bus_stop" or r["amenity"] == "bus_station" or r["railway"] == "tram_stop"
               or r["public_transport"] in ("platform", "stop_position")]
        log(f"souřadnice OSM: {len(ci.rail_code):,} stanic s kódem SR70, {ci.add_layer('osm', bus):,} názvů zastávek")
    if pid_zip and pid_zip.exists():
        with zipfile.ZipFile(pid_zip) as z, z.open("stops.txt") as fh:
            items = []
            for r in csv.DictReader(io.TextIOWrapper(fh, "utf-8-sig")):
                if r.get("location_type", "0") not in ("", "0") or not r.get("stop_lat"):
                    continue
                lat, lon = float(r["stop_lat"]), float(r["stop_lon"])
                items.append((r["stop_name"], lat, lon))
                if r.get("zone_id", "") in ("P", "0", "B", "P,0", "0,B") and "," not in r["stop_name"]:
                    items.append(("Praha," + r["stop_name"], lat, lon))
        log(f"souřadnice GTFS PID: {ci.add_layer('pid', items):,} názvů")
    return ci


# ------------------------------------------------------------------ NeTEx
def _t(name):
    return NS + name


T_LINE, T_OPER, T_UOP, T_DTA, T_SSP = _t("Line"), _t("Operator"), _t("UicOperatingPeriod"), _t("DayTypeAssignment"), _t("ScheduledStopPoint")
T_SPIJP, T_SJ, T_KV, T_KEY, T_VAL = _t("StopPointInJourneyPattern"), _t("ServiceJourney"), _t("KeyValue"), _t("Key"), _t("Value")
T_PUBTS = _t("PublicationTimestamp")
_CLEAR = {_t(x) for x in ("StopPlace", "ServiceLink", "PassengerStopAssignment", "ServiceJourneyPattern",
                          "TariffZone", "Notice", "Direction")}


def _kv(el) -> dict[str, list[str]]:
    d = defaultdict(list)
    for kv in el.iter(T_KV):
        d[kv.findtext(T_KEY)].append(kv.findtext(T_VAL) or "")
    return d


def _ref(el, tag):
    e = el.find(_t(tag))
    return None if e is None else e.get("ref")


def read_netex_line(fh) -> dict | None:
    """Jen hlavička linky (Line je blízko začátku souboru) - pro výběr verzí."""
    for _, el in ET.iterparse(fh):
        if el.tag == T_LINE:
            return _line(el)
    return None


def _line(el) -> dict:
    kv = _kv(el)
    vb = el.find(_t("ValidBetween"))
    return {
        "id": el.get("id"), "public": (el.findtext(_t("PublicCode")) or "").strip(),
        "short": (el.findtext(_t("ShortName")) or "").strip(), "name": (el.findtext(_t("Name")) or "").strip(),
        "mode": el.findtext(_t("TransportMode")) or "", "operator": _ref(el, "OperatorRef"),
        "vfrom": _date(vb.findtext(_t("FromDate"))) if vb is not None else None,
        "vto": _date(vb.findtext(_t("ToDate"))) if vb is not None else None,
        "detour": kv.get("JdfDetourTimetable", ["0"])[0] == "1",
        "ids": sorted({v.split(";")[0] for v in kv.get("JdfLinExt", []) if v}),
        "line_type": kv.get("JdfLineType", [""])[0],
    }


def parse_netex(fh, win: Window, source: str, operators: dict) -> tuple[dict | None, list, str]:
    """Jeden soubor NeTEx (JDF i CZPTT) -> (linka, [(Journey, keyList spoje)], PublicationTimestamp).
    operators: sdílený slovník kód dopravce -> (název, url), doplňuje se."""
    periods, dt_periods, ssp, pts, op_codes = {}, defaultdict(list), {}, {}, {}
    line, out, pubts = None, [], ""
    rail = source == "rail"
    for _, el in ET.iterparse(fh):
        tag = el.tag
        if tag == T_SPIJP:
            kv = _kv(el) if rail else {}
            pts[el.get("id")] = (
                int(el.get("order") or 0), _ref(el, "ScheduledStopPointRef"),
                el.findtext(_t("ForBoarding")), el.findtext(_t("ForAlighting")), el.findtext(_t("RequestStop")),
                el.findtext(_t("StopUse")), kv.get("TrainType", [None])[0], kv.get("TrafficType", [None])[0],
                kv.get("CommercialTrafficType", [None])[0], kv.get("OperationalTrainNumber", [None])[0])
            el.clear()
        elif tag == T_SJ:
            m = 0
            for r in el.iterfind(f"{NS}dayTypes/{NS}DayTypeRef"):
                for p in dt_periods.get(r.get("ref"), ()):
                    m |= periods.get(p, 0)
            kv = _kv(el.find(_t("keyList"))) if el.find(_t("keyList")) is not None else {}
            times, offs = [], False
            for tp in el.iterfind(f"{NS}passingTimes/{NS}TimetabledPassingTime"):
                a, d = _hms(tp.findtext(_t("ArrivalTime"))), _hms(tp.findtext(_t("DepartureTime")))
                ao, do = tp.findtext(_t("ArrivalDayOffset")), tp.findtext(_t("DepartureDayOffset"))
                if ao or do:
                    offs = True
                if a is not None and ao:
                    a += int(ao) * DAY
                if d is not None and do:
                    d += int(do) * DAY
                times.append((pts.get(_ref(tp, "StopPointInJourneyPatternRef")), a, d))
            times = [x for x in times if x[0] is not None]
            times.sort(key=lambda x: x[0][0])
            stops = []
            first = None
            for p, a, d in times:
                _, sspref, fb, fa, rq, use, ttype, traffic, comm, otn = p
                if rail and (use == "noBoardingOrAlighting" or traffic == "C4" or (ttype and ttype != "1")):
                    continue
                if first is None:
                    first = p
                name = ssp.get(sspref, "")
                key = sspref.rsplit(":", 1)[-1] if rail else name_key(name)
                pick = 1 if fb == "false" else (3 if rq == "true" else 0)
                drop = 1 if fa == "false" else (3 if rq == "true" else 0)
                stops.append(("R" if rail else "J", key, name, a, d, pick, drop))
            if line is None:
                el.clear()
                continue
            agency = op_codes.get(_ref(el, "OperatorRef") or line["operator"], "")
            if rail:
                otn = (first[9] if first else None) or line["public"] or line["short"]
                label = COMMERCIAL.get(first[8] or "", TRAFFIC.get(first[7] or "", "")) if first else ""
                tname = line["name"] if line["name"] and line["name"] != otn else ""
                route = (f"V{otn}", f"{label} {otn}".strip(), tname, "rail", agency, "rail", "", "", "")
                short = otn
            else:
                rshort = line["short"] or line["public"]
                if source == "mhd" and rshort == line["public"] and re.fullmatch(r"\d{6}", rshort):
                    rshort = str(int(rshort[3:]))    # MHD bez označení z LinExt: licence 915001 -> linka 1
                route = (f"L{line['public'] or line['id']}", rshort, line["name"],
                         el.findtext(_t("TransportMode")) or line["mode"], agency, source, line["public"],
                         ";".join(line["ids"]), line["line_type"])
                short = el.findtext(_t("Name")) or ""
            out.append((Journey(m, stops, route, short, el.get("id", "").rsplit(":", 1)[-1], unroll=not offs), kv))
            el.clear()
        elif tag == T_UOP:
            fd = _date(el.findtext(_t("FromDate")))
            bits = el.findtext(_t("ValidDayBits")) or ""
            periods[el.get("id")] = win.mask(fd, bits) if fd else 0
            el.clear()
        elif tag == T_DTA:
            if (el.findtext(_t("isAvailable")) or "true") != "false":
                dt_periods[_ref(el, "DayTypeRef")].append(_ref(el, "OperatingPeriodRef"))
            el.clear()
        elif tag == T_SSP:
            ssp[el.get("id")] = (el.findtext(_t("Name")) or "").strip()
            el.clear()
        elif tag == T_LINE:
            line = _line(el)
            el.clear()
        elif tag == T_OPER:
            code = (el.findtext(_t("PublicCode")) or "").strip()
            op_codes[el.get("id")] = code
            if code:
                operators.setdefault(code, ((el.findtext(_t("LegalName")) or "").strip(),
                                            (el.findtext(f"{NS}ContactDetails/{NS}Url") or "").strip()))
            el.clear()
        elif tag == T_PUBTS:
            pubts = (el.text or "").strip()
        elif tag in _CLEAR:
            el.clear()
    return line, out, pubts


def netex_rail_msgs(fh, win: Window, operators: dict) -> list[RailMsg]:
    _, out, pubts = parse_netex(fh, win, "rail", operators)
    msgs = []
    for j, kv in out:
        ids = kv.get("PlannedTransportIdentifiers", [])
        pa = next((v for v in ids if v.startswith("PA/")), None) or j.cis_id
        rel = next((v for v in kv.get("RelatedPlannedTransportIdentifiers", []) if v.startswith("PA/") and v != pa), None)
        om = 0
        if kv.get("CZReroute", ["0"])[0] in ("1", "2") and rel and kv.get("CZOriginalCalendarBitmap"):
            od = _date(kv.get("CZOriginalCalendarStartDate", [None])[0])
            om = win.mask(od, kv["CZOriginalCalendarBitmap"][0]) if od else 0
        j.cis_id = pa
        msgs.append(RailMsg(pa, pubts, j, rel if om else None, om))
    return msgs


# ------------------------------------------------------------------ CZPTT (DJŘ_CIS)
def parse_czptt(data: bytes, win: Window) -> RailMsg | tuple | None:
    """Zpráva CZPTTCISMessage -> RailMsg - CZCanceledPTTMessage -> ('cancel', pa, čas, maska)."""
    root = ET.fromstring(data)

    def ident(e):
        return pa_id(*(e.findtext(x) or "" for x in ("ObjectType", "Company", "Core", "Variant", "TimetableYear", "StartDate")))

    def calendar(c):
        if c is None:
            return 0
        sd = _date(c.findtext("ValidityPeriod/StartDateTime"))
        return win.mask(sd, (c.findtext("BitmapDays") or "").strip()) if sd else 0

    if root.tag == "CZCanceledPTTMessage":
        pa = next((ident(e) for e in root.iterfind("PlannedTransportIdentifiers") if e.findtext("ObjectType") == "PA"), None)
        if pa is None or root.find("CZDeactivatedSection") is not None:
            return None   # částečné odřeknutí CIS nepředává - když už, nevíme, kde vlak jede
        return ("cancel", pa, (root.findtext("CZPTTCancelation") or "").strip(), calendar(root.find("PlannedCalendar")))
    if root.tag != "CZPTTCISMessage":
        return None
    pa = next((ident(e) for e in root.iterfind("Identifiers/PlannedTransportIdentifiers") if e.findtext("ObjectType") == "PA"), None)
    rel = next((ident(e) for e in root.iterfind("Identifiers/RelatedPlannedTransportIdentifiers")
                if e.findtext("ObjectType") == "PA"), None)
    nsp = defaultdict(list)
    for p in root.findall("NetworkSpecificParameter"):
        nsp[p.findtext("Name")].append(p.findtext("Value") or "")
    stops, first = [], None
    for loc in root.iterfind("CZPTTInformation/CZPTTLocation"):
        acts = {a.text for a in loc.iter("TrainActivityType")}
        ttype, traffic = loc.findtext("TrainType"), loc.findtext("TrafficType")
        if not (acts & STOP_ACTS) or (ttype and ttype != "1") or traffic == "C4":
            continue
        tm = {}
        for t in loc.iterfind("TimingAtLocation/Timing"):
            v = _hms(t.findtext("Time"))
            if v is not None:
                tm[t.get("TimingQualifierCode")] = v + int(t.findtext("Offset") or 0) * DAY
        if not tm:
            continue
        code = (loc.findtext("Location/CountryCodeISO") or "") + (loc.findtext("Location/LocationPrimaryCode") or "")
        name = (loc.findtext("Location/PrimaryLocationName") or "").strip()
        req = "0030" in acts
        pick = 1 if "0029" in acts else (3 if req else 0)
        drop = 1 if "0028" in acts else (3 if req else 0)
        stops.append(("R", code, name, tm.get("ALA"), tm.get("ALD"), pick, drop))
        if first is None:
            first = loc
    m = calendar(root.find("CZPTTInformation/PlannedCalendar"))
    otn = (first.findtext("OperationalTrainNumber") if first is not None else None) or ""
    label = ""
    if first is not None:
        label = COMMERCIAL.get(first.findtext("CommercialTrafficType") or "", TRAFFIC.get(first.findtext("TrafficType") or "", ""))
    agency = (first.findtext("ResponsibleRU") if first is not None else "") or ""
    tname = (nsp.get("CZTrainName") or [""])[0]
    route = (f"V{otn}", f"{label} {otn}".strip(), tname, "rail", agency, "rail", "", "", "")
    j = Journey(m, stops, route, otn, pa)
    om = 0
    obits = (nsp.get("CZOriginalCalendarBitmap") or nsp.get("CZOriginalCalendarBitmaps") or [""])[0].strip()
    if (nsp.get("CZReroute") or ["0"])[0] in ("1", "2") and rel and obits:
        od = _date((nsp.get("CZOriginalCalendarStartDate") or [None])[0])
        om = win.mask(od, obits) if od else 0
    return RailMsg(pa, (root.findtext("CZPTTCreation") or "").strip(), j, rel if om else None, om)


class RailMerger:
    """Skládá vlaky ze zpráv v pořadí zpracování: novější zpráva téže PA nahrazuje starší,
    odklony a odřeknutí odečítají dny."""

    def __init__(self):
        self.pa: dict[str, RailMsg] = {}
        self.reroutes: dict[str, tuple[str, int]] = {}
        self.cancels: list[tuple[str, str, int]] = []
        self.n_msgs = 0

    def add(self, msg: RailMsg):
        self.n_msgs += 1
        if not msg.journey.mask:
            msg.journey.stops = None      # jen zástupce: přebije starší verzi téže PA
        self.pa[msg.pa] = msg
        if msg.related and msg.orig_mask:
            self.reroutes[msg.pa] = (msg.related, msg.orig_mask)
        else:
            self.reroutes.pop(msg.pa, None)

    def cancel(self, pa: str, ts: str, mask: int):
        if mask:
            self.cancels.append((pa, ts, mask))

    def finish(self) -> list[Journey]:
        n_rer = n_can = 0
        for pa, (rel, om) in self.reroutes.items():
            if rel in self.pa and self.pa[rel].journey.mask & om:
                self.pa[rel].journey.mask &= ~om
                n_rer += 1
        for pa, ts, m in self.cancels:
            msg = self.pa.get(pa)
            if msg and msg.journey.mask & m and (not msg.created or not ts or ts >= msg.created):
                msg.journey.mask &= ~m
                n_can += 1
        out = [m.journey for m in self.pa.values() if m.journey.mask and m.journey.stops]
        log(f"vlaky: {self.n_msgs:,} zpráv, {len(self.pa):,} tras PA, odklony ubraly dny {n_rer:,} trasám, "
            f"odřeknutí {n_can:,} trasám; v okně jede {len(out):,}")
        return out


# ------------------------------------------------------------------ výběr verzí linek JDF
@dataclass
class LineVersion:
    licence: str
    vfrom: dt.date
    vto: dt.date
    detour: bool
    num: int
    zip_path: Path
    member: str


def scan_versions(zip_path: Path) -> list[LineVersion]:
    out = []
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if not info.filename.lower().endswith(".xml"):
                continue
            with z.open(info) as fh:
                ln = read_netex_line(fh)
            if not ln or not ln["vfrom"]:
                continue
            m = re.search(r"LINE-(\d+)", info.filename)
            lic = ln["public"] or ln["id"].rsplit(":", 1)[-1].split("_")[0]
            out.append(LineVersion(lic, ln["vfrom"], ln["vto"] or dt.date(2099, 12, 31), ln["detour"],
                                   int(m.group(1)) if m else 0, zip_path, info.filename))
    return out


def select_versions(versions: list[LineVersion], win: Window) -> dict[tuple[Path, str], int]:
    """Pro každou licenci a den platí verze s nejpozdějším FromDate (shoda: výluková, delší platnost,
    vyšší číslo souboru). Vrací {(zip, soubor): maska dnů, kdy verze platí}."""
    by_lic = defaultdict(list)
    for v in versions:
        by_lic[v.licence].append(v)
    owned = defaultdict(int)
    for vs in by_lic.values():
        for j in range(win.ne):
            d = win.ext_day(j)
            cand = [v for v in vs if v.vfrom <= d <= v.vto]
            if cand:
                best = max(cand, key=lambda v: (v.vfrom, v.detour, v.vto, v.num))
                owned[(best.zip_path, best.member)] |= 1 << j
    return owned


# ------------------------------------------------------------------ zápis GTFS
_PICK_RANK = {0: 0, 3: 1, 2: 1, 1: 2}


def _comb(a, b):
    return a if _PICK_RANK.get(a, 2) <= _PICK_RANK.get(b, 2) else b


class GtfsWriter:
    def __init__(self, win: Window, coords: CoordIndex, tmp: Path, keep_unlocated: bool = False):
        self.win, self.coords, self.keep = win, coords, keep_unlocated
        self.full = (1 << win.n) - 1
        self.stops: dict[tuple, list] = {}
        self.stop_ids: set[str] = set()
        self.routes: dict[str, list] = {}
        self.route_of: dict[tuple, str] = {}
        self.agencies: dict[str, tuple] = {}
        self.services: dict[int, str] = {}
        self.counter = defaultdict(int)
        self.trip_info: dict[str, tuple[int, int]] = {}
        self.stats = defaultdict(int)
        self.teleported: set[str] = set()
        tmp.mkdir(parents=True, exist_ok=True)
        self.tmp = tmp
        self._tf = open(tmp / "trips.txt", "w", encoding="utf-8", newline="")
        self._sf = open(tmp / "stop_times.txt", "w", encoding="utf-8", newline="")
        self.tw, self.sw = csv.writer(self._tf, lineterminator="\n"), csv.writer(self._sf, lineterminator="\n")
        self.tw.writerow(["route_id", "service_id", "trip_id", "trip_short_name", "trip_headsign", "cis_id"])
        self.sw.writerow(["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                          "pickup_type", "drop_off_type"])

    def _stop(self, kind: str, key: str, name: str, at=None):
        rec = self.stops.get((kind, key))
        if rec is None:
            c = at or (self.coords.rail(key, name) if kind == "R" else self.coords.bus(name))
            if kind == "R":
                sid = "R" + re.sub(r"[^0-9A-Za-z]", "", key)
            else:
                sid = "J" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
            if sid in self.stop_ids:
                raise RuntimeError(f"kolize stop_id {sid} ({kind} {key})")
            self.stop_ids.add(sid)
            # [stop_id, název, lat, lon, zdroj, zastavení, zastavení bez souřadnic, druh, zkoušeno okolí,
            #  nevěrohodné úseky, úseky]
            rec = [sid, display_name(name) or key, c[0] if c else None, c[1] if c else None, c[2] if c else "",
                   0, 0, kind, False, 0, 0]
            self.stops[(kind, key)] = rec
        elif kind == "R" and len(name) > len(rec[1]):
            rec[1] = name
        return rec

    def add(self, j: Journey, prefix: str) -> bool:
        st = self.stats
        if not (j.mask >> MARGIN) & ((1 << (self.win.n + 1)) - 1):
            st["trips_outside"] += 1
            return False
        rows, day, prev = [], 0, None
        for kind, key, name, a, d, pk, dr in j.stops:
            if a is None and d is None:
                continue
            a = d if a is None else a
            d = a if d is None else d
            if j.unroll:
                a, d = a + day, d + day
                if prev is not None and a + 43200 < prev:
                    day += DAY
                    a, d = a + DAY, d + DAY
                if d + 43200 < a:
                    day += DAY
                    d += DAY
            if prev is not None and a < prev:
                a = prev
            d = max(d, a)
            prev = d
            rows.append((self._stop(kind, key, name), a, d, pk, dr))
        if any(r[0][2] is None and not r[0][8] for r in rows):
            self._locate_by_neighbours([r[0] for r in rows])
        out = []
        unl = []
        for rec, a, d, pk, dr in rows:
            if rec[2] is None and not self.keep:
                unl.append(rec)
                continue
            if out and out[-1][0] is rec:
                o = out[-1]
                o[2], o[3], o[4] = d, _comb(o[3], pk), _comb(o[4], dr)
                continue
            out.append([rec, a, d, pk, dr])
        out = self._fix_teleports(out)
        if len(out) < 2:
            st["trips_no_coords" if unl else "trips_short"] += 1
            for r in unl:
                r[6] += 1
            return False
        k = 0
        if out[0][1] < 0:
            k = (-out[0][1] + DAY - 1) // DAY
            for o in out:
                o[1] += k * DAY
                o[2] += k * DAY
        final = (j.mask >> (MARGIN + k)) & self.full
        if out[-1][1] < DAY:
            final &= ~1      # den před --start: jen spoje přes půlnoc
        if not final:
            st["trips_outside"] += 1
            return False
        for r in unl:
            r[6] += 1
        st["stop_times_unlocated"] += len(unl)
        sid = self.services.get(final)
        if sid is None:
            sid = self.services[final] = f"s{len(self.services) + 1}"
        rid = self._route(j.route)
        self.counter[prefix] += 1
        tid = f"{prefix}{self.counter[prefix]}"
        self.tw.writerow([rid, sid, tid, j.short_name, out[-1][0][1], j.cis_id])
        for i, (rec, a, d, pk, dr) in enumerate(out, 1):
            self.sw.writerow([tid, fmt_time(a), fmt_time(d), rec[0], i, pk, dr])
        self.trip_info[tid] = (rid, final)
        self._check_speeds(out)
        return True

    @staticmethod
    def _plausible(la1, lo1, t1, la2, lo2, t2) -> bool:
        d = math.hypot((la2 - la1) * 111_320, (lo2 - lo1) * 111_320 * math.cos(math.radians(la1)))
        return d <= 3000 or d / max(t2 - t1, 60) * 3.6 <= SPEED_KMH

    def _fix_teleports(self, out: list) -> list:
        """Spoj bus/MHD, který by na úseku "letěl": některá zastávka má polohu stejnojmenné obce
        jinde (poloha je podle názvu a stejný název = jedna zastávka). Zůstane nejdelší posloupnost
        zastávek bez nevěrohodných úseků (při shodě ta, která pokrývá víc spoje) - ostatní se hledají
        stejným názvem u sousedů v posloupnosti (zastávka zvlášť pro tyto spoje), jinak se vynechají."""
        n = len(out)
        if n < 2 or any(o[0][7] != "J" for o in out):
            return out

        def ok(i, j):
            r1, r2 = out[i][0], out[j][0]
            return self._plausible(r1[2], r1[3], out[i][2], r2[2], r2[3], out[j][1])

        if all(ok(i, i + 1) for i in range(n - 1)):
            return out
        best, prev, first = [1] * n, [-1] * n, list(range(n))
        for j in range(n):
            for i in range(j):
                if (best[i] + 1, j - first[i]) > (best[j], j - first[j]) and ok(i, j):
                    best[j], prev[j], first[j] = best[i] + 1, i, first[i]
        j = max(range(n), key=lambda k: (best[k], k - first[k]))
        keep = []
        while j >= 0:
            keep.append(j)
            j = prev[j]
        keep.reverse()
        res, kset = [], set(keep)
        for i, o in enumerate(out):
            if i in kset:
                res.append(o)
                continue
            rec = o[0]
            p = max((k for k in keep if k < i), default=None)
            q = min((k for k in keep if k > i), default=None)
            anch = [k for k in (p, q) if k is not None]
            lat = sum(out[k][0][2] for k in anch) / len(anch)
            lon = sum(out[k][0][3] for k in anch) / len(anch)
            c = self.coords.near_name(rec[1], lat, lon)
            if c and all(self._plausible(out[k][0][2], out[k][0][3], out[k][2], c[0], c[1], o[1]) if k < i else
                         self._plausible(c[0], c[1], o[2], out[k][0][2], out[k][0][3], out[k][1]) for k in anch):
                key = f"{rec[0]}@{c[0]:.4f},{c[1]:.4f}"
                res.append([self._stop("J", key, rec[1], at=c), o[1], o[2], o[3], o[4]])
                self.stats["stop_times_relocated"] += 1
            else:
                rec[6] += 1
                self.teleported.add(rec[0])
                self.stats["stop_times_teleport"] += 1
        return res

    def _check_speeds(self, out: list):
        """Hledá zastávku se zjevně chybnou polohou: spoj by do ní i z ní musel jet nevěrohodně rychle
        (bus/MHD > SPEED_KMH na > 3 km), kdežto přímo mezi sousedy ne. Krajní zastávka je viníkem,
        když je nevěrohodný jen úsek k ní. Počítá se rec[9] (viník) a rec[10] (výskyty ve spojích)."""
        n = len(out)

        def bad(i, j):
            r1, r2 = out[i][0], out[j][0]
            if r1[7] != "J" or r2[7] != "J" or r1[2] is None or r2[2] is None:
                return False
            dist = math.hypot((r2[2] - r1[2]) * 111_320, (r2[3] - r1[3]) * 111_320 * math.cos(math.radians(r1[2])))
            return dist > 3000 and dist / max(out[j][1] - out[i][2], 60) * 3.6 > SPEED_KMH

        segs = [bad(i, i + 1) for i in range(n - 1)]
        if not any(segs):
            for o in out:
                o[0][10] += 1
            return
        for i, o in enumerate(out):
            r = o[0]
            r[10] += 1
            left = segs[i - 1] if i > 0 else None
            right = segs[i] if i < n - 1 else None
            if left and right:
                r[9] += not bad(i - 1, i + 1)
            elif left and right is None:
                r[9] += n >= 3 and not segs[i - 2]
            elif right and left is None:
                r[9] += n >= 3 and not segs[1]

    def _locate_by_neighbours(self, recs: list):
        """Zastávka bez souřadnic: název hledaný do 5 km od sousedních zastávek spoje, které mají
        souřadnice z přímé shody (ne z tohoto odhadu, aby se chyby neřetězily)."""
        ok = [r[2] is not None and not r[4].endswith("_okoli") for r in recs]
        for i, rec in enumerate(recs):
            if rec[2] is not None or rec[8] or (rec[7] == "R" and not rec[0].startswith("RCZ")):
                continue
            prev = next((recs[k] for k in range(i - 1, -1, -1) if ok[k]), None)
            nxt = next((recs[k] for k in range(i + 1, len(recs)) if ok[k]), None)
            anch = [r for r in (prev, nxt) if r is not None]
            if not anch:
                continue
            rec[8] = True
            lat, lon = sum(r[2] for r in anch) / len(anch), sum(r[3] for r in anch) / len(anch)
            c = self.coords.rail_near(rec[1], lat, lon) if rec[7] == "R" else self.coords.near(rec[1], lat, lon)
            if c:
                rec[2], rec[3], rec[4] = c

    def _route(self, r: tuple) -> str:
        key, short, long_, mode, agency, source, lic, ids, ltype = r
        rtype = ROUTE_TYPE.get(mode, 3)
        if source == "mhd" and rtype == 3:
            # NeTEx_DrahyMestske nese u části linek (Ostrava, Liberec) chybně 'bus';
            # jsou to tramvaje (číslo 1-99) a trolejbusy (100+) - jiné autobusy v tom zdroji nejsou
            n = int(lic) % 1000 if lic.isdigit() else 0
            rtype = 0 if 0 < n < 100 else 11
        rid = self.route_of.get((key, rtype))
        if rid:
            return rid
        rid = key if key not in self.routes else f"{key}_{rtype}"
        aid = "A" + (re.sub(r"[^0-9A-Za-z]", "", agency) or "0")
        self.agencies.setdefault(aid, agency)
        self.routes[rid] = [rid, aid, short, long_, rtype, source, lic, ids, ltype]
        self.route_of[(key, rtype)] = rid
        return rid

    def _implausible(self) -> set[str]:
        """Zastávky bus/MHD, kde je většina (>= 75 %) úseků nevěrohodně rychlá -> bez souřadnic."""
        bad = set()
        for r in self.stops.values():
            if r[7] == "J" and r[2] is not None and r[9] >= 2 and r[9] >= 0.75 * r[10]:
                bad.add(r[0])
                r[2] = r[3] = None
                r[4] = f"nevěrohodná poloha ({r[4]})"
        return bad

    def close(self, out: Path, operators: dict, feed_version: str) -> dict:
        self._tf.close()
        self._sf.close()
        win, st = self.win, self.stats
        bad = self._implausible()
        by_sid = {r[0]: r for r in self.stops.values()}
        kept: set[str] = set()
        part = out.with_name(out.name + ".part")
        with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            def put(name, header, rows):
                buf = io.StringIO()
                w = csv.writer(buf, lineterminator="\n")
                w.writerow(header)
                w.writerows(rows)
                z.writestr(name, buf.getvalue())

            # stop_times: zastávky s nevěrohodnou polohou vynechat, spoje s < 2 zastávkami zahodit
            with z.open("stop_times.txt", "w") as fo, open(self.tmp / "stop_times.txt", encoding="utf-8", newline="") as fi:
                tw = io.TextIOWrapper(fo, encoding="utf-8", newline="")
                w, rd = csv.writer(tw, lineterminator="\n"), csv.reader(fi)
                w.writerow(next(rd))

                def flush(rows):
                    ok = [x for x in rows if x[3] not in bad]
                    for x in rows:
                        if x[3] in bad:
                            by_sid[x[3]][6] += 1
                    if len(ok) < 2:
                        st["trips_implausible"] += 1
                        return
                    if len(ok) < len(rows):
                        st["stop_times_unlocated"] += len(rows) - len(ok)
                    kept.add(ok[0][0])
                    for i, x in enumerate(ok, 1):
                        x[4] = i
                        by_sid[x[3]][5] += 1
                    w.writerows(ok)
                    st["stop_times"] += len(ok)

                cur, buf = None, []
                for row in rd:
                    if row[0] != cur:
                        if buf:
                            flush(buf)
                        cur, buf = row[0], []
                    buf.append(row)
                if buf:
                    flush(buf)
                tw.flush()
                tw.detach()
            with z.open("trips.txt", "w") as fo, open(self.tmp / "trips.txt", encoding="utf-8", newline="") as fi:
                tw = io.TextIOWrapper(fo, encoding="utf-8", newline="")
                w, rd = csv.writer(tw, lineterminator="\n"), csv.reader(fi)
                w.writerow(next(rd))
                w.writerows(row for row in rd if row[2] in kept)
                tw.flush()
                tw.detach()
            used = [r for r in self.stops.values() if r[5]]
            used_routes = {self.trip_info[t][0] for t in kept}
            routes = [r for r in self.routes.values() if r[0] in used_routes]
            agencies = sorted({(r[1], self.agencies[r[1]]) for r in routes})
            put("agency.txt", ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"],
                [[aid, operators.get(code, ("",))[0] or (f"dopravce {code}" if code else "neznámý dopravce"),
                  _url(operators.get(code, ("", ""))[1]), "Europe/Prague", "cs"] for aid, code in agencies])
            put("stops.txt", ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station",
                              "cis_coord_source"],
                [[r[0], r[1], "" if r[2] is None else f"{r[2]:.6f}", "" if r[3] is None else f"{r[3]:.6f}", 0, "", r[4]]
                 for r in sorted(used, key=lambda r: r[0])])
            put("routes.txt", ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type",
                               "route_color", "route_text_color", "cis_source", "cis_licence", "cis_ids", "cis_line_type"],
                [[r[0], r[1], r[2], r[3], r[4], "", "", r[5], r[6], r[7], r[8]] for r in routes])
            put("calendar.txt", ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
                                 "sunday", "start_date", "end_date"], [])
            cd = []
            for m, sid in self.services.items():
                for i in range(win.n):
                    if m >> i & 1:
                        cd.append([sid, win.day(i).strftime("%Y%m%d"), 1])
            put("calendar_dates.txt", ["service_id", "date", "exception_type"], cd)
            put("transfers.txt", ["from_stop_id", "to_stop_id", "transfer_type", "min_transfer_time"], [])
            put("feed_info.txt", ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date",
                                  "feed_end_date", "feed_version"],
                [["CIS JŘ (Ministerstvo dopravy ČR), převod izochrony.cisjr", "https://portal.cisjr.cz", "cs",
                  (win.start + dt.timedelta(days=1)).strftime("%Y%m%d"), win.end.strftime("%Y%m%d"), feed_version]])
        part.replace(out)
        for p in (self.tmp / "trips.txt", self.tmp / "stop_times.txt"):
            p.unlink()
        # statistiky
        st["trips"] = len(kept)
        per_day = defaultdict(lambda: [0] * win.n)
        for t in kept:
            rid, final = self.trip_info[t]
            c = per_day[self.routes[rid][4]]
            for i in range(win.n):
                if final >> i & 1:
                    c[i] += 1
        all_seen = [r for r in self.stops.values() if r[5] or r[6]]
        unl = [r for r in all_seen if r[2] is None]
        src = defaultdict(int)
        for r in used:
            src[r[4] or "bez souřadnic"] += 1
        rt_routes = defaultdict(int)
        for r in routes:
            rt_routes[r[4]] += 1
        return {
            "stops_used": len(used), "stops_seen": len(all_seen), "stops_unlocated": len(unl),
            "stops_unlocated_rail": sum(1 for r in unl if r[7] == "R"), "stops_implausible": len(bad),
            "coord_sources": dict(src), "routes_by_type": dict(sorted(rt_routes.items())),
            "services": len(self.services), "calendar_dates": len(cd),
            "stops_teleport": len(self.teleported),
            "trips_per_day": {str(t): {win.day(i).isoformat(): c[i] for i in range(win.n)}
                              for t, c in sorted(per_day.items())},
            "unlocated_top": [(r[1], r[6], r[4]) for r in sorted(unl, key=lambda r: -r[6])[:60]],
            **{k: v for k, v in st.items()},
        }


def _url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return "https://portal.cisjr.cz"
    return u if re.match(r"https?://", u) else "http://" + u


# ------------------------------------------------------------------ stahování
def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', lambda m: f"%{ord(m.group()):02X}", name.rsplit("/", 1)[-1])


def _ftp() -> ftplib.FTP:
    f = ftplib.FTP(FTP_HOST, timeout=120, encoding="cp1250")
    f.login()
    return f


_FTP_ERRORS = (OSError, EOFError, ftplib.error_temp, ftplib.error_reply)


class FtpSession:
    """Řídicí spojení, které se po výpadku (server zavírá nečinná spojení) samo obnoví."""

    def __init__(self):
        self.ftp = _ftp()

    def __call__(self, fn):
        for attempt in range(3):
            try:
                return fn(self.ftp)
            except _FTP_ERRORS:
                if attempt == 2:
                    raise
                self.close()
                time.sleep(2 + 3 * attempt)
                self.ftp = _ftp()

    def close(self):
        try:
            self.ftp.quit()
        except (*_FTP_ERRORS, ftplib.Error):
            pass


def ftp_fetch(ftp: ftplib.FTP, remote: str, local: Path) -> bool:
    """Stáhne soubor, pokud se změnil (velikost + MDTM) - přerušené stahování naváže (REST)."""
    size = ftp.size(remote)
    try:
        mdtm = ftp.sendcmd("MDTM " + remote)[4:].strip()
    except ftplib.error_perm:
        mdtm = ""
    meta = {"remote": remote, "size": size, "mdtm": mdtm}
    mp = local.with_name(local.name + ".meta.json")
    if local.exists() and local.stat().st_size == size and _read_json(mp) == meta:
        return False
    part, pmp = local.with_name(local.name + ".part"), local.with_name(local.name + ".part.json")
    off = part.stat().st_size if part.exists() and _read_json(pmp) == meta and part.stat().st_size < size else 0
    if not off:
        pmp.write_text(json.dumps(meta), encoding="utf-8")
    log(f"  stahuji {remote} ({size / 1e6:.1f} MB{f', navazuji od {off / 1e6:.1f} MB' if off else ''})")
    with open(part, "ab" if off else "wb") as fh:
        ftp.retrbinary("RETR " + remote, fh.write, blocksize=1 << 20, rest=off or None)
    if part.stat().st_size != size:
        raise IOError(f"{remote}: staženo {part.stat().st_size} z {size} B")
    part.replace(local)
    mp.write_text(json.dumps(meta), encoding="utf-8")
    pmp.unlink(missing_ok=True)
    return True


def ftp_mirror(files: list[tuple[str, Path]]) -> int:
    """Stáhne malé soubory, které lokálně chybí (zprávy CZPTT se nemění), paralelně FTP_WORKERS spojeními."""
    todo = [(r, p) for r, p in files if not p.exists()]
    if not todo:
        return 0
    log(f"  stahuji {len(todo):,} zpráv CZPTT ({FTP_WORKERS} spojení) ...")
    local = threading.local()
    done = [0]
    lock = threading.Lock()

    def one(item):
        r, p = item
        if not hasattr(local, "ftp"):
            local.ftp = _ftp()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".part")
        for attempt in range(3):
            try:
                with open(tmp, "wb") as fh:
                    local.ftp.retrbinary("RETR " + r, fh.write)
                tmp.replace(p)
                break
            except (OSError, EOFError, ftplib.Error):
                if attempt == 2:
                    raise
                time.sleep(2)
                try:
                    local.ftp.close()
                finally:
                    local.ftp = _ftp()
        with lock:
            done[0] += 1
            if done[0] % 500 == 0:
                log(f"    {done[0]:,}/{len(todo):,}")

    with ThreadPoolExecutor(FTP_WORKERS) as ex:
        list(ex.map(one, todo))
    return len(todo)


class _HttpRange(io.RawIOBase):
    """Soubor na HTTP serveru s podporou Range - zipfile z něj přečte jen potřebné části."""

    def __init__(self, url: str, size: int):
        self.url, self.size, self.pos = url, size, 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else (self.pos + off if whence == 1 else self.size + off)
        return self.pos

    def readinto(self, b):
        n = min(len(b), self.size - self.pos)
        if n <= 0:
            return 0
        req = urllib.request.Request(self.url, headers={"User-Agent": USER_AGENT,
                                                        "Range": f"bytes={self.pos}-{self.pos + n - 1}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = r.read()
        b[:len(data)] = data
        self.pos += len(data)
        return len(data)


def fetch_jrutil_stops(local: Path) -> bool:
    """Z JDF_merged_GTFS.zip (~150 MB) stáhne přes HTTP Range jen stops.txt (~1 MB komprimovaně)."""
    req = urllib.request.Request(JRUTIL_URL, method="HEAD", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        size = int(r.headers["Content-Length"])
        meta = {"url": JRUTIL_URL, "size": size, "etag": r.headers.get("ETag", ""),
                "modified": r.headers.get("Last-Modified", "")}
    mp = local.with_name(local.name + ".meta.json")
    if local.exists() and _read_json(mp) == meta:
        return False
    log(f"  stahuji stops.txt z {JRUTIL_URL} (HTTP Range)")
    with zipfile.ZipFile(io.BufferedReader(_HttpRange(JRUTIL_URL, size), buffer_size=1 << 20)) as z:
        data = z.read("stops.txt")
    tmp = local.with_name(local.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(local)
    mp.write_text(json.dumps(meta), encoding="utf-8")
    return True


@dataclass
class Sources:
    bus: list[Path] = field(default_factory=list)
    mhd: list[Path] = field(default_factory=list)
    # vlaky v pořadí zpracování: ("netex_zip" | "czptt_zip" | "czptt_dir", cesta)
    rail: list[tuple[str, Path]] = field(default_factory=list)
    jrutil_stops: Path | None = None


def _month_end(ym: str) -> dt.date:
    y, m = int(ym[:4]), int(ym[5:])
    return (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))


def download(win: Window, offline: bool = False, jrutil: bool = True, only: set[str] | None = None) -> Sources:
    only = only or {"bus", "mhd", "rail"}
    CIS_DIR.mkdir(parents=True, exist_ok=True)
    src = Sources()
    ftp = None if offline else FtpSession()

    def nlst(path: str) -> list[str]:
        return [n.rsplit("/", 1)[-1] for n in ftp(lambda f: f.nlst(path))]

    try:
        def get(remote: str) -> Path | None:
            p = CIS_DIR / _safe_name(remote)
            if ftp is not None:
                ftp(lambda f: ftp_fetch(f, remote, p))
            return p if p.exists() else None

        if "bus" in only and (p := get("/netex/NeTEx_VerejnaLinkovaDoprava.zip")):
            src.bus.append(p)
        if "mhd" in only and (p := get("/netex/NeTEx_DrahyMestske.zip")):
            src.mhd.append(p)
        if "rail" in only:
            netex = nlst("/netex") if ftp else [p.name for p in CIS_DIR.glob("NeTEx_GVD*.zip")]
            for year in gvd_years(win):
                bases = sorted(n for n in netex if re.fullmatch(rf"NeTEx_GVD{year}(_\d+)?\.zip", n, re.I))
                ups = sorted(n for n in netex if re.fullmatch(rf"NeTEx_GVD{year}_updates_\d{{4}}-\d{{2}}\.zip", n, re.I))
                szdc = f"/draha/celostatni/szdc/{year}"
                ylocal = CIS_DIR / "szdc" / str(year)
                if ftp:
                    try:
                        entries = nlst(szdc)
                    except ftplib.error_perm:
                        entries = []
                else:
                    entries = [p.name for p in CIS_DIR.glob(f"JR{year}.zip")] + [p.name for p in CIS_DIR.glob(f"JR{year}.ZIP")]
                    entries += [p.name for p in ylocal.glob("????-??")] if ylocal.exists() else []
                for n in bases:
                    if p := get("/netex/" + n):
                        src.rail.append(("netex_zip", p))
                if not bases:
                    czb = [n for n in entries if n.lower() == f"jr{year}.zip"]
                    if czb and (p := get(f"{szdc}/{czb[0]}")):
                        src.rail.append(("czptt_zip", p))
                    elif not czb:
                        log(f"  POZOR: pro GVD {year} není kmenový JŘ (NeTEx ani CZPTT)")
                covered = set()
                up_paths = {}
                for n in ups:
                    ym = re.search(r"(\d{4}-\d{2})\.zip", n).group(1)
                    if p := get("/netex/" + n):
                        up_paths[ym] = p
                        # update vydaný poslední den měsíce nebo později pokrývá zprávy celého měsíce
                        mt = (_read_json(p.with_name(p.name + ".meta.json")) or {}).get("mdtm", "")
                        if mt[:8] >= _month_end(ym).strftime("%Y%m%d"):
                            covered.add(ym)
                months = sorted(n for n in entries if re.fullmatch(r"\d{4}-\d{2}", n))
                c_lo = (win.start - dt.timedelta(days=CANCEL_LOOKBACK)).strftime("%Y%m%d")
                c_hi = min(win.end, gvd_period(year)[1]).strftime("%Y%m%d")
                for ym in sorted(set(months) | set(up_paths)):
                    if ym in up_paths:
                        src.rail.append(("netex_zip", up_paths[ym]))
                    if ym not in months:
                        continue
                    mdir = ylocal / ym
                    if ftp:
                        names = nlst(f"{szdc}/{ym}")
                        want = []
                        for n in names:
                            cm = re.match(r"cancel_.*_(\d{8})\.xml", n)
                            if (cm and c_lo <= cm.group(1) <= c_hi) or (not cm and ym not in covered and n.startswith("PA_")):
                                want.append((f"{szdc}/{ym}/{n}", mdir / _safe_name(n)))
                        ftp_mirror(want)
                    if mdir.exists():
                        src.rail.append(("czptt_dir", mdir))
        if jrutil and not offline:
            try:
                fetch_jrutil_stops(CIS_DIR / "jrutil_stops.txt")
            except OSError as e:
                log(f"  JrUtil nedostupný ({e}); souřadnice autobusů jen z OSM/PID")
        if jrutil and (CIS_DIR / "jrutil_stops.txt").exists():
            src.jrutil_stops = CIS_DIR / "jrutil_stops.txt"
    finally:
        if ftp is not None:
            ftp.close()
    return src


# ------------------------------------------------------------------ hlavní převod
def _rail_peek(data_head: bytes, win: Window) -> bool:
    """True, pokud se obdobím zpráva může týkat okna (hledá FromDate/ToDate v UicOperatingPeriod)."""
    txt = data_head.decode("utf-8", "replace")
    found = re.findall(r"<UicOperatingPeriod[^>]*>\s*<FromDate>([^<]+)</FromDate>\s*<ToDate>([^<]+)</ToDate>", txt)
    if not found:
        return True
    return any(win.overlaps(_date(a), _date(b), PEEK_MARGIN) for a, b in found)


def process_rail(src_list: list[tuple[str, Path]], win: Window, operators: dict) -> list[Journey]:
    rm = RailMerger()
    skipped = 0
    for kind, path in src_list:
        t = time.time()
        n0 = rm.n_msgs
        if kind == "netex_zip":
            with zipfile.ZipFile(path) as z:
                names = sorted(z.namelist(), key=lambda n: (n[-12:-4], n))
                for n in names:
                    if not n.lower().endswith(".xml"):
                        continue
                    data = z.read(n)     # jedna zpráva = jeden vlak, max. stovky kB
                    if not _rail_peek(data[:65536], win) and pa_from_name(n) not in rm.pa:
                        skipped += 1
                        continue
                    for msg in netex_rail_msgs(io.BytesIO(data), win, operators):
                        rm.add(msg)
        elif kind == "czptt_zip":
            with zipfile.ZipFile(path) as z:
                for n in sorted(z.namelist()):
                    if n.lower().endswith(".xml"):
                        _czptt_into(rm, z.read(n), win)
        elif kind == "czptt_dir":
            files = sorted(path.iterdir(), key=lambda p: p.name)
            # nejdřív nové trasy (podle času vzniku uvnitř zprávy), odřeknutí se uplatní nakonec
            msgs = []
            for p in files:
                if p.name.endswith(".part") or not p.is_file():
                    continue
                try:
                    data = gzip.decompress(p.read_bytes())
                except OSError:
                    data = p.read_bytes()
                r = parse_czptt(data, win)
                if r is not None:
                    msgs.append(r)
            for r in sorted((m for m in msgs if isinstance(m, RailMsg)), key=lambda m: m.created):
                rm.add(r)
            for r in msgs:
                if isinstance(r, tuple):
                    rm.cancel(r[1], r[2], r[3])
        n_can = sum(isinstance(r, tuple) for r in msgs) if kind == "czptt_dir" else 0
        log(f"  {path.name}: {rm.n_msgs - n0:,} zpráv tras" + (f", {n_can:,} odřeknutí" if n_can else "")
            + f" ({time.time() - t:.0f} s)")
    if skipped:
        log(f"  {skipped:,} zpráv mimo okno přeskočeno")
    return rm.finish()


def _czptt_into(rm: RailMerger, data: bytes, win: Window):
    r = parse_czptt(data, win)
    if isinstance(r, RailMsg):
        rm.add(r)
    elif isinstance(r, tuple):
        rm.cancel(r[1], r[2], r[3])


def apply_town_hint(journeys: list, coords: CoordIndex, line: dict | None):
    """Názvy bez obce (MHD menších měst: 'Divadlo') doplní obcí odvozenou z linky - když ji nelze
    určit, zastávka zůstane vázaná na licenci linky (stejný název v jiném městě je jiná zastávka)."""
    names = {s[2] for j, _ in journeys for s in j.stops}
    # holý název, který sám jednoznačně existuje (zastávka v obci bez části: 'Senorady'), zůstává
    bare = {n for n in names if "," not in n.strip(", ") and coords.bus(n) is None}
    if not bare:
        return
    comma_towns = [n.split(",")[0].strip() for n in names if n not in bare and n.split(",")[0].strip()]
    town = coords.town_hint(sorted(bare), comma_towns)
    lic = (line or {}).get("public", "")
    for j, _ in journeys:
        st = []
        for kind, key, name, *rest in j.stops:
            if name in bare:
                if town:
                    name = f"{town},{name}"
                    key = name_key(name)
                else:
                    key = f"{key}|{lic}"
            st.append((kind, key, name, *rest))
        j.stops = st


def build(out: Path, win: Window, src: Sources, coords: CoordIndex, keep_unlocated: bool = False,
          tmp: Path | None = None) -> dict:
    t0 = time.time()
    tmp = tmp or out.parent / (out.stem + "_tmp")
    w = GtfsWriter(win, coords, tmp, keep_unlocated)
    operators: dict[str, tuple] = {}
    versions = []
    jdf = [("bus", p) for p in src.bus] + [("mhd", p) for p in src.mhd]
    for _, p in jdf:
        t = time.time()
        v = scan_versions(p)
        log(f"{p.name}: {len(v):,} verzí linek ({time.time() - t:.0f} s)")
        versions += v
    owned = select_versions(versions, win)
    for source, p in jdf:
        t = time.time()
        n_files = n_tr = 0
        with zipfile.ZipFile(p) as z:
            for n in sorted(z.namelist()):
                m = owned.get((p, n))
                if not m:
                    continue
                n_files += 1
                with z.open(n) as fh:
                    line, journeys, _ = parse_netex(fh, win, source, operators)
                apply_town_hint(journeys, coords, line)
                for j, _ in journeys:
                    j.mask &= m
                    if j.mask and w.add(j, "b" if source == "bus" else "m"):
                        n_tr += 1
        log(f"{p.name}: {n_files:,} platných verzí linek, {n_tr:,} spojů ({time.time() - t:.0f} s)")
    if src.rail:
        t = time.time()
        n_tr = sum(w.add(j, "v") for j in process_rail(src.rail, win, operators))
        log(f"vlaky: {n_tr:,} spojů ({time.time() - t:.0f} s)")
    version = f"{dt.datetime.now():%Y-%m-%d %H:%M}; zdroje: " + ", ".join(
        f"{p.name}" for p in src.bus + src.mhd + [p for _, p in src.rail])
    stats = w.close(out, operators, version[:900])
    try:
        tmp.rmdir()
    except OSError:
        pass
    stats["seconds"] = round(time.time() - t0)
    stats["window"] = [win.start.isoformat(), win.end.isoformat()]
    return stats


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="python -m izochrony.cisjr", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--start", default=dt.date.today().isoformat(), help="první den (YYYY-MM-DD), výchozí dnes")
    ap.add_argument("--days", type=int, default=21, help="počet dní od --start (výchozí 21)")
    ap.add_argument("--offline", action="store_true", help="nestahovat, jen data/raw/cisjr/")
    ap.add_argument("--no-jrutil", action="store_true", help="nepoužít souřadnice JrUtil (jen OSM a PID)")
    ap.add_argument("--keep-unlocated", action="store_true", help="ponechat zastávky bez souřadnic")
    ap.add_argument("--only", default="bus,mhd,rail", help="podmnožina bus,mhd,rail")
    a = ap.parse_args(argv)
    start = dt.date.fromisoformat(a.start)
    win = Window(start - dt.timedelta(days=1), a.days + 1)
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    t = time.time()
    log(f"okno {win.start} .. {win.end} (GVD {', '.join(map(str, gvd_years(win)))})")
    src = download(win, offline=a.offline, jrutil=not a.no_jrutil, only=only)
    log(f"zdroje připraveny ({time.time() - t:.0f} s)")
    coords = build_coord_index(src.jrutil_stops, OSM_PBF, PID_GTFS)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    stats = build(out, win, src, coords, keep_unlocated=a.keep_unlocated)
    stats["total_seconds"] = round(time.time() - t)
    stats["out_mb"] = round(out.stat().st_size / 1e6, 1)
    (CIS_DIR / "last_build.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    log(f"\n{out} ({stats['out_mb']} MB), {stats['trips']:,} spojů, {stats['stop_times']:,} zastavení, "
        f"{stats['stops_used']:,} zastávek; bez souřadnic vynecháno {stats['stops_unlocated']:,} zastávek "
        f"({stats.get('stop_times_unlocated', 0):,} zastavení), {stats['total_seconds']} s")
    log(f"linky podle route_type: {stats['routes_by_type']}; souřadnice: {stats['coord_sources']}")
    log(f"statistiky: {CIS_DIR / 'last_build.json'}")


if __name__ == "__main__":
    main()
