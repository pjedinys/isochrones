"""Pojmenovaná místa z OSM pro hledání v aplikaci: obchody, služby, turistické cíle, zastávky, ulice,
obce a čtvrti.

    python -m izochrony.pois        # data/raw/*.osm.pbf -> data/graph/cz/pois.json.gz (~2-3 min)

Tři průchody souborem (pyosmium): uzly a cesty s klíči míst (poloha cesty = průměr jejích uzlů),
relace (multipolygony, např. parky a obchodní centra) a jejich vnější cesty. Duplicity (totéž místo
jako bod i plocha) se slučují podle názvu a druhu do 300 m, nástupiště jedné zastávky do 400 m, úseky
jedné ulice do 600 m. Hledá se i podle alternativních názvů (alt_name, official_name, short_name,
old_name). Obec u místa: addr:city, jinak nejbližší obec/město. Výstup čte export
(site/data/pois.json.gz) - stavba běží s grafy (týdně), protože potřebuje .pbf.
"""
from __future__ import annotations

import gzip
import json
import math
import sys
import time
import unicodedata

import numpy as np
from scipy.spatial import cKDTree

from . import config as C

OUT = C.GRAPH_DIR / "cz" / "pois.json.gz"
KEYS = ("amenity", "shop", "tourism", "leisure", "historic", "place", "natural", "aeroway", "railway",
        "public_transport", "healthcare", "office", "building")
FILTER_KEYS = KEYS + ("highway",)
STREETS = {"residential", "living_street", "pedestrian", "unclassified", "tertiary", "secondary", "primary",
           "trunk", "service", "track"}   # pojmenované cesty těchto druhů = ulice
STOP_KINDS = {"highway=bus_stop", "railway=tram_stop", "public_transport=platform", "public_transport=stop_position"}
ALT_KEYS = ("alt_name", "official_name", "short_name", "old_name", "name:cs", "loc_name")

