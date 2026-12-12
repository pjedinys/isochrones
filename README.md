# Izochrony ČR

Kam se z bodu dostanete za daný čas (a odkud do bodu), pěšky, na kole, autem a MHD po celé ČR,
nad otevřenými daty. Statická stránka na GitHub Pages: všechno se počítá v prohlížeči, server
není potřeba. **Živě:** https://serviceviagem.github.io/izochrony/

## Struktura

| Složka | Co to je |
|---|---|
| [`engine/`](engine/README.md) | **Výpočetní engine** (JS, bez závislostí): izochrony, trasy, MHD, spojení výpočtů. Použitelný v jiných aplikacích, má vlastní [README](engine/README.md) a [dokumentaci](engine/DOCS.md). |
| `izochrony/` | Python: stavba dat pro engine (grafy z OSM, výškopis, jízdní řády, export) a referenční implementace pro testy |
| `web/` | Aplikace: mapa a panel (`index.html`), service worker s mezipamětí dat (`sw.js`) |
| `tests/` | Testy (pytest, engine v Node proti Python referenci) |
| `site/` | Výstup `export`: aplikace + `engine/` + `data/` – to, co se nasazuje |

## Spuštění

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m izochrony.dem          # výškopis ČÚZK DMR 5G, jednorázově (~250 bloků)
.venv\Scripts\python -m izochrony download     # OSM ČR (~950 MB, Geofabrik) + GTFS PID
.venv\Scripts\python -m izochrony.cisjr        # celostátní jízdní řády CIS JŘ -> GTFS (první běh ~660 MB)
.venv\Scripts\python -m izochrony gtfs         # sloučení jízdních řádů (~10 s)
.venv\Scripts\python -m izochrony build        # grafy chůze / kolo / auto pro celou ČR (~8 min)
.venv\Scripts\python -m izochrony export       # site/ (~2 min, ~115 MB)
.venv\Scripts\python serve.py --port 8000      # site/ na http://127.0.0.1:8000 (jako Pages)
```

Po úpravě jen `web/` nebo `engine/` stačí `export --app-only`, po nových jízdních řádech
`export --transit-only`. `build` staví každý mód v samostatném procesu (chůze má před kontrakcí
12,6 mil. uzlů). Bez výškopisu se chůze a kolo postaví bez sklonu.

## Aplikace

- **Mapa**: dosažené úseky ulic obarvené podle času, po pásmech nebo plynule. V plynulém režimu
  bez časové meze se stupnice přizpůsobí výřezu. Jedna čára na ulici (souběžné chodníky se skryjí,
  nebo nahradí osou ulice). Auto a kolo ukazují v malém měřítku jen hlavní silnice, celou síť
  od zoomu 12. Podklad je ortofoto ČÚZK s popisky ČÚZK (obce, části obcí, řeky, ulice od zoomu 16)
  vykreslenými přes ArcGIS `export` na celý výřez.
- **Panel podle Google Map**: ikony způsobů s časem trasy, pole Odkud/Kam s prohozením,
  „+ Přidat zastávku“, přepínač „Odjezd / Příjezd“ a u MHD čas (výchozí „teď“, nebo HH:MM z nabídky
  či napsaný) s dnem. U MHD výběr „pěšky / autem P+R /
  kolo nechat / kolo do vlaku“. Okno odjezdů (10 min) a medián jsou pevné.
- **Klik na čáry dosahu** = trasa sem, **klik jinam** = nový výchozí bod (stará trasa zmizí). Cíl
  mimo dosah jde zadat do pole „Kam?“ (souřadnicemi, nebo klikem do pole a pak do mapy). Bod daleko od sítě se sám přesune na nejbližší místo sítě.
  × u výchozího bodu vyčistí mapu.
- **Trasy**: auto, kolo a pěšky po ulicích, u MHD seznam až 5 spojů do hodiny (ostatní šedě
  v mapě, klik vybere). Mezizastávky (navigace A → B přes body), u „do bodu“ řetězené pozpátku.
- **Směr „z bodu / do bodu“** platí pro celou mapu najednou a legenda ho uvádí.
- **Porovnání**: záložky A, B, … (jiné místo nebo způsob), zobrazit místa dosažitelná aspoň jedním,
  nebo všemi zároveň.
- **Sdílení**: adresa nese celý stav (výpočty, body, časy, trasu, výřez). Ikona sdílení ji zkopíruje,
  ⓘ ukáže zdroje dat.
- **Rychlost**: engine ve dvou Web Workerech (porovnání A × B běží souběžně), data jen v okolí dosahu,
  trvalá mezipaměť dat (`sw.js`), živý přepočet při tažení značky. Čísla jsou v
  [engine/DOCS.md](engine/DOCS.md#výkon).
- **Ikona** v záložce: `web/icon.svg` (pásma kolem bodu).

## GitHub Pages

Workflow `.github/workflows/pages.yml` běží denně (jízdní řády PID platí jen ~2 týdny dopředu),
při pushi do `main` a ručně. Grafy z OSM staví jednou týdně (nebo po změně kódu grafu) a drží je
v cache. Pak stáhne jízdní řády, vyexportuje `site/`, ověří shodu enginu s Python referencí
a nasadí. V repozitáři: *Settings → Pages → Source: GitHub Actions*.

## Jízdní řády pro celou ČR

Oficiální data Ministerstva dopravy (CIS JŘ, ftp.cisjr.cz): autobusy a městská doprava v NeTEx,
vlaky z NeTEx a zpráv CZPTT SŽ (kmen, změny, odřeknutí). `python -m izochrony.cisjr` je převede do
GTFS, `python -m izochrony gtfs` je sloučí s PID a IDS JMK bez duplicit. Linky integrované do PID
(kód systému 30001) se berou z PID, brněnská MHD z IDS JMK, vlaky z CIS JŘ. Platnost je průnik
(PID ~2 týdny), proto se data stavějí denně. CIS JŘ nemá polohy zastávek: 86 % je z komunitního
převodu JrUtil, vlakové stanice z OSM.

## Kontrolní časy (Staroměstské nám., pondělí 8:00)

| Cíl | pěšky | kolo | auto | MHD (medián) |
|---|---:|---:|---:|---:|
| Muzeum | 16 | 8 | 8 | 13 |
| Hlavní nádraží | 17 | 9 | 7 | 17 (pěšky je rychlejší) |
| Letiště | – | 55 | 34 | 41 |
| Zličín | – | 44 | 26 | 36 |
| Černý Most | – | 47 | 27 | 34 |

## Omezení a další kroky

Omezení enginu (auto bez dopravy, polohy zastávek, …) jsou v [engine/DOCS.md](engine/DOCS.md#omezení).
V aplikaci zatím chybí počet obyvatel v dosahu (GEOSTAT 2021, 1 km) a export ploch (GeoJSON umí jen
Python část, `izochrony/polygons.py`). Popisky podkladu se načítají přímo z ČÚZK a při jeho výpadku
chybí.

Data: © přispěvatelé OpenStreetMap (ODbL), jízdní řády © ROPID / PID a KORDIS JMK (otevřená data)
a Ministerstvo dopravy – CIS JŘ (ftp.cisjr.cz), výškopis © ČÚZK (DMR 5G), ortofoto a popisky
© ČÚZK (Geonames, RÚIAN).
