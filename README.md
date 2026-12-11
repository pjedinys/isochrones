# Izochrony ČR

Výpočet izochron (kam se z bodu dostanete za daný čas) nad otevřenými daty, se zaměřením na
celou ČR. Pěšky, na kole, autem a MHD (jízdní řády PID). **Statická stránka pro GitHub Pages:**
výpočet běží v prohlížeči (Web Worker), server není potřeba. Python (numba) data připraví a
slouží jako referenční implementace, se kterou se výpočet v prohlížeči v testech porovnává.

| Mód   | Data | Model |
|-------|------|-------|
| pěšky | OSM + DMR 5G | 4,8 km/h po rovině, sklon podle Toblerovy funkce (−5 % nejrychleji, +10 % ≈ 3,4 km/h), schody 2,6 km/h, respektuje `access`/`foot` |
| kolo  | OSM + DMR 5G | 12–18 km/h po rovině podle typu cesty a povrchu; do kopce výkonový model (≥ 120 W: +5 % ≈ 8 km/h, +10 % ≈ 4,6 km/h, strměji tlačit 4 km/h), z kopce nejvýš 28 km/h (cesty 18); na chodníku bez povolení se kolo vede, schody se nese; jednosměrky s výjimkou pro cyklisty |
| auto  | OSM | `maxspeed` (nebo výchozí pro třídu silnice) × koeficient provozu (0,60 do 50 km/h, 0,75 do 90, 0,88 nad), +12 s na semafor, jednosměrky; na dálnici se nelze připojit z boku |
| MHD   | CIS JŘ (celá ČR) + GTFS PID + OSM | RAPTOR (max. 4 přestupy), docházka a odchod po pěší síti, pěší přestupy do 6 min, 60 s rezerva na přestup (u vlaků min. přestupní doba z GTFS), +90 s na nástupiště metra |

U MHD se výpočet spustí pro několik odjezdů v okně (výchozí 5 odjezdů během 10 minut) a
v každém místě se vezme zvolený percentil (medián). Izochrona tak nezávisí na tom, jestli
zrovna jede spoj.

