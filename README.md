# Izochrony ČR

Výpočet izochron (kam se z bodu dostanete za daný čas) nad otevřenými daty, se zaměřením na
celou ČR. Pěšky, na kole, autem a MHD (jízdní řády PID). **Statická stránka pro GitHub Pages:**
výpočet běží v prohlížeči (Web Worker), server není potřeba. Python (numba) data připraví a
slouží jako referenční implementace, se kterou se výpočet v prohlížeči v testech porovnává.

| Mód   | Data | Model |
|-------|------|-------|
| pěšky | OSM + DMR 5G | 4,8 km/h po rovině, sklon podle Toblerovy funkce (−5 % nejrychleji, +10 % ≈ 3,4 km/h), schody 2,6 km/h, respektuje `access`/`foot` |
| kolo  | OSM + DMR 5G | 12–18 km/h po rovině podle typu cesty a povrchu; do kopce výkonový model (≥ 120 W: +5 % ≈ 8 km/h, +10 % ≈ 4,6 km/h, strměji tlačit 4 km/h), z kopce nejvýš 28 km/h (cesty 18); na chodníku bez povolení se kolo vede, schody se nese; jednosměrky s výjimkou pro cyklisty |
| auto  | OSM | `maxspeed` (nebo výchozí pro třídu silnice) × koeficient provozu (0,60 do 50 km/h, 0,75 do 90, 0,88 nad), +12 s na semafor, jednosměrky, zákazy odbočení (`type=restriction` přes uzel); na dálnici se nelze připojit z boku |
| MHD   | CIS JŘ (celá ČR) + GTFS PID + IDS JMK + OSM | range RAPTOR, každý odjezd v okně (max. 4 přestupy), docházka a odchod po pěší síti, pěší přestupy do 6 min, 60 s rezerva na přestup (u vlaků min. přestupní doba z GTFS), +90 s na nástupiště metra |

U MHD se počítá každý odjezd v 10minutovém okně (10 odjezdů po minutě) a v každém místě se vezme
medián. Izochrona tak nezávisí na tom, jestli zrovna jede spoj. Okno a percentil jsou pevné (panel je
nenabízí); výchozí čas je „teď“ (mimo platnost jízdních řádů týž den v týdnu v platnosti).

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
čas větší než spočítaný. Barvy po pásmech, nebo plynule (jeden horní čas, barva podle
přesného času). Jedna čára na ulici: chodník zakreslený vedle silnice (`footway=sidewalk`, i neoznačená
pěšina `highway=footway` souběžná s ulicí) se v mapě skryje, když vedle něj do 28 m vede pochozí
vozovka; když vozovka pochozí není (chodníky zakreslené zvlášť po obou stranách), oba chodníky se
nahradí jednou čarou v ose ulice s časem rychlejší strany (`declutter.py: sidewalk_midlines`);
přechody u skrytých chodníků se skryjí taky. Výpočet dostupnosti všechno používá dál.

**Auto a kolo v malém měřítku**: mimo okolí výchozího bodu se kreslí hlavní silnice (auto: dálnice,
I. a II. třída), všechny ulice až od zoomu 12 pro výřez mapy (dotáhnou se při přiblížení). Časy jsou
přesné i tak – počítá se nad jádrem sítě (viz níže).

**Směr „z bodu / do bodu“**: „do bodu“ počítá, odkud se do bodu dostanete (u MHD s příjezdem do
zvoleného času, např. kde bydlet, abyste byli v 8:00 v práci). Silniční sítě obráceně po hranách
(obrácené hrany dlaždice si prohlížeč sestaví sám, z jiných dlaždic má tabulku vjezdů), MHD
nad jízdním řádem s obráceným časem (RAPTOR pak počítá nejpozdější odjezd). Totéž pro MHD s autem
(P+R), s kolem (B+R) i kolem ve vlaku: obrácená docházka je odchod od zastávky v obrácené síti
auta/kola (`tests/test_reverse.py`). Směr platí pro celou mapu najednou – všechny výpočty (vrstvy)
i jejich spojení počítají stejným směrem, legenda v mapě ho uvádí („Čas do bodu, příjezd v 8:00“).

