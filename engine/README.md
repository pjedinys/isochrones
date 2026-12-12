# Izochrony - engine

Výpočetní jádro pro dostupnost v ČR: **izochrony** (kam se z bodu dostanete za daný čas, i obráceně
„odkud se do bodu dostanete“), **trasy** a **navigace přes zastávky** pěšky, na kole, autem a MHD.
Čistý JavaScript bez závislostí, běží v prohlížeči (Web Worker) i v Node 18+, nad statickými daty,
která stačí vystavit na libovolném webovém hostingu. Server ani databáze nejsou potřeba.

- **Pěšky a na kole** se sklonem terénu (ČÚZK DMR 5G), **autem** s jednosměrkami a zákazy odbočení.
- **MHD pro celou ČR** (CIS JŘ + PID + IDS JMK): range RAPTOR přes všechny odjezdy v okně, medián
  (nebo jiný percentil) času. Na zastávku i pěšky, autem (P+R), na kole (B+R), nebo s kolem ve vlaku.
- **Z bodu i do bodu**: „do bodu“ s příjezdem do zadaného času, tedy např. odkud se do práce dostanu do 8:00.
- **Trasy**: nejkratší cesta po ulicích, u MHD až 5 různých spojů do hodiny (linky, zastávky, časy).
- **Spojení výpočtů**: místa dosažitelná aspoň jedním z výpočtů, nebo všemi zároveň.
- **Přesnost**: výsledky se v testech porovnávají s referenční implementací v Pythonu.
- **Rychlost**: data se stahují po dlaždicích jen tam, kam se lze dostat. Pěšky 30 min trvá ~5 ms,
  auto 3 h ~165 ms, MHD 60 min přes 10 odjezdů ~280 ms. Víc výpočtů může běžet souběžně ve více workerech.

## Soubory

| Soubor | K čemu |
|---|---|
| `engine.js` | samotný engine (ES modul): `configure`, `compute`, `route`, `combine`, `prefetch`, `warmup` |
| `egress.wat` | zdroj WebAssembly SIMD pro pěší odchod MHD (v `engine.js` přeložený jako base64) |
| `worker.js` | engine ve Web Workeru (modul), aby výpočty neblokovaly stránku |
| `client.js` | API pro hlavní vlákno stránky (`IsochroneEngine`, Promise) nad `worker.js` |
| `DOCS.md` | úplná dokumentace: dotazy, výsledky, data, algoritmy, výkon |

Data vyrábí Python balíček `izochrony/` v kořeni repozitáře (`python -m izochrony …`, viz níže).

## Rychlý start - prohlížeč

Engine a data musí ležet vedle sebe: `engine/*.js` a `data/` (jako ve složce `site/` po exportu).

```html
<script type="module">
  import { IsochroneEngine } from "./engine/client.js";

  const engine = new IsochroneEngine();            // data: ./data/ vedle složky engine/
  const meta = await engine.meta();                 // módy, dny s jízdními řády

  // izochrona: 20 min pěšky ze Staroměstského náměstí
  const iso = await engine.compute(
    { lat: 50.0870, lon: 14.4210, mode: "walk", minutes: 20 },
    { onProgress: (text) => console.log(text) });
  console.log(iso.a.nt.length, "uzlů,", iso.a.ea.length, "úseků");

  // MHD v pondělí 8:00, s autem na P+R, do 45 min
  const mhd = await engine.compute({ lat: 50.0870, lon: 14.4210, mode: "transit", access: "car",
                                     minutes: 45, date: meta.transit.dates[0], depS: 8 * 3600 });

  // trasa a varianty spojů na Zličín
  const r = await engine.route({ lat: 50.0870, lon: 14.4210, mode: "transit", minutes: 60,
                                 date: meta.transit.dates[0], depS: 8 * 3600 }, [50.0536, 14.2911]);
  for (const o of r.options) console.log(o.depart, o.arrive, o.legs.map(l => l.route?.name ?? l.mode));
</script>
```

Data jinde (jiný server, CDN): `new IsochroneEngine({ data: "https://example.org/izochrony/data/" })`.
Server musí povolit CORS. GitHub Pages to dělá, takže jde použít i data veřejné aplikace na
`https://serviceviagem.github.io/izochrony/data/`. Ta se ale každý den přestavují a formát se může změnit.

## Rychlý start - Node

```js
import { readFile } from "node:fs/promises";
import * as engine from "./engine/engine.js";

engine.configure({                                   // data ze složky site/ na disku
  data: "site/data/",
  fetch: async (url) => new Response(await readFile(String(url).split("?")[0])),
});
const iso = await engine.compute({ lat: 49.1951, lon: 16.6068, mode: "car", minutes: 30, view: "all" });
console.log(iso.meta.ms_compute, "ms");
```

## Výsledek izochrony v kostce

`compute` vrací uzly a úseky dosažené sítě: souřadnice uzlů (`nx`, `ny` v metrech EPSG:3857 vůči
`origin`), čas uzlu v sekundách (`nt`) a úseky jako dvojice uzlů (`ea`, `eb`). Izochronu nakreslíte
tak, že každý úsek obarvíte podle času jeho konce. Úsek, který je dosažený jen zčásti, uřízněte na
mezi. Celý popis je v [DOCS.md](DOCS.md#výsledek-izochrony).

```js
const { nx, ny, nt, ea, eb } = iso.a, [ox, oy] = iso.origin, T = 20 * 60;
for (let e = 0; e < ea.length; e++) {
  const i = ea[e], j = eb[e];
  if (nt[i] > T) continue;                          // úsek začíná za mezí
  const color = colorFor(Math.min(nt[j], T));       // nt = 65535: konec nedosažen
  drawLine(ox + nx[i], oy + ny[i], ox + nx[j], oy + ny[j], color);
}
```

## Data

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m izochrony.dem          # výškopis ČÚZK DMR 5G (jednorázově)
.venv\Scripts\python -m izochrony download     # OSM ČR + GTFS PID
.venv\Scripts\python -m izochrony.cisjr        # celostátní jízdní řády (CIS JŘ) -> GTFS
.venv\Scripts\python -m izochrony gtfs         # sloučení a předzpracování jízdních řádů
.venv\Scripts\python -m izochrony build        # grafy chůze / kolo / auto (~8 min)
.venv\Scripts\python -m izochrony export       # site/data (~115 MB) + site/engine + aplikace
```

Jen nové jízdní řády (rychle): `python -m izochrony export --transit-only`. Formáty souborů a co
v nich je popisuje [DOCS.md](DOCS.md#formáty-dat).

## Licence dat

© přispěvatelé OpenStreetMap (ODbL), jízdní řády © Ministerstvo dopravy (CIS JŘ), ROPID / PID a
KORDIS JMK (otevřená data), výškopis © ČÚZK (DMR 5G). Aplikace, která engine použije, musí zdroje
uvést.