# druh místa -> (popisek v aplikaci, váha při řazení, další hledaná slova)
LABELS = {
    "shop=mall": ("obchodní centrum", 3, "oc"), "shop=department_store": ("obchodní dům", 3, "od"),
    "shop=supermarket": ("supermarket", 2, ""), "shop=convenience": ("večerka", 1, "potraviny"),
    "shop=bakery": ("pekárna", 1, ""), "shop=butcher": ("řeznictví", 1, ""), "shop=clothes": ("oblečení", 1, ""),
    "shop=shoes": ("obuv", 1, ""), "shop=hairdresser": ("kadeřnictví", 1, ""), "shop=beauty": ("kosmetika", 1, ""),
    "shop=chemist": ("drogerie", 1, ""), "shop=hardware": ("železářství", 1, ""),
    "shop=doityourself": ("hobbymarket", 2, ""), "shop=electronics": ("elektro", 1, ""),
    "shop=mobile_phone": ("mobilní telefony", 1, ""), "shop=florist": ("květinářství", 1, ""),
    "shop=furniture": ("nábytek", 1, ""), "shop=optician": ("optika", 1, ""), "shop=books": ("knihkupectví", 1, ""),
    "shop=car": ("autosalon", 1, ""), "shop=car_repair": ("autoservis", 1, ""), "shop=bicycle": ("kola", 1, ""),
    "shop=sports": ("sportovní potřeby", 1, ""), "shop=toys": ("hračky", 1, ""), "shop=pet": ("chovatelské potřeby", 1, ""),
    "shop=alcohol": ("alkohol", 1, ""), "shop=kiosk": ("trafika", 1, ""), "shop=newsagent": ("trafika", 1, ""),
    "shop=garden_centre": ("zahradnictví", 1, ""), "shop=jewelry": ("klenoty", 1, ""), "shop=gift": ("dárky", 1, ""),
    "shop=variety_store": ("smíšené zboží", 1, ""), "shop=greengrocer": ("ovoce a zelenina", 1, ""),
    "shop=travel_agency": ("cestovní kancelář", 1, ""), "shop=laundry": ("prádelna", 1, ""),
    "amenity=restaurant": ("restaurace", 1, ""), "amenity=cafe": ("kavárna", 1, ""),
    "amenity=fast_food": ("rychlé občerstvení", 1, "bistro"), "amenity=pub": ("hospoda", 1, ""), "amenity=bar": ("bar", 1, ""),
    "amenity=biergarten": ("pivní zahrádka", 1, ""), "amenity=ice_cream": ("zmrzlina", 1, ""),
    "amenity=school": ("škola", 2, "zs zš"), "amenity=kindergarten": ("mateřská škola", 1, "ms mš školka"),
    "amenity=university": ("vysoká škola", 3, "univerzita"), "amenity=college": ("vyšší odborná škola", 2, ""),
    "amenity=hospital": ("nemocnice", 3, ""), "amenity=clinic": ("poliklinika", 2, ""), "amenity=doctors": ("lékař", 1, ""),
    "amenity=dentist": ("zubař", 1, ""), "amenity=pharmacy": ("lékárna", 1, ""), "amenity=veterinary": ("veterinář", 1, ""),
    "amenity=bank": ("banka", 1, ""), "amenity=post_office": ("pošta", 2, ""), "amenity=police": ("policie", 2, ""),
    "amenity=fire_station": ("hasiči", 1, ""), "amenity=townhall": ("úřad", 2, "radnice"), "amenity=library": ("knihovna", 2, ""),
    "amenity=theatre": ("divadlo", 3, ""), "amenity=cinema": ("kino", 3, ""), "amenity=arts_centre": ("kulturní centrum", 2, ""),
    "amenity=community_centre": ("komunitní centrum", 1, ""), "amenity=place_of_worship": ("kostel", 2, "chrám"),
    "amenity=fuel": ("čerpací stanice", 1, "benzinka pumpa"), "amenity=parking": ("parkoviště", 1, ""),
    "amenity=charging_station": ("nabíjecí stanice", 1, ""), "amenity=bus_station": ("autobusové nádraží", 3, "an"),
    "amenity=ferry_terminal": ("přívoz", 1, ""), "amenity=marketplace": ("tržiště", 2, "trh"),
    "amenity=nursing_home": ("domov seniorů", 1, ""), "amenity=social_facility": ("sociální služby", 1, ""),
    "amenity=nightclub": ("klub", 1, ""), "amenity=casino": ("kasino", 1, ""), "amenity=embassy": ("velvyslanectví", 2, ""),
    "amenity=courthouse": ("soud", 2, ""), "amenity=grave_yard": ("hřbitov", 1, ""), "amenity=car_wash": ("myčka", 1, ""),
    "amenity=car_rental": ("půjčovna aut", 1, ""), "amenity=bicycle_rental": ("půjčovna kol", 1, ""),
    "amenity=toilets": ("WC", 0, "toalety"), "amenity=shelter": ("přístřešek", 0, ""),
    "tourism=hotel": ("hotel", 2, ""), "tourism=motel": ("motel", 1, ""), "tourism=hostel": ("hostel", 1, ""),
    "tourism=guest_house": ("penzion", 1, ""), "tourism=camp_site": ("kemp", 1, "autokemp"),
    "tourism=museum": ("muzeum", 3, ""), "tourism=gallery": ("galerie", 2, ""), "tourism=attraction": ("turistický cíl", 3, ""),
    "tourism=viewpoint": ("vyhlídka", 2, ""), "tourism=zoo": ("zoo", 3, "zoologická zahrada"),
    "tourism=theme_park": ("zábavní park", 3, ""), "tourism=information": ("informace", 0, ""),
    "tourism=artwork": ("umělecké dílo", 0, ""), "tourism=chalet": ("chata", 1, ""), "tourism=alpine_hut": ("horská chata", 1, ""),
    "tourism=apartment": ("apartmány", 0, ""), "tourism=picnic_site": ("místo na piknik", 0, ""),
    "leisure=park": ("park", 3, "sady"), "leisure=sports_centre": ("sportovní centrum", 2, "sportoviště"),
    "leisure=stadium": ("stadion", 3, ""), "leisure=swimming_pool": ("bazén", 2, "koupaliště"),
    "leisure=water_park": ("aquapark", 3, "akvapark"), "leisure=playground": ("dětské hřiště", 0, ""),
    "leisure=pitch": ("hřiště", 1, ""), "leisure=fitness_centre": ("fitness", 1, "posilovna"),
    "leisure=garden": ("zahrada", 2, ""), "leisure=nature_reserve": ("přírodní rezervace", 2, ""),
    "leisure=golf_course": ("golf", 2, ""), "leisure=ice_rink": ("zimní stadion", 2, ""), "leisure=marina": ("přístav", 1, ""),
    "historic=castle": ("hrad, zámek", 3, "hrad zámek"), "historic=monument": ("pomník", 1, ""),
    "historic=memorial": ("památník", 1, ""), "historic=ruins": ("zřícenina", 2, ""), "historic=church": ("kostel", 2, ""),
    "historic=archaeological_site": ("archeologická lokalita", 1, ""), "historic=wayside_cross": ("kříž", 0, ""),
    "historic=wayside_shrine": ("boží muka", 0, ""),
    "place=city": ("město", 6, ""), "place=town": ("město", 5, ""), "place=village": ("obec", 4, ""),
    "place=suburb": ("čtvrť", 4, ""), "place=quarter": ("čtvrť", 3, ""), "place=neighbourhood": ("místní část", 2, ""),
    "place=hamlet": ("osada", 2, ""), "place=isolated_dwelling": ("samota", 1, ""), "place=locality": ("místo", 1, ""),
    "natural=peak": ("vrchol", 2, "kopec hora"), "aeroway=aerodrome": ("letiště", 4, ""),
    "railway=station": ("nádraží", 4, "vlak stanice"), "railway=halt": ("železniční zastávka", 2, "vlak"),
    "public_transport=station": ("stanice", 3, ""), "healthcare=hospital": ("nemocnice", 3, ""),
    "office=government": ("úřad", 2, ""), "building=train_station": ("nádraží", 3, ""),
    "tourism=information": ("informační centrum", 2, "infocentrum"),
    "stop": ("zastávka", 3, "zastavka"), "street": ("ulice", 2, "ul"),
}
SKIP_VALUES = {"vending_machine", "bench", "waste_basket", "waste_disposal", "parking_space", "parking_entrance",
               "bicycle_parking", "telephone", "clock", "hunting_stand", "grit_bin", "post_box", "recycling",
               "drinking_water", "fountain", "atm", "letter_box", "parcel_locker", "yes", "no"}