**Trasy a navigace** (panel podle Google Map: ikony způsobů s časy, pole Odkud/Kam s prohozením,
„+ Přidat zastávku“, „Odjezd teď / Odjezd v… / Příjezd do…“): klik do mapy je rovnou cíl trasy
(první klik dá výchozí bod; ten se pak přesouvá tažením značky, nebo klikem do jeho pole a do mapy),
cíl jde zadat i souřadnicemi; × u výchozího bodu vyčistí mapu. Auto/kolo/pěšky nejkratší
cesta po ulicích (zkratky jádra se rozbalí dotažením detailu), MHD seznam různých spojů do hodiny
(odjezd–příjezd, délka, linky; i s kolem/autem k zastávce a kolem ve vlaku), klik vybere jiný; v mapě
jsou ostatní spoje šedě s délkou v popisku. „Do bodu“ ukáže spoje s příjezdem nejpozději v zadaný čas
(nejpozdější odjezd první) a mezizastávky se řetězí od cíle pozpátku. Cíl mimo izochronu se hledá
samostatně. Další úseky přes zastávky – auto a kolo přes jádro s dotahováním dlaždic směrem k cíli
(dolní mez jako A*), MHD s odjezdem v čase příjezdu na předchozí bod (do bodu: s příjezdem v čase
odjezdu dalšího úseku). Pod ikonami způsobů jsou časy téže trasy pro ostatní způsoby (samostatné
hledání s nízkou prioritou – každý nový výpočet je předběhne; pěšky do 15 km, kolem do 80 km).
Čas trasy = čas izochrony v cíli, i pro „do bodu“ (`tests/test_routes.py`).

**Plynulé barvy bez časového limitu**: počítá se do štědré meze (auto 5 h, kolo 3 h, pěšky a MHD 2 h),
stupnice barev se přizpůsobí nejdelšímu času ve výřezu mapy.

**Podklad**: jen ortofoto ČÚZK s popisky – názvy obcí a jejich částí, řek (Geonames) a ulic (RÚIAN, od
zoomu 16), bílé s tmavým lemem. ČÚZK popisky jako dlaždice nemá: ArcGIS `export` s vlastním stylem
(`dynamicLayers`: bez čar ulic a značek obcí, obce podle měřítka – krajská města vždy, města od zoomu 9,
obce od 12) vykreslí jeden obrázek na celý výřez (po dlaždicích by se popisky na hranách ořezávaly).

**Bod mimo síť**: do 600 m od sítě se k bodu přičte chůze k nejbližším uzlům; dál (les, voda, auto mimo
silnice, klik mimo ČR) se výchozí bod sám přesune na nejbližší místo sítě a značka tam poskočí. Nejbližší
uzel se hledá v libovolné vzdálenosti: dlaždice podle vzdálenosti obálky, načtou se jen ty, kde může ležet
bližší uzel (obvykle 1–2). Konce tras a docházka autem/kolem k MHD daleko od sítě: chůze k nejbližšímu uzlu.

**Sdílení**: adresa stránky nese celý stav (výpočty, způsoby, body, časy, barvy, jízdní řád, výřez
mapy) a průběžně se aktualizuje; kulatá ikona sdílení vlevo dole ji zkopíruje. Vedle ní ⓘ se zdroji
dat a platností jízdních řádů; vlevo doba výpočtu a kreslení (podrobnosti po najetí myší).

**MHD s kolem nebo autem**: u MHD volba „pěšky / autem P+R / kolo nechat / kolo do vlaku“. Kolo nechat: kolem k libovolné zastávce (+1 min zamknout), dál MHD a pěšky. Autem ke stanicím
metra a vlaku (+3 min zaparkovat). Kolo do vlaku: kolem k nádraží, jen vlaky (kolo s sebou, i přestupy)
a od vlaku dál kolem – odchod se počítá po síti pro kolo. Mapa ukazuje i dosah kolem/autem rovnou.