## Instalace a spuštění

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m izochrony download        # OSM ČR (~950 MB, Geofabrik) + GTFS PID (~60 MB)
.venv\Scripts\python -m izochrony gtfs            # předzpracování jízdních řádů (~10 s)
.venv\Scripts\python -m izochrony build           # grafy chůze/kolo/auto pro celou ČR (~8 min)
.venv\Scripts\python -m izochrony export          # statická stránka do site/ (~2 min, ~115 MB)
.venv\Scripts\python serve.py --port 8000         # site/ na http://127.0.0.1:8000 (jako Pages)
```

Před `build` stáhněte výškopis: `python -m izochrony.dem` (ČÚZK DMR 5G, 10 m, ~250 bloků,
jednorázově; bez něj se chůze a kolo staví bez sklonu). Mosty a tunely mají rovnoměrný
sklon mezi koncovými body, výšky se podél cesty vyhlazují v okně ±10 m.

`build` staví každý mód v samostatném procesu (celá ČR: chůze 12,6 mil. uzlů před kontrakcí,
jinak by se nevešla do paměti). Po úpravě jen `web/` stačí `export --app-only`.

Mapa kreslí **dosažené úseky ulic obarvené podle času** (u MHD ulice, kam se dojde od
zastávek). Změna časových hranic jen přebarví mapu; výpočet se opakuje, až když je nejdelší
čas větší než spočítaný.

## GitHub Pages

Workflow `.github/workflows/pages.yml` běží denně (jízdní řády PID platí jen ~2 týdny
dopředu), při pushi do `main` a ručně. Grafy z OSM staví jednou týdně (nebo po změně kódu
grafu) a mezi běhy je drží v cache; pak stáhne GTFS, vyexportuje `site/`, ověří shodu výpočtu
v prohlížeči s Pythonem a nasadí. V nastavení repozitáře je potřeba
*Settings → Pages → Source: GitHub Actions*.

## Jízdní řády pro celou ČR

Oficiální data Ministerstva dopravy (CIS JŘ, ftp.cisjr.cz): autobusy a městská doprava v NeTEx,
vlaky z NeTEx a ze zpráv CZPTT SŽ (kmen nového jízdního řádu, změny, odřeknutí). Do GTFS je převádí
`python -m izochrony.cisjr` (`data/raw/CISJR_GTFS.zip`, první běh stáhne ~660 MB, další jen změny)
a `python -m izochrony gtfs` je sloučí s PID bez duplicit: linky integrované do PID (kód systému
30001) bere z PID, vlaky z CIS JŘ. Platnost = průnik obou (PID ~2 týdny dopředu), proto workflow
běží denně. Bez celostátních dat se použije jen PID.

## Data stránky (`site/data`)

Graf každého módu je rozdělený na dlaždice = listy kvadrantového stromu nad globálním
Z-pořadím uzlů (husté město = malé dlaždice, venkov velké; max. 16 000 uzlů). Uzly dlaždice
tvoří souvislý rozsah id, hrana míří na globální id. Prohlížeč stáhne jen dlaždice do
vzdálenosti `čas × vmax` (u MHD i kolem dosažených zastávek) a drží je v paměti.

| Soubor | Obsah |
|---|---|
| `meta.json` | módy, parametry, dny s jízdními řády |
| `<mód>/index.json` | dlaždice `[první uzel, počet, x0, y0, x1, y1]`, `vmax` (m/s) |
| `<mód>/t<i>.bin.gz?v=<verze>` | `IT01`: souřadnice (int32, EPSG:3857), stupně, cíle hran (rozdíl id), časy (0,1 s), souřadnice cílů mimo dlaždici |
| `transit/stops.bin.gz` | `TR02`: napojení zastávek na pěší síť, rezervy na přestup, pěší přestupy |
| `transit/tt-YYYYMMDD.bin.gz` | `TT03`: jízdní řád dne pro RAPTOR (vzory, spoje, časy od začátku spoje) |

Formáty zapisuje `izochrony/export.py` a čte `web/worker.js`.

## Jak to funguje

1. **Graf** (`osm_graph.py`, `contract.py`): jeden průchod `.pbf` (pyosmium), hrany = úseky
   cest, váha = sekundy podle profilu (`profiles.py`); největší silně souvislá komponenta.
   Řetězce uzlů stupně 2 se zkontrahují (zvlášť čas tam a zpět – přesné, ověřeno proti
   plnému grafu), nejdelší řetězec 100 m (auto 250 m).
2. **Routing v prohlížeči** (`web/worker.js`): omezený multi-source Dijkstra nad dlaždicemi.
3. **MHD**: jízdní řád dne (včetně nočních spojů předchozího dne po půlnoci, vzory bez
   předjíždění) připraví `gtfs.py`; v prohlížeči RAPTOR a pěší odchod od zastávek, vzorky
   odjezdů paralelně v pomocných workerech.
4. **Kreslení** (`web/index.html`): vlastní canvas vrstva, úseky dávkově po barvách,
   částečně dosažené úseky uříznuté přesně na limitu.

Python verze téhož (`graph.py`, `raptor.py`, `transit.py`, `isochrone.py`) je reference;
`tests/test_js_engine.py` spustí `worker.js` v Node nad exportem a porovná výsledky
(rozdíl ≤ 0,05 min v kontrolních bodech, ≤ 0,1 % dosažených uzlů).

## Rychlost

Výpočet s daty už v paměti (Staroměstské nám.) a objem dat při prvním dotazu v oblasti:

| | výpočet | stažení při prvním dotazu |
|---|---:|---:|
| pěšky 30 min | 5–13 ms (při tažení značky ~11 ms) | 0,3–0,7 MB |
| kolo 30 min | 30 ms | 2,4 MB |
| auto 30 min | ~20 ms | 1,5 MB |
| auto 60 min, Brno | ~40 ms | 2,5 MB |
| auto 2 h (celá ČR) | ~180 ms | 8,1 MB |
| MHD 60 min, 5 odjezdů | ~200 ms | 1,8–4,7 MB |

Co k tomu přispívá:

- **Načítání ve vlnách** (`worker.js: frontierTiles`): u auta se nejdřív načte okolí při
  ~58 km/h a pak jen dlaždice, kam se z hranice načtené oblasti dá ještě stihnout dojet
  (dolní mez času = čas na hranici + vzdálenost / vmax). Výsledek je přesný – opakuje se,
  dokud mez nic nepřidá. Okolí se mezitím vykreslí jako průběžný výsledek.
- **Trvalá mezipaměť** (`sw.js`): datové soubory mají v URL verzi sestavení, service worker je
  vrací bez sítě; při nové verzi staré smaže.
- **Předčtení**: výběr MHD na pozadí načte jízdní řád dne a nastartuje pomocné workery.
- **Živé tažení**: posun značky přepočítává průběžně (vždy jen nejnovější poloha).

## Kontrolní časy (Staroměstské nám., pondělí 8:00)

| Cíl | pěšky | kolo | auto | MHD (medián) |
|---|---:|---:|---:|---:|
| Muzeum | 16 | 8 | 8 | 13 |
| Hlavní nádraží | 17 | 9 | 7 | 17 (pěšky je rychlejší) |
| Letiště | – | 55 | 34 | 41 |
| Zličín | – | 44 | 26 | 36 |
| Černý Most | – | 47 | 27 | 34 |

## Omezení a další kroky

- Auto bez reálné dopravy (otevřená data o rychlostech v ČR nejsou); koeficienty jsou
  heuristika. Bez odbočovacích zákazů.
- Stanice metra jako paušál 90 s; GTFS `pathways` PID nemají u většiny stanic časy.
- Polohy zastávek celostátních jízdních řádů nejsou oficiální (CIS JŘ je nepublikuje):
  86 % autobusových a MHD zastávek je z komunitního převodu JrUtil (data.jr.ggu.cz), vlakové
  stanice z OSM (kód SR70), zbytek odhadem; ~5 % zastávek polohu nemá a spoje je vynechají.
- Stanoviště (nástupiště) autobusových zastávek mimo PID v datech nejsou – zastávka = název.
- Počet obyvatel v dosahu: napojit síť obyvatel (GEOSTAT 2021, 1 km).
- Export ploch (GeoJSON) je jen v Python části (`izochrony/polygons.py`), ne na stránce.

Data: © přispěvatelé OpenStreetMap (ODbL), jízdní řády © ROPID / PID (otevřená data) a
Ministerstvo dopravy – CIS JŘ (ftp.cisjr.cz), výškopis © ČÚZK (DMR 5G),
podkladové mapy © OpenStreetMap, © ČÚZK.
