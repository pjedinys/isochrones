# Izochrony - engine: dokumentace

Obsah: [Architektura](#architektura) | [API](#api) | [Dotaz](#dotaz) *
[Výsledek izochrony](#výsledek-izochrony) | [Trasa](#trasa) | [Spojení výpočtů](#spojení-výpočtů) *
[Modely rychlosti](#modely-rychlosti) | [Algoritmy](#algoritmy) | [Formáty dat](#formáty-dat) *
[Výkon](#výkon) | [Testy](#testy) | [Omezení](#omezení)

## Architektura

```
OSM, DMR 5G, CIS JŘ, PID, IDS JMK
        |  python -m izochrony ...        (izochrony/: stavba grafů, jízdní řády, export)
        v
 data/  meta.json, dlaždice sítí, zastávky, jízdní řády po dnech   (statické soubory)
        |  fetch, jen dlaždice v dosahu
        v
 engine/engine.js   výpočty (ES modul)          -- Node: import přímo
 engine/worker.js   engine ve Web Workeru        -- prohlížeč: new Worker(..., {type: "module"})
 engine/client.js   API pro hlavní vlákno         -- aplikace: new IsochroneEngine()
        v
 aplikace (web/index.html: mapa, panel)
```

- Engine je **stavový v rámci jedné instance modulu**: drží načtené dlaždice a jízdní řády a pole
  časů pro každou síť. Dvě různé sady dat znamenají dva workery (nebo dva procesy).
- Výpočty `compute` a `route` jdou **za sebou** ve frontě, protože sdílejí pole časů. Souběžná volání
  jsou bezpečná, jen se řadí. `combine` a `prefetch` frontu neblokují.
- Data se stahují **jen tam, kam se lze dostat**: dlaždice do vzdálenosti `čas x vmax`, u auta ve
  vlnách podle přesné dolní meze (viz [Výkon](#výkon)). Načtené dlaždice zůstávají v paměti.
- Python v `izochrony/` je zároveň **referenční implementace** (`graph.py`, `raptor.py`,
  `transit.py`, `isochrone.py`), se kterou testy engine porovnávají.

## API

### engine.js (ES modul)

```js
import * as engine from "./engine/engine.js";
```

| Funkce | Popis |
|---|---|
| `configure({ data, fetch })` | Zdroj dat, zavolat před prvním výpočtem. `data` je adresa složky s `meta.json` (výchozí `"data/"` vůči dokumentu nebo workeru). `fetch` je vlastní funkce `(url, init) => Response`, např. pro čtení z disku v Node, jiné úložiště nebo hlavičky. |
| `loadMeta() -> Promise<Meta>` | Obsah `meta.json`: módy (`modes`), parametry (`params`), dny s jízdními řády (`transit.dates`, `from`, `to`), verze (`built`). |
| `compute(query, opts) -> Promise<IsochroneResult>` | Izochrona, viz [Dotaz](#dotaz) a [Výsledek](#výsledek-izochrony). `opts`: `onProgress(text)` hlásí průběh, `onPartial(result)` předává průběžné výsledky, dokud se stahují data (viz [Výkon](#výkon)), `skipIf()` se zavolá, až výpočet přijde ve frontě na řadu. Když vrátí `true`, výpočet se neprovede a Promise skončí chybou `Superseded`. |
| `route(query, target, opts) -> Promise<RouteResult>` | Trasa z bodu dotazu do `target = [lat, lon]`. S `query.arrive` jde trasa z `target` do bodu dotazu s příjezdem v `query.depS`. Viz [Trasa](#trasa). `opts`: `onProgress`, `skipIf`. |
| `combine(results, op) -> Promise<IsochroneResult>` | Spojení výsledků `compute`: `"any"` = místa dosažitelná aspoň jedním (nejrychlejší čas), `"all"` = všemi zároveň (nejpomalejší čas). |
| `prefetch(what, date) -> Promise` | Načte data dopředu. `"transit"` znamená zastávky, jízdní řád dne a index pěší sítě, `"walk"`, `"bike"` nebo `"car"` index sítě. |
| `warmup(query, {skipIf}) -> Promise` | Zahřátí: malý výpočet (nanejvýš 10 min) na pozadí, výsledek se zahodí. Kód se zkompiluje a pole se alokují dřív, než přijde skutečný dotaz (první 2-3 výpočty MHD pak o 50-90 ms rychlejší). Bod volte tam, kde se nejspíš bude počítat: načte i data okolí. |
| `transferables(result)` | Pole výsledku pro `postMessage(..., transfer)`: předají se bez kopírování. |
| `toMerc(lon, lat) -> [x, y]` | WGS84 -> EPSG:3857 (metry). |
| `Superseded` | Třída chyby pro výpočet přeskočený přes `skipIf`. |
| `internals` | Vnitřní funkce pro testy (`getMode`, `dijkstra`, ...). Nejsou stabilní API. |

Chyby jsou běžné `Error` s českou zprávou, např. pro neznámý mód nebo datum mimo platnost jízdních
řádů. Bod daleko od sítě chybu nevyhodí: zůstává, kde je, a k času se přičte chůze k síti, viz `meta.entry`.
Když se data na serveru mezitím přestavěla (nové sestavení má jinak očíslované uzly), skončí první volání,
které něco stahovalo, chybou `DataChanged` (`message` je `"data-changed"`). Data v paměti se zahodí a další
volání je načte znovu, stačí ho zopakovat. Po chybě uprostřed výpočtu engine vrátí pomocná pole sítí
do výchozího stavu, další výpočet tak nepřevezme zbytky.

### client.js (hlavní vlákno)

```js
import { IsochroneEngine, isSuperseded } from "./engine/client.js";
const engine = new IsochroneEngine({ worker, data, workers });   // vše volitelné
```

| Metoda | Popis |
|---|---|
| `new IsochroneEngine({ worker, data, workers = 1 })` | Spustí `engine/worker.js` jako modulový Web Worker. `worker` je jeho adresa (výchozí: vedle `client.js`), `data` adresa dat (výchozí: `../data/` vůči `worker.js`). `workers`: nejvýš kolik workerů. Každý nový kanál dostane vlastní (spouští se, až je potřeba), takže různé výpočty běží souběžně. Každý worker drží vlastní data v paměti. |
| `meta()` | `loadMeta()` ve workeru. |
| `compute(query, { channel, low, onProgress, onPartial })` | Izochrona. **`channel`**: novější dotaz téhož kanálu přeskočí starší, který ještě nezačal (Promise starého skončí chybou `"superseded"`). Hodí se na tažení značky: jeden kanál na jeden výpočet nebo vrstvu. **`low`**: nízká priorita. Dotaz se přeskočí, kdykoli mezitím přijde jakýkoli dotaz bez `low`. |
| `route(query, target, { channel = "route", low, near, onProgress })` | Trasa. `near` je kanál výpočtu, u jehož workeru se má trasa počítat (má načtené okolí). |
| `combine(results, op)` | Spojení (výsledky se do workeru kopírují, stránce zůstanou). |
| `prefetch(what, date)` | Načtení dopředu. |
| `warmup(query)` | Zahřátí spuštěných workerů (nízká priorita: přeskočí ho jakýkoli dotaz, který přijde dřív). |
| `terminate()` | Ukončí worker. Nevyřízené dotazy skončí chybou. |
| `onDataChanged` | Funkce, kterou klient zavolá, když worker ohlásí nové sestavení dat (`data-changed`). Aplikace stránku načte znovu. |
| `isSuperseded(error)` | Rozliší přeskočený dotaz od skutečné chyby. |

Výsledky z workeru přicházejí přes `postMessage` s předáním polí (`transfer`), takže bez kopírování.

### worker.js (protokol zpráv)

Pro vlastního klienta, třeba v jiném frameworku. Každá zpráva nese `id`.

| Zpráva -> worker | Odpověď |
|---|---|
| `{ cmd: "configure", data }` | - |
| `{ cmd: "meta", id }` | `{ id, result: Meta }` |
| `{ cmd: "compute", id, q, channel, low, partial }` | `{ id, progress }`*, `{ id, partial }`* (jen s `partial: true`), pak `{ id, result }` |
| `{ cmd: "route", id, q, target, channel, low }` | `{ id, progress }`*, `{ id, result }` |
| `{ cmd: "combine", id, results, op }` | `{ id, result }` |
| `{ cmd: "prefetch", id, what, date }` | `{ id, result: true }` |
| `{ cmd: "warmup", id, q }` | `{ id, result: true }` (nebo `error: "superseded"`) |
| chyba | `{ id, error }` (text; `"superseded"` = přeskočeno) |

## Dotaz

Společný pro `compute` i `route`.

| Pole | Typ | Výchozí | Popis |
|---|---|---|---|
| `lat`, `lon` | číslo | - | Bod (WGS84). U `arrive` je to cíl, do kterého se jede. |
| `mode` | `"walk" \| "bike" \| "car" \| "transit"` | - | Způsob dopravy (dostupné módy jsou v `meta.modes`, MHD když je `meta.transit`). |
| `minutes` | číslo | 30 | Časová mez. Výsledek obsahuje vše do ní, úseky přes mez jen zčásti. Čas uzlu je `uint16` v sekundách, takže nejvýš ~18 h. Rozumné meze jsou auto 5 h, kolo 3 h, pěšky a MHD 2 h. |
| `arrive` | bool | `false` | "Do bodu": časy z každého místa **do** bodu. U MHD s příjezdem nejpozději v `depS`. |
| `view` | objekt \| `"all"` \| `null` | `null` | Úroveň detailu u auta a kola. Mimo okolí bodu se počítá nad **jádrem sítě** (hlavní silnice + přesné zkratky). Časy jsou stejné, ale vedlejší ulice ve výsledku nejsou. `{x0, y0, x1, y1, z}` (EPSG:3857 a zoom) dotáhne detail pro tento výřez od zoomu `meta.modes[m].core.detail_zoom`, `"all"` detail všude (víc dat, pomalejší). |
| `probes` | `[[lat, lon], ...]` | - | Kontrolní body. `meta.probes` pak obsahuje čas do nich v minutách (`Infinity` = nedosaženo). |
| **MHD** | | | |
| `date` | `"YYYY-MM-DD"` | první den dat | Den jízdního řádu (jeden z `meta.transit.dates`). |
| `depS` | sekundy od půlnoci | 28 800 (8:00) | Začátek okna odjezdů. U `arrive` je to čas příjezdu. Noční spoje po půlnoci mají časy přes 86 400. |
| `windowS` | sekundy | 600 | Okno odjezdů. Počítá se každá minuta okna (nejvýš 30 odjezdů, delší okno řidčeji). |
| `percentile` | 1-100 | 50 | Který čas z odjezdů okna: 50 = medián, 100 = nejhorší, 1 = nejlepší. |
| `access` | `"walk" \| "car" \| "bike" \| "bike_train"` | `"walk"` | Na zastávku: pěšky - autem ke stanicím metra a vlaku (P+R, +3 min parkování) - kolem k libovolné zastávce (B+R, +1 min zamknout) - s kolem ve vlaku (kolem k nádraží, jen vlaky, od vlaku kolem). U auta a kola obsahuje výsledek i jízdu vozidlem rovnou. |
| `rounds` | číslo | 5 | Nejvýš jízd (5 = 4 přestupy). |
| **Trasa** | | | |
| `nav` | bool | `false` | Samostatný úsek bez vazby na izochronu (navigace přes zastávky). Hledá se do meze 4 h (MHD, pěšky), 6 h (kolo), 8 h (auto) s dotahováním dlaždic směrem k cíli. |
| `from` | `[lat, lon]` | `[lat, lon]` | Začátek úseku navigace. |

Bez `nav` se trasa hledá v dlaždicích načtených izochronou se stejným dotazem (proto je rychlá).
Když cíl v `minutes` dosažitelný není, hledá se samostatně.

## Výsledek izochrony

```js
{
  origin: [x, y],            // EPSG:3857, metry - výchozí bod (po případném přichycení k síti)
  budget: 1800,              // mez v sekundách
  a: { nx, ny, nt, ea, eb, ew, eh, ec },
  parts: [{ net: "car", nodes: 5120 }, { net: "walk", nodes: 30211 }],
  meta: { ... },
}
```

| Pole | Typ | Význam |
|---|---|---|
| `a.nx`, `a.ny` | `Float32Array` | Souřadnice uzlu vůči `origin` (metry EPSG:3857). Absolutně `origin[0] + nx[i]`. |
| `a.nt` | `Uint16Array` | Čas uzlu v sekundách, zaokrouhlený nahoru. `65535` = konec částečně dosaženého úseku. |
| `a.ea`, `a.eb` | `Uint32Array` | Úsek `e` vede z uzlu `ea[e]` do `eb[e]`, vždy od dřív dosaženého konce. Každý úsek ulice je ve výsledku jednou. |
| `a.ew` | `Uint16Array` | Čas průjezdu úsekem (s). Podle něj se uřízne částečně dosažený úsek: podíl `(T - nt[a]) / ew` (když `nt[b] = 65535`), jinak `(T - nt[a]) / (nt[b] - nt[a])`. |
| `a.eh` | `Uint8Array` | 1 = **nekreslit**: chodník souběžný s vozovkou (je tam osa ulice) nebo úsek, který už je v jiném výpočtu (`combine`). Pro výpočty (délky ulic apod.) se taky vynechává. |
| `a.ec` | `Uint8Array` | 1 = hlavní silnice (dálnice, I. a II. třída u auta, do III. třídy u kola). V malém měřítku kreslit jen ty, pokud je `meta.lod`. |
| `parts` | pole | Pořadí sítí v uzlech: prvních `parts[0].nodes` uzlů patří síti `parts[0].net` atd. U MHD s autem nebo kolem je první část jízda vozidlem, druhá pěší síť. |

Kreslení (pásma po `T` sekundách, plný příklad je ve [README](README.md#výsledek-izochrony-v-kostce)):

```js
for (let e = 0; e < ea.length; e++) {
  if (eh[e] || (lodActive && !ec[e])) continue;
  const i = ea[e], j = eb[e]; if (nt[i] > T) continue;
  let f = 1;
  if (nt[j] > T) f = nt[j] === 65535 ? Math.min(1, (T - nt[i]) / ew[e]) : (T - nt[i]) / (nt[j] - nt[i]);
  line(nx[i], ny[i], nx[i] + (nx[j] - nx[i]) * f, ny[i] + (ny[j] - ny[i]) * f, Math.min(nt[j], T));
}
```

**`meta`** - údaje o výpočtu:

| Pole | Význam |
|---|---|
| `mode`, `origin` (`[lon, lat]`), `minutes`, `arrive`, `access` | Parametry dotazu. |
| `entry`, `entry_m`, `entry_s` | `[lat, lon]` nejbližšího uzlu sítě, vzdálenost k němu v metrech a čas chůze k němu v sekundách. Bod se nikdy nepřesouvá: k času se přičte chůze rovně k síti (`walk_kmh`, vzdálenost x `offnet_detour`), do 600 m k až 4 nejbližším uzlům, dál (les, voda, auto mimo silnice, mimo ČR) k nejbližšímu v libovolné vzdálenosti. Aplikace k němu kreslí čárkovanou čáru obarvenou podle času po délce (0 u bodu, `entry_s` u sítě). |
| `lod` | `{ z, coarse }`: mimo okolí bodu jen hlavní silnice. Celá síť ve výřezu se načte od zoomu `z` (dotazem s `view`). |
| `clipped` | Dosah naráží na okraj dat (státní hranice). |
| `partial` | Průběžný výsledek z `onPartial` (časy u okraje načtené oblasti mohou být vyšší než konečné). |
| `probes` | Časy do kontrolních bodů (min). |
| `ms_total`, `ms_load`, `ms_compute`, `ms_routing`, `ms_build` | Čas celkem, čekání na data, výpočet, z toho hledání a sestavení výsledku. |
| `kb_loaded`, `tiles_loaded` | Stažená data za tento výpočet. |
| `draw_only_nodes` | Počet uzlů na konci `nx`/`nt`, které jsou jen ke kreslení (osy ulic místo dvou chodníků). Nejsou to uzly sítě. |
| **MHD:** `departures` (`["08:00", ...]`), `n_departures`, `step_min` | Odjezdy okna. U `arrive` jsou to příjezdy. |
| `access_stops`, `stops_reached` | Zastávky v docházce a zastávky dosažené do meze. |
| `access_stops_vehicle`, `access_error` | U P+R/B+R: zastávky dosažené vozidlem, případně proč se vozidlo nepoužilo. |
| `ms_raptor`, `ms_egress`, `egress_waves` | Rozpad času MHD: RAPTOR a pěší odchod od zastávek. |

## Trasa

**Auto, kolo, pěšky** (`kind: "road"`):

```js
{ kind: "road", total: 1735, legs: [{ mode: "car", dur: 1735, dist: 21400, line: [[x, y], ...] }] }
```

**MHD** (`kind: "transit"`): až 5 různých spojů do hodiny od `depS` (u `arrive` končících nejpozději
v `depS`, nejpozdější odjezd první). `legs`, `depart`, `arrive` a `total` patří vybrané variantě
(`selected`, první).

```js
{
  kind: "transit", selected: 0, depart: 29040, arrive: 31020, total: 1980,
  options: [{ depart, arrive, total, legs }, ...],
  legs: [
    { mode: "walk", dur: 240, t0: 29040, to: "Můstek", line },                    // k první zastávce
    { route: { name: "B", type: 1, color: "F8B322" }, from: "Můstek", to: "Zličín",
      stops: 12, t0: 29400, t1: 30660, dur: 1260, line },                          // jízda
    { mode: "walk", dur: 360, t0: 30660, to: "cíl", line },                        // od poslední zastávky
  ],
}
```

- Časy jsou v sekundách od půlnoci dne jízdního řádu. `route.type` je GTFS `route_type`
  (0 tram, 1 metro, 2 vlak, 3 bus, 11 trolejbus ...), `route.color` je hex bez `#` (může být prázdné).
- Přestup mezi jízdami je úsek `{ mode: "walk", dur, to, line }` (pěšky mezi zastávkami, i 0 m).
- `mode` u docházky a odchodu může být `"car"` nebo `"bike"` (P+R, B+R, kolo ve vlaku). Když je
  rovnou pěšky, kolem nebo autem stejně rychle, má varianta jediný úsek bez jízdy.
- `line` je seznam bodů `[x, y]` v EPSG:3857. Jízdy vedou po tvarech úseků mezi zastávkami (vlak, tramvaj
  a metro po kolejích, autobus a trolejbus po silnicích, `transit/shapes/`), kde tvar chybí, rovně.

**Navigace přes víc bodů**: první úsek dotazem bez `nav`, další s `nav: true, from: předchozí bod`.
U MHD je `depS` příjezd na předchozí bod. Pro "do bodu" se řetězí pozpátku: `arrive: true`
a `depS` = odjezd následujícího úseku.

## Spojení výpočtů

`combine(results, "any" | "all")` vrátí výsledek stejného tvaru. `meta.combined = true`,
`meta.layers` obsahuje meta jednotlivých výpočtů, `meta.mixed` říká, jestli jsou výsledky z různých
sítí. Na stejné síti se časy spojují přesně po uzlech. Mezi různými sítěmi (auto x pěšky) se čas
výpočtu přenese na blízké uzly druhé sítě (40 m, u auta 150 m) s chůzí k nim a odtud pokračuje pěšky
po úsecích pěší sítě a sítě kola ze všech výsledků (po silnicích pro auta se nechodí). Auto tak dosáhne
i do vedlejších ulic, ne jen 40 m od silnice, a "aspoň jednoho" je jedna mapa místo dvou přes sebe.
"Všech najednou" počítá totéž pro každý výpočet zvlášť a bere největší čas. Úsek, který je ve dvou
výpočtech na stejné síti, má podruhé `eh = 1`.

Postup: uzly všech výsledků se radixem seřadí podle (síť, x, y) a stejná místa tvoří skupiny
(nejmenší čas každého výpočtu ve skupině = přesná shoda). Blízké uzly jiné sítě hledá hustá mřížka
s buňkou >= R, v buňce seřazené podle času: hledání skončí u prvního uzlu, který ani s dolní mezí
chůze do buňky nemůže zlepšit. Duplicitní úseky se poznají podle dvojice skupin konců (také radix).
Proti hashovacím tabulkám (~50 MB náhodných přístupů) 1,5-2x rychlejší, výsledek stejný.

## Modely rychlosti

| Mód | Data | Model |
|---|---|---|
| pěšky | OSM + DMR 5G | 4,8 km/h po rovině, sklon podle Toblerovy funkce (-5 % nejrychleji, +10 % ~ 3,4 km/h), schody 2,6 km/h, respektuje `access`/`foot` |
| kolo | OSM + DMR 5G | 12-18 km/h po rovině podle typu cesty a povrchu - do kopce výkonový model (>= 120 W: +5 % ~ 8 km/h, +10 % ~ 4,6 km/h, strměji tlačit 4 km/h), z kopce nejvýš 28 km/h (cesty 18) - na chodníku bez povolení se kolo vede, schody se nese - jednosměrky s výjimkou pro cyklisty |
| auto | OSM | `maxspeed` (nebo výchozí pro třídu silnice) x koeficient provozu (0,60 do 50 km/h, 0,75 do 90, 0,88 nad), +12 s na semafor, jednosměrky, zákazy odbočení (`type=restriction` přes uzel) - na dálnici se nelze připojit z boku |
| MHD | CIS JŘ (celá ČR) + GTFS PID + IDS JMK | range RAPTOR, max. 4 přestupy, docházka a odchod po pěší síti, pěší přestupy do 6 min, 60 s rezerva na přestup (u vlaků min. přestupní doba z GTFS), +90 s na nástupiště metra |

Mimo síť se chodí rovně, 4,8 km/h x 1,3 (objížďka). Výšky z DMR 5G (10 m) se podél cesty vyhlazují
v okně +-10 m, mosty a tunely mají rovnoměrný sklon mezi koncovými body. Ve výsledku je jedna čára na
ulici: chodník souběžný s pochozí vozovkou do 28 m má `eh = 1`. Když vozovka pochozí není (chodníky
po obou stranách zvlášť), nahradí oba chodníky osa ulice s časem rychlejší strany (`declutter.py`).

## Algoritmy

1. **Graf** (`izochrony/osm_graph.py`, `contract.py`): jeden průchod `.pbf`, hrany jsou úseky cest,
   váha je v sekundách podle profilu (`profiles.py`), bere se největší silně souvislá komponenta.
   Řetězce uzlů stupně 2 se zkontrahují (zvlášť čas tam a zpět, přesně), nejdelší řetězec je 100 m
   (auto 250 m). Zákazy odbočení se řeší rozdělením uzlu (`turns.py`). Třída silnice je v bitech
   příznaku hrany.
2. **Dlaždice**: listy kvadrantového stromu nad globálním Z-pořadím uzlů (max. 16 000 uzlů, husté
   město = malé dlaždice). Uzly dlaždice tvoří souvislý rozsah id, takže dlaždici uzlu najde binární
   hledání.
3. **Silnice**: omezený multi-source Dijkstra nad dlaždicemi. "Do bodu" běží po obrácených hranách:
   obrácené hrany dlaždice si engine sestaví sám, z jiných dlaždic má tabulku vjezdů.
4. **Jádro sítě** (`core.py`, overlay ve stylu CRP) pro auto a kolo. Jádro tvoří uzly na hranici
   dlaždic a hlavní silnice, auto 15 % uzlů. Hrany jádra jsou přechody hranice a přesné zkratky
   přes vedlejší ulice uvnitř dlaždice. Zkratka, kterou stejně dobře nahradí jiná cesta jádrem, se
   vynechá. Engine počítá nad detailem tam, kde je načtený (okolí bodu, výřez), jinde nad jádrem.
   Časy v uzlech jádra jsou stejné jako v plné síti. Jádro celé ČR má pro auto 2,6 MB (detail 12 MB).
5. **MHD**: jízdní řád dne připraví `gtfs.py`. Vzor jsou stejné zastávky i stejná pravidla nástupu
   a výstupu, bez předjíždění. Noční spoje předchozího dne po půlnoci jsou zahrnuté.
   **Range RAPTOR** (Delling a kol. 2012) projde všechny odjezdy okna jedním během od posledního
   k prvnímu. Mezi jízdami je nejvýš jeden pěší přestup, a to od příjezdu vozidlem, proto má zastávka
   zvlášť štítek "vozidlem". **Pěší odchod od zastávek pro všechny odjezdy najednou**: štítek uzlu je
   vektor časů po odjezdech. Uzel se znovu rozvine, jen když se některá složka zlepší (1,4-1,8x na uzel
   místo K Dijkstrů), a rozvíjí jen zlepšené složky (bitová maska). Relaxaci vektoru dělá
   WebAssembly SIMD po 4 složkách (`egress.wat`, 273 B, vektory zarovnané na násobek 4) - bez podpory
   SIMD totéž v JS (`globalThis.IZOCHRONY_NO_WASM = true` vynutí JS). Načítá se ve vlnách. "Do bodu"
   běží nad jízdním řádem s obráceným časem.
6. **Trasy**: Dijkstra s předchůdci. Zkratky jádra na cestě se rozbalí dotažením detailu jejich
   dlaždic a novým výpočtem. U MHD se v jednom rRAPTORu spočítají všechny odjezdy hodiny a z nich
   se vyberou různá spojení. Každé se pak složí zpětně z předchůdců po kolech (`raptorTrace`).
   Samostatné úseky dotahují dlaždice směrem k cíli s dolní mezí jako A*.
7. **Bod mimo síť**: zůstává, kde je, a napojí se chůzí na nejbližší uzel v libovolné vzdálenosti.
   Dlaždice se berou podle vzdálenosti obálky a načtou se jen ty, kde může ležet bližší uzel (obvykle 1-2).

## Formáty dat

Všechny binární soubory jsou gzip (engine je rozbalí sám přes `DecompressionStream`). Pole jsou
little-endian a zarovnaná na 4 B. Datové soubory se načítají s `?v=<meta.built>`, takže jsou pro
danou URL neměnné a smí se cachovat napořád (aplikace má `sw.js`).

| Soubor | Obsah |
|---|---|
| `meta.json` | `modes` (počty uzlů a hran, `vmax`, `core`), `params` (`walk_kmh`, `offnet_detour`, `snap_max_m`, `transfer_slack_s`), `transit` (`dates`, `from`, `to`, `stops`, `area`), `built` |
| `<mód>/index.json` | dlaždice `[první uzel, počet, x0, y0, x1, y1]`, rozsah, `vmax` (m/s) |
| `<mód>/t<i>.bin.gz` | `IT02`: uzly (souřadnice EPSG:3857 jako rozdíly v Z-pořadí po bajtových rovinách), stupně, cíle hran (rozdíl id), časy (0,1 s), cíle mimo dlaždici se souřadnicemi, příchozí hrany z jiných dlaždic, bit "nekreslit", třída silnice, osy ulic místo chodníků |
| `<mód>/c<i>.bin.gz` | `CT01`: jádro dlaždice (auto, kolo): uzly jádra, hrany (přímé s třídou / zkratky), cíle mimo dlaždici, příchozí hrany |
| `transit/stops.bin.gz` | `TR04`: napojení zastávek na pěší síť (uzel + vzdálenost), rezervy na přestup, souřadnice (rozdíly), pěší přestupy (počty, cíle, časy), napojení na síť kola a auta - vše po bajtových rovinách (`TR03` = totéž bez rovin, engine čte obojí) |
| `transit/names.bin.gz` | `NM01`: názvy zastávek, čísla linek, druhy dopravy, barvy |
| `transit/shapes/c<i>.bin.gz` | `SH01`: tvary úseků mezi po sobě jdoucími zastávkami (izochrony/shapes.py) v buňce `meta.transit.shapes` (`cell`, `x0`, `y0`, `nx`: buňka = řádek * nx + sloupec podle první zastávky úseku). Zastávky a, b, druh (0 silnice, 1 tramvaj, 2 metro, 3 vlak), počty bodů, body jako rozdíly po bajtových rovinách. Načte se až s trasou. |
| `transit/tt-YYYYMMDD.bin.gz` | `TT03`: jízdní řád dne. Vzory (zastávky), spoje (začátky), jízdní doby úseků a stání, nástup a výstup, druh dopravy a linka vzoru. Příznak 8 ("zhuštěno"): délky místo ukazatelů, id zastávek u16, začátky spojů jako rozdíly, vše po bajtových rovinách (všední den 1,2 MB místo 2,2 MB). |

Přesné rozložení polí zapisuje `izochrony/export.py` a čte `engine.js` (`parseTile`, `parseCore`,
`loadStops`, `loadTT`, `getNames`, `shapeCell`). Kdo potřebuje vlastní data (jiný stát), použije stejný export.
Stačí OSM extrakt a GTFS.

Hosting: libovolné statické soubory. `.gz` se servíruje jako binární soubor (bez
`Content-Encoding`). Pro jiné domény je potřeba CORS.

## Výkon

Výpočet s daty v paměti (Staroměstské nám., medián, Node 22 - prohlížeč je podobný) a objem stažený
při prvním dotazu v oblasti:

| | výpočet | stažení při prvním dotazu |
|---|---:|---:|
| pěšky 30 min | ~4 ms (při tažení značky stejně) | 0,3-0,7 MB |
| kolo 30 min | ~13 ms | 0,8-2,4 MB |
| auto 60 min | ~45 ms | 1,5-2,5 MB |
| auto 3 h (jádro sítě) | ~115 ms | až 8 MB |
| MHD 60 min, 10 odjezdů | ~155-165 ms (RAPTOR ~20 ms, pěší odchod ~95 ms, výsledek ~30 ms) - 1 odjezd ~90 ms | do 4,2 MB (jízdní řád dne 1,2 MB, zastávky 1,3 MB, zbytek pěší síť) |
| MHD + auto (P+R) 60 min | ~220 ms | +2-8 MB |
| porovnání MHD x MHD s P+R (2 workery) | pomalejší z obou výpočtů + spojení (s jedním workerem by to byl součet) | |
| spojení MHD x MHD (480 tis. uzlů) | ~80 ms | |
| spojení auto 90 min x MHD 90 min do bodu (různé sítě, i chůze do vedlejších ulic) | ~160 ms any / ~140 ms all | |
| spojení MHD s P+R x MHD, 45 min (různé sítě) | ~190 ms any / ~190 ms all | |

Co k tomu přispívá:

- **Načítání ve vlnách**: nejdřív okolí při "rovinné" rychlosti (auto ~58 km/h), pak jen dlaždice,
  kam se z hranice načtené oblasti ještě dá stihnout dojet. Dolní mez je čas na hranici plus
  vzdálenost / vmax. Přesné: opakuje se, dokud mez nic nepřidá. Okolí jde mezitím ven jako
  `onPartial`. Stejně se načítá i pěší odchod od zastávek MHD.
- **Průběžné výsledky při stahování** (`onPartial`): chybí-li aspoň 6 dlaždic a nenačtou se do 30 ms,
  silnice nejdřív dočkají nejbližší dlaždice (třetina poloměru první vlny), spočítají okolí a pošlou ho,
  zatímco se zbytek stahuje dál - MHD spočítá pěší odchod nad dlaždicemi, které už jsou. Pak výsledek
  po každé další vlně. Konečný výsledek je stejný a nezpomalí se (zbytek se stahuje souběžně). Se
  simulovanou sítí 300 ms na soubor: MHD první obraz za 1,6 s místo 2,9 s, auto 1,1 s místo 1,7 s.
  Průběžné výsledky během samotného výpočtu (bez stahování, 15-160 ms) se nevyplatí.
- **Jádro sítě** u auta a kola: velké dosahy bez stahování detailu.
- **Range RAPTOR + vektorový odchod**: 10 odjezdů stojí ~1,3x co jeden.
- **Fronta po kbelících 0,1 s** (Dial) místo binární haldy. Pěší odchod MHD počítá v celých
  desetinách sekundy, které jsou v datech přesně: -24 % pěšího odchodu. Izochrony po silnicích
  zrychlily o 20-30 %. Uvnitř kbelíku je pořadí libovolné, takže je hledání label-correcting
  (zlepšený uzel se rozvine znovu) a výsledek zůstává přesný. Trasy se zastavením u cíle
  používají haldu, kde je potřeba přesné pořadí.
- **Víc workerů** (`new IsochroneEngine({ workers: 2 })`): každý výpočet (kanál) má svůj worker,
  porovnání A x B běží souběžně (-27 až -40 %, první načtení až -50 %). Cenou je paměť navíc.
- **Menší soubory**: souřadnice jako rozdíly v Z-pořadí a čísla po bajtových rovinách (dlaždice
  -11 až -12 %, zastávky -16 %), zhuštěné jízdní řády (-45 %).
- **Pěší odchod MHD jen se zlepšenými složkami**: uzel si pamatuje bitovou masku odjezdů zlepšených od
  posledního rozvinutí a rozvíjí jen ty - pole drží V8 v lokálních proměnných (ne v uzávěru) a
  zvětšují se mimo vnitřní smyčku. Percentil vybírá řazení vkládáním jen kk + 1 nejmenších.
  Spolu: pěší odchod -40 %.
- **RAPTOR se seznamy označených zastávek** (kolo neprochází všech ~40 tis. zastávek) a hledání
  spoje jen před tím, kterým se už jede: RAPTOR -45 %.
- **Dlaždice uzlu tabulkou** po 1024 uzlech místo binárního hledání a **dlaždice v okolí přes
  mřížku 20 km** (u MHD pro každou dosaženou zastávku): -10 až -25 % u všech způsobů.
- **Sestavení výsledku** do předem alokovaných polí (-6 až -8 %), uzly řazené radixem, po bězích
  uzlů téže dlaždice s poli v lokálních proměnných a vzdálené konce bez `Map` (dalších -5 až -10 %).
  Dlaždice mají jeden tvar objektu.
- **WebAssembly SIMD** v pěším odchodu MHD: -10 % celého výpočtu MHD (volání na každou hranu
  něco stojí - celý Dijkstra ve WebAssembly by potřeboval kopie dlaždic v jeho paměti).
- **Zahřátí** (`warmup`): první 2-3 výpočty po načtení stránky jsou jinak o 50-90 ms pomalejší.
- **Fronta s kanály**: při tažení značky se počítá jen nejnovější poloha.
- **Stahování**: nanejvýš 12 souběžně (GitHub Pages při větším návalu občas vrátí 503), přechodné
  chyby (5xx, 429, výpadek sítě) se zkusí znovu po 0,25 / 0,75 / 2,25 s.
- Změřeno a zamítnuto: jemnější dlaždice, varint, předpočítané tabulky zastávka -> ulice (stovky MB),
  rozdělení odjezdů jednoho výpočtu mezi víc workerů (bez zrychlení), přeskakování hran podle největší
  složky vektoru (pomalejší), vynechání řazení uzlů a opakované použití polí odchodu (bez změny).

## Testy

`pytest` v kořeni repozitáře (Node 18+ musí být v PATH). Testy nad enginem potřebují vyexportovaná
data v `site/` a spouští `engine.js` v Node přes `tests/engine_node.mjs`.

| Test | Co ověřuje |
|---|---|
| `test_js_engine.py` | engine = Python reference (rozdíl <= 0,05 min v kontrolních bodech, <= 0,1 % dosažených uzlů) - pěší odchod MHD s WebAssembly = v JS bit po bitu |
| `test_rraptor.py` | range RAPTOR = samostatný RAPTOR pro každý odjezd (náhodné jízdní řády) |
| `test_lod.py` | jádro sítě: časy v uzlech jádra = plný detail (auto, kolo) |
| `test_reverse.py` | "do bodu" proti dopřednému výpočtu (silnice přesně po uzlech, MHD vč. P+R, B+R, kola ve vlaku) |
| `test_routes.py` | čas trasy = čas izochrony v cíli, varianty spojů různé a seřazené, navigace do bodu |
| `test_combine_mixed.py` | spojení různých sítí: "aspoň jednoho" <= vlastní čas, "všech najednou" >= vlastní čas, čas auta pokračuje pěšky do vedlejších ulic |
| `test_shapes.py` | tvary jízd: cesta po síti (roh, ne úhlopříčka), oklika a zastávka mimo síť bez tvaru, vlak v trase po kolejích |
| `test_dist_clean.py` | pomocná pole sítí čistá po sérii výpočtů jako v aplikaci i po chybě stahování, nové sestavení dat během relace = `DataChanged` |
| `test_turns.py`, `test_core.py`, `test_cisjr.py`, ... | stavba grafu, zákazy odbočení, jádro, převod CIS JŘ |

## Omezení

- Auto bez reálné dopravy (otevřená data o rychlostech v ČR nejsou), koeficienty jsou heuristika.
  Zákazy odbočení přes cestu (~1 200 v ČR) se vynechávají.
- Stanice metra jako paušál 90 s. GTFS `pathways` PID u většiny stanic časy nemají.
- Polohy zastávek celostátních jízdních řádů nejsou oficiální (CIS JŘ je nepublikuje): 86 % je
  z komunitního převodu JrUtil, vlakové stanice z OSM (SR70), ~5 % zastávek polohu nemá a spoje je
  vynechají. Spoje, které by mezi zastávkami "letěly" (stejnojmenná obec jinde), se opravují nebo vynechávají.
- Jízdy MHD v trasách vedou rovně od zastávky k zastávce (bez tvarů tras).
- Jízdní řády PID platí ~2 týdny dopředu, proto se data stavějí denně.