**Víc výpočtů najednou** („+ Porovnat“, pak záložky A, B, … nahoře): každý výpočet
má vlastní způsob dopravy a výchozí bod, časy a jízdní řád jsou společné. Ukázat místa
dosažitelná **aspoň jedním** (nebo – nejrychlejší čas, např. „30 min autem nebo vlakem“, víc
poboček) nebo **všemi zároveň** (nejpomalejší čas, např. „do 30 min z obou prací“). Na stejné
síti se časy spojují přesně po uzlech; mezi různými sítěmi (auto × pěšky) přes blízké uzly
(40 m, u auta 150 m) a chůzi k nim. Stejný úsek ze dvou výpočtů se kreslí jednou; délka ulic
v legendě se u různých sítí neukazuje (tutéž ulici mají obě).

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
| `<mód>/t<i>.bin.gz?v=<verze>` | `IT02`: souřadnice (int32, EPSG:3857), stupně, cíle hran (rozdíl id), časy (0,1 s), souřadnice cílů mimo dlaždici, bit „nekreslit“ pro souběžné čáry, u auta třída silnice, u chůze úseky osy ulice |
| `car/c<i>.bin.gz?v=<verze>` | `CT01`: jádro dlaždice – uzly jádra, hrany (přímé s třídou / zkratky), souřadnice cílů mimo dlaždici |
| `transit/stops.bin.gz` | `TR03`: napojení zastávek na pěší síť, rezervy na přestup, pěší přestupy, napojení na síť kola a auta (B+R, P+R) |
| `transit/tt-YYYYMMDD.bin.gz` | `TT03`: jízdní řád dne pro RAPTOR – vzory, spoje, jízdní doby úseků a stání; příznak 8 = délky místo ukazatelů, id zastávek u16, začátky spojů jako rozdíly, vše po bajtových rovinách (−45 %: všední den 2,2 → 1,2 MB) |

Formáty zapisuje `izochrony/export.py` a čte `web/worker.js`.

## Jak to funguje

1. **Graf** (`osm_graph.py`, `contract.py`): jeden průchod `.pbf` (pyosmium), hrany = úseky
   cest, váha = sekundy podle profilu (`profiles.py`); největší silně souvislá komponenta.
   Řetězce uzlů stupně 2 se zkontrahují (zvlášť čas tam a zpět – přesné, ověřeno proti
   plnému grafu), nejdelší řetězec 100 m (auto 250 m).
2. **Routing v prohlížeči** (`web/worker.js`): omezený multi-source Dijkstra nad dlaždicemi.
3. **MHD**: jízdní řád dne (včetně nočních spojů předchozího dne po půlnoci; vzor = stejné
   zastávky i pravidla nástupu/výstupu, bez předjíždění) připraví `gtfs.py`. V prohlížeči
   **range RAPTOR** (Delling a kol. 2012): všechny odjezdy okna jedním během od posledního
   k prvnímu – štítky z pozdějšího odjezdu platí i pro dřívější (stačí počkat), takže se
   přepočítá jen to, co se zlepší. Mezi jízdami je nejvýš jeden pěší přestup, a to od
   příjezdu vozidlem (zastávka má proto zvlášť štítek „vozidlem“). Pěší **odchod od zastávek
   pro všechny odjezdy jedním průchodem**: štítek uzlu je vektor časů po odjezdech, chůze
   na čase nezávisí, takže každá složka je obyčejná nejkratší cesta – uzel se rozvine znovu,
   jen když se některá složka zlepší (v průměru 1,4–1,8× na uzel místo K Dijkstrů).
   Předpočítané tabulky „zastávka → okolní ulice“ by k tomu nebyly potřeba a pro celou ČR by
   měly stovky MB.
   `tests/test_rraptor.py` ověřuje, že range RAPTOR dá pro každý odjezd totéž co samostatný
   RAPTOR (náhodné jízdní řády s omezením nástupu/výstupu, předjížděním a přestupy).
4. **Jádro sítě auta** (`core.py`, overlay ve stylu CRP): uzly na hranici dlaždic a silnice do
   II. třídy (15 % uzlů i hran), hrany jádra = přechody hranice + přesné zkratky přes vedlejší ulice
   uvnitř dlaždice; zkratka, kterou nahradí jiná cesta jádrem stejně dlouhá, se vynechá. Prohlížeč
   počítá nad detailem tam, kde je načtený (okolí bodu, dosažené dlaždice ve výřezu od zoomu 12),
   jinde nad jádrem – časy v uzlech jádra jsou přesně jako v plné síti (`tests/test_lod.py`),
   uvnitř dlaždice stačí Dijkstra z jejích hraničních uzlů. Jádro celé ČR má 2,6 MB (detail 12 MB).