# drobnosti, které by index zahltily (pomístní názvy, pamětní desky, kříže - rozcestníky viz kind_of)
SKIP_KINDS = {"place=locality", "historic=memorial", "historic=wayside_cross", "historic=wayside_shrine",
              "historic=boundary_stone", "amenity=shelter"}
PLACE_TOWN = ("city", "town", "village")


def norm(s: str) -> str:
    """Bez diakritiky, malá písmena (stejně normalizuje aplikace)."""
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def kind_of(tags) -> str | None:
    """Druh místa "klíč=hodnota" podle prvního klíče s rozumnou hodnotou (None = nebrat)."""
    for k in KEYS:
        v = tags.get(k)
        if not v or v in SKIP_VALUES or f"{k}={v}" in SKIP_KINDS:
            continue
        if k == "tourism" and v == "information" and tags.get("information") != "office":
            continue   # jen informační centra, ne rozcestníky a tabule
        if k == "public_transport" and v in ("platform", "stop_position"):
            continue   # zastávky zvlášť (stop_of)
        if k == "building" and f"{k}={v}" not in LABELS:
            continue   # budovy jen nádraží - jinak by šly všechny pojmenované domy
        if k == "office" and f"{k}={v}" not in LABELS:
            continue   # kanceláře firem by index zahltily
        if k in ("natural", "aeroway", "railway", "public_transport", "healthcare") and f"{k}={v}" not in LABELS:
            continue
        return f"{k}={v}"
    return None


def stop_of(tags) -> bool:
    return any(f"{k}={tags.get(k)}" in STOP_KINDS for k in ("highway", "railway", "public_transport"))


def alts(tags, name) -> str:
    seen, out = {name}, []
    for k in ALT_KEYS:
        v = tags.get(k)
        if v and v not in seen:
            seen.add(v)
            out.append(v.strip())
    return "|".join(out)


def extract(pbf=C.OSM_PBF):
    import osmium
    t0 = time.time()
    out = []   # (name, kind, city, lon, lat, osm_type, alt)

    def add(o, lon, lat, typ):
        tags = o.tags
        name = tags.get("name")
        if not name or not (-180 <= lon <= 180):
            return
        name = name.strip()
        if typ == "w" and tags.get("highway") in STREETS:
            kind = "street"
        elif stop_of(tags):
            kind = "stop"
        else:
            kind = kind_of(tags)
        if kind:
            pop = tags.get("population", "") if kind.startswith("place=") else ""
            out.append((name, kind, tags.get("addr:city", ""), lon, lat, typ, alts(tags, name),
                        int(pop) if pop.isdigit() else 0))

    # 1) uzly a cesty s klíči míst, zastávky a pojmenované ulice
    fp = (osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
          .with_locations("flex_mem").with_filter(osmium.filter.KeyFilter(*FILTER_KEYS)))
    for o in fp:
        if "name" not in o.tags:
            continue
        if o.is_node():
            if o.location.valid():
                add(o, o.location.lon, o.location.lat, "n")
        else:
            nodes = o.nodes
            if o.tags.get("highway") in STREETS:   # ulice: prostřední uzel úseku stačí na hledání
                n = nodes[len(nodes) // 2]
                if n.location.valid():
                    add(o, n.lon, n.lat, "w")
                continue
            xs = [n.lon for n in nodes if n.location.valid()]
            ys = [n.lat for n in nodes if n.location.valid()]
            if len(xs) > 1 and nodes[0].ref == nodes[-1].ref:
                xs, ys = xs[:-1], ys[:-1]
            if xs:
                add(o, sum(xs) / len(xs), sum(ys) / len(ys), "w")
    print(f"  uzly a cesty: {len(out):,} míst, {time.time() - t0:.0f} s", flush=True)

    # 2) relace (multipolygony) s klíči míst a názvem -> vnější cesty
    rels, need = [], set()
    fp = osmium.FileProcessor(str(pbf), osmium.osm.RELATION).with_filter(osmium.filter.KeyFilter(*KEYS))
    for o in fp:
        if "name" not in o.tags or o.tags.get("type") not in ("multipolygon", "site") or not kind_of(o.tags):
            continue
        ways = [m.ref for m in o.members if m.type == "w" and m.role in ("outer", "")]
        if ways:
            nm = o.tags.get("name").strip()
            rels.append((nm, kind_of(o.tags), o.tags.get("addr:city", ""), ways, alts(o.tags, nm)))
            need.update(ways)
    # 3) jejich cesty (poloha relace = průměr uzlů vnějších cest)
    wxy = {}
    if need:
        fp = (osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY)
              .with_locations("flex_mem").with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
              .with_filter(osmium.filter.IdFilter(need)))
        for o in fp:
            pts = [(n.lon, n.lat) for n in o.nodes if n.location.valid()]
            if pts:
                wxy[o.id] = pts
    for name, kind, city, ways, alt in rels:
        pts = [p for w in ways for p in wxy.get(w, ())]
        if pts:
            out.append((name, kind, city, sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts), "r", alt, 0))
    print(f"  + relace: {len(rels):,}, celkem {len(out):,} míst, {time.time() - t0:.0f} s", flush=True)
    return out