5. **Kreslení** (`web/index.html`): vlastní canvas vrstva, úseky dávkově po barvách,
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
| MHD 60 min, 10 odjezdů (každá minuta okna) | ~270–400 ms | do 4,5 MB (jízdní řád dne 1,2 MB, dřív 2,2; zastávky 1,6 MB; zbytek pěší síť) |
| MHD + kolo / auto (P+R) 60 min | ~480 / ~360 ms | +2–8 MB |
| spojení dvou výpočtů (auto 60 min × MHD 60 min, 400 tis. uzlů) | ~250 ms (nebo) / ~165 ms (zároveň) | |

Co k tomu přispívá:

- **Načítání ve vlnách** (`worker.js: frontierTiles`): u auta se nejdřív načte okolí při
  ~58 km/h a pak jen dlaždice, kam se z hranice načtené oblasti dá ještě stihnout dojet
  (dolní mez času = čas na hranici + vzdálenost / vmax). Výsledek je přesný – opakuje se,
  dokud mez nic nepřidá. Okolí se mezitím vykreslí jako průběžný výsledek.
- **Trvalá mezipaměť** (`sw.js`): datové soubory mají v URL verzi sestavení, service worker je
  vrací bez sítě; při nové verzi staré smaže.
- **Předčtení**: výběr MHD na pozadí načte jízdní řád dne, zastávky a index pěší sítě.
- **MHD**: range RAPTOR a pěší odchod pro všechny odjezdy jedním průchodem (viz výše) –
  10 odjezdů stojí ~1,3× co jeden.
- **Výpočty jeden po druhém** ve workeru (sdílejí pole časů po sítích); novější dotaz téže
  vrstvy starší přeskočí. Spojování výpočtů („nebo / zároveň“) běží taky ve workeru.
- **Menší dlaždice**: souřadnice jako rozdíly v Z-pořadí a čísla po bajtových rovinách
  (gzip pak -11 až -12 %).
- **MHD ve vlnách**: odchod od zastávek nejdřív načte okolí při rovinné rychlosti, pak jen dlaždice,
  kam se z hranice ještě dá dojít (přesné). Rozdělení odjezdů mezi pomocné workery bylo změřeno
  bez zrychlení (každý musí projít celé okolí), proto se nepoužívá.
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
  heuristika. Zákazy odbočení přes cestu (~1 200 v ČR) se zatím vynechávají.
- Stanice metra jako paušál 90 s; GTFS `pathways` PID nemají u většiny stanic časy.
- Polohy zastávek celostátních jízdních řádů nejsou oficiální (CIS JŘ je nepublikuje):
  86 % autobusových a MHD zastávek je z komunitního převodu JrUtil (data.jr.ggu.cz), vlakové
  stanice z OSM (kód SR70), zbytek odhadem; ~5 % zastávek polohu nemá a spoje je vynechají.
  Poloha podle názvu může patřit stejnojmenné obci jinde – proto se každý spoj kontroluje: kdyby
  na úseku „letěl“ (> 150 km/h na > 3 km), zůstane nejdelší věrohodná posloupnost jeho zastávek
  a ostatní se hledají stejným názvem u sousedů ve spoji (~11 tis. zastavení), jinak je spoj
  vynechá (~9 tis.).
- Stanoviště (nástupiště) autobusových zastávek mimo PID v datech nejsou – zastávka = název.
- Počet obyvatel v dosahu: napojit síť obyvatel (GEOSTAT 2021, 1 km).
- Export ploch (GeoJSON) je jen v Python části (`izochrony/polygons.py`), ne na stránce.

Data: © přispěvatelé OpenStreetMap (ODbL), jízdní řády © ROPID / PID a KORDIS JMK (otevřená data) a
Ministerstvo dopravy – CIS JŘ (ftp.cisjr.cz), výškopis © ČÚZK (DMR 5G),
podklad (ortofoto) a popisky © ČÚZK (Geonames, RÚIAN).