def build(pbf=C.OSM_PBF, dst=OUT):
    rows = extract(pbf)
    lon = np.array([r[3] for r in rows]); lat = np.array([r[4] for r in rows])
    k = math.cos(math.radians(49.8))
    xy = np.c_[lon * 111320 * k, lat * 110540]   # metry (pro sloučení a nejbližší obec stačí)
    # sloučení duplicit: stejný normalizovaný název a druh do 300 m (přednost relaci a ploše před bodem),
    # nástupiště zastávky do 400 m, úseky ulice do 600 m (řetězově - dlouhá ulice zůstane jednou)
    rad = {"stop": 400, "street": 600}
    order = sorted(range(len(rows)), key=lambda i: "rwn".index(rows[i][5]))
    tree = cKDTree(xy)
    keep = np.ones(len(rows), bool)
    key = [(norm(r[0]), r[1].split("=")[0]) for r in rows]
    for i in order:
        if not keep[i]:
            continue
        stack = [i]
        while stack:
            a = stack.pop()
            for j in tree.query_ball_point(xy[a], rad.get(rows[i][1], 300)):
                if j != i and keep[j] and key[j] == key[i] and "rwn".index(rows[j][5]) >= "rwn".index(rows[i][5]):
                    keep[j] = False
                    if rows[i][1] == "street":
                        stack.append(j)
    idx = np.flatnonzero(keep)
    # obec: addr:city, jinak nejbližší obec / město (u obcí a čtvrtí samotných vyšší celek nepřidávat)
    # obec bez addr:city: nejmenší vzdálenost vztažená k poloměru obce podle počtu obyvatel (10 m x √obyv.,
    # Praha ~11 km, Brno ~6 km, vesnice stovky metrů) - jinak by v Praze vyhrávala nejbližší bývalá vesnice
    towns = [i for i in idx if rows[i][1] in ("place=city", "place=town", "place=village")]
    ttree = cKDTree(xy[towns]) if towns else None
    dflt = {"place=city": 100_000, "place=town": 5_000, "place=village": 300}
    trad = np.array([max(400.0, 10 * math.sqrt(rows[t][7] or dflt[rows[t][1]])) for t in towns])
    big = np.flatnonzero(trad > 3000)   # velká města jsou kandidáty vždy
    cities, city_ix, kinds, kind_ix, ents = [], {}, [], {}, []
    for i in idx:
        name, kind, city, *_ = rows[i]
        if not city and ttree is not None and not kind.startswith("place="):
            d, j = ttree.query(xy[i], k=min(16, len(towns)))
            cand = np.r_[np.atleast_1d(j), big]
            dd = np.hypot(*(xy[[towns[c] for c in cand]] - xy[i]).T) / trad[cand]
            b = int(np.argmin(dd))
            if dd[b] < 3:
                city = rows[towns[cand[b]]][0]
        if city == name:
            city = ""
        if city not in city_ix:
            city_ix[city] = len(cities); cities.append(city)
        if kind not in kind_ix:
            kind_ix[kind] = len(kinds); kinds.append(kind)
        ents.append((name, kind_ix[kind], city_ix[city], int(round(lat[i] * 1e5)), int(round(lon[i] * 1e5)), rows[i][6]))
    # po sloupcích, seřazené podle polohy (Mortonovo pořadí) se souřadnicemi jako rozdíly: gzip -32 %
    # proti řádkům seřazeným podle názvu (~3,3 MB místo 4,9 MB)
    la0, lo0 = min(e[3] for e in ents), min(e[4] for e in ents)

    def morton(e):
        x, y, r = (e[4] - lo0) >> 3, (e[3] - la0) >> 3, 0
        for bit in range(20):
            r |= ((x >> bit) & 1) << (2 * bit) | ((y >> bit) & 1) << (2 * bit + 1)
        return r
    ents.sort(key=morton)
    dla = [e[3] - (ents[j - 1][3] if j else 0) for j, e in enumerate(ents)]
    dlo = [e[4] - (ents[j - 1][4] if j else 0) for j, e in enumerate(ents)]
    kinds_out = [[k, *(LABELS.get(k, ("", 1, ""))[:3])] for k in kinds]
    data = {"v": 2, "kinds": kinds_out, "cities": cities, "name": [e[0] for e in ents], "kind": [e[1] for e in ents],
            "city": [e[2] for e in ents], "dlat": dla, "dlon": dlo, "alt": [e[5] for e in ents]}
    dst.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(dst, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  {len(ents):,} míst (sloučeno {len(rows) - len(ents):,}), {len(kinds)} druhů, {len(cities):,} obcí, "
          f"{dst.stat().st_size / 1e6:.1f} MB -> {dst}", flush=True)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    build()
