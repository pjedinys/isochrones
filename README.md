# Izochrony

[![MHD z náměstí Míru v 8:00 a trasa na Dejvickou](docs/nahled.jpg)](https://pjedinys.github.io/isochrones/)

Kam se z bodu dostanete za daný čas (a odkud do bodu), pěšky, na kole, autem a MHD po celé ČR,
nad otevřenými daty. Statická stránka na GitHub Pages: všechno se počítá v prohlížeči, server
není potřeba. **Živě:** https://pjedinys.github.io/isochrones/

## Struktura

| Složka | Co to je |
|---|---|
| [`engine/`](engine/README.md) | **Výpočetní engine** (JS, bez závislostí): izochrony, trasy, MHD, spojení výpočtů. Použitelný v jiných aplikacích, má vlastní [README](engine/README.md) a [dokumentaci](engine/DOCS.md). |
| `izochrony/` | Python: stavba dat pro engine (grafy z OSM, výškopis, jízdní řády, export) a referenční implementace pro testy |
| `web/` | Aplikace: mapa a panel (`index.html`), service worker s mezipamětí dat (`sw.js`) |
| `tests/` | Testy (pytest, engine v Node proti Python referenci) |
| `site/` | Výstup `export`: aplikace + `engine/` + `data/` - to, co se nasazuje |

## Spuštění

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m izochrony.dem          # výškopis ČÚZK DMR 5G, jednorázově (~250 bloků)
.venv\Scripts\python -m izochrony download     # OSM ČR (~950 MB, Geofabrik) + GTFS PID
.venv\Scripts\python -m izochrony.cisjr        # celostátní jízdní řády CIS JŘ -> GTFS (první běh ~660 MB)
.venv\Scripts\python -m izochrony gtfs         # sloučení jízdních řádů (~10 s)
.venv\Scripts\python -m izochrony build        # grafy chůze / kolo / auto pro celou ČR (~8 min)
.venv\Scripts\python -m izochrony.pois         # místa z OSM pro hledání (obchody, zastávky, ulice, ~2 min)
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
  od zoomu 12. Čáry kreslí WebGL2 (úseky jako instance, posun, přiblížení a přebarvení mění jen
  uniformy: překreslení ~1 ms, i během posunu mapy) - bez WebGL2 canvas 2D. Podklad je ortofoto ČÚZK
  s popisky ČÚZK (obce, části obcí, řeky, ulice od zoomu 16) vykreslenými přes ArcGIS `export` na celý výřez.
- **Panel podle Google Map**: ikony způsobů s časem trasy, pole Odkud/Kam s prohozením,
  "+ Přidat zastávku", přepínač "Odjezd / Příjezd" a u MHD tlačítko "Teď" (výchozí) a čas z nativního
  výběru (karusel hodin a minut) s dnem. U MHD výběr "pěšky / autem P+R /
  kolo nechat / kolo do vlaku". Okno odjezdů (10 min) a medián jsou pevné.
- **Místa v mapě** od zoomu 15: ikony podle skupiny (jídlo, obchody, zdraví, školy, kultura, ubytování,
  sport a parky, doprava, úřady), hustota podle zoomu a důležitosti, bez překrývání, od zoomu 17 s názvy.
  Najetí ukáže název (a čas, je-li v dosahu), klik vede trasu na místo.
- **Špendlíky** ploché: výchozí bod modrý (u porovnání s písmenem), cíl trasy červený, zastávky oranžové
  tečky - stejné značky jsou u polí v panelu. Kolečko načítání ve špendlíku = mapa neodpovídá jeho poloze:
  počítá se (i stahují data), hledá se trasa, nebo se při tažení čeká na výsledek pro aktuální polohu.
  Roztočí se, když to trvá déle než 150 ms (pěšky se při tažení neukáže, u MHD ano).
- **Hledání míst** v polích bodů: obchody, služby, turistické cíle, zastávky, ulice, obce a čtvrti z OSM
  (~310 tis., `izochrony/pois.py`, index ~3,3 MB se stáhne při prvním psaní). Bez diakritiky, podle
  začátků slov, i podle druhu a zkratek ("OC Stromovka", "lékárna Vinohrady") - řazení podle shody,
  důležitosti a vzdálenosti od středu mapy. Vybrané místo je v poli názvem.
- **Klik na čáry dosahu** = trasa sem (kurzor nad nimi ukazuje), **klik jinam** = nový výchozí bod
  (stará trasa zmizí). Cíl i zastávky trasy jdou táhnout, trasa se přepočítává živě. Při tažení
  výchozího bodu aplikace měří délku kroku (výpočet + kreslení) pro dané nastavení a počítá, jen když se
  ukazatel za dobu kroku posune nanejvýš o ~40 px - jinak by výsledek byl zastaralý dřív, než se ukáže,
  a spočítá se až poloha, kde ukazatel zpomalí nebo se zastaví (pěšky s krokem ~5 ms se počítá každý
  pohyb, MHD s ~100 ms čeká). Další krok běží hned během kreslení předchozího. U MHD se při tažení počítá
  jen jeden odjezd, plně po puštění. Cíl
  mimo dosah jde zadat do pole "Kam?" (souřadnicemi, nebo klikem do pole a pak do mapy). Bod mimo cesty (les, voda) zůstává, kde je: k času se přičte chůze rovně k nejbližší síti a mapa k ní ukáže čárkovanou čáru obarvenou podle času jako síť (u trasy bíle, i u cíle).
  Křížek u výchozího bodu vyčistí mapu.
- **Trasy**: auto, kolo a pěšky po ulicích, u MHD seznam až 5 spojů do hodiny (ostatní šedě
  v mapě, klik vybere), u linek ikona tramvaje, metra, vlaku nebo autobusu. Mezizastávky (navigace A -> B přes body), u "do bodu" řetězené pozpátku.
- **Směr "z bodu / do bodu"** platí pro celou mapu najednou a legenda ho uvádí.
- **Víc bodů**: "+ Přidat bod" v řadě s Odjezd/Příjezd (jiné místo nebo způsob). Body (záložky A, B, ...)
  jsou dole v panelu, nad nimi přepínač "V dosahu": aspoň jednoho / všech najednou, takže přidání bodu nic
  neposune.
- **Sdílení**: adresa nese celý stav (výpočty, body, časy, trasu, výřez). Ikona sdílení ji zkopíruje,
  ⓘ ukáže zdroje dat.
- **Rychlost**: engine ve dvou Web Workerech (porovnání A x B běží souběžně), data jen v okolí dosahu,
  průběžný výsledek okolí, dokud se stahuje zbytek dat,
  trvalá mezipaměť dat (`sw.js`), živý přepočet při tažení značky. Čísla jsou v
  [engine/DOCS.md](engine/DOCS.md#výkon).
- **Ikona** v záložce: `web/icon.svg` (pásma kolem bodu).

## GitHub Pages

Workflow `.github/workflows/pages.yml` běží denně (jízdní řády PID platí jen ~2 týdny dopředu),
při pushi do `main` a ručně. Grafy z OSM staví jednou týdně (nebo po změně kódu grafu) a drží je
v cache. Pak stáhne jízdní řády, vyexportuje `site/`, ověří shodu enginu s Python referencí
a nasadí (~15 min, z toho GitHub Pages ~15 s). Hotový web uloží do cache.

Push, který mění jen aplikaci, engine, testy nebo dokumentaci (`web/`, `engine/`, `tests/`, `docs/`, `*.md`),
jde rychlou cestou: hotový web z posledního plného sestavení, přepíše se v něm aplikace a engine
(`export --app-only`), ověří se engine proti Python referenci a nasadí se (~1-2 min). Verze dat
(`meta.built`) zůstane, prohlížeče tak data nestahují znovu. V repozitáři: *Settings -> Pages ->
Source: GitHub Actions*.

## Jízdní řády pro celou ČR

Oficiální data Ministerstva dopravy (CIS JŘ, ftp.cisjr.cz): autobusy a městská doprava v NeTEx,
vlaky z NeTEx a zpráv CZPTT SŽ (kmen, změny, odřeknutí). `python -m izochrony.cisjr` je převede do
GTFS, `python -m izochrony gtfs` je sloučí s PID a IDS JMK bez duplicit. Linky integrované do PID
(kód systému 30001) se berou z PID, brněnská MHD z IDS JMK, vlaky z CIS JŘ. Platnost je průnik
(PID ~2 týdny), proto se data stavějí denně. CIS JŘ nemá polohy zastávek: 86 % je z komunitního
převodu JrUtil, vlakové stanice z OSM.

Tvary jízd na mapě nemá CIS JŘ ani IDS JMK, proto se pro každou dvojici po sobě jdoucích zastávek
(~113 tis.) hledá cesta v OSM: vlak, tramvaj a metro po kolejích, autobus a trolejbus po silnicích podle
času (`izochrony/shapes.py`). Po síti vede 97 % úseků (5,5 MB, načte se jen to, co trasa potřebuje),
zbytek (zastávka daleko od sítě, nesmyslná oklika) zůstane rovně.

## Kontrolní časy (Staroměstské nám., pondělí 8:00)

| Cíl | pěšky | kolo | auto | MHD (medián) |
|---|---:|---:|---:|---:|
| Muzeum | 16 | 8 | 8 | 13 |
| Hlavní nádraží | 17 | 9 | 7 | 17 (pěšky je rychlejší) |
| Letiště | - | 55 | 34 | 41 |
| Zličín | - | 44 | 26 | 36 |
| Černý Most | - | 47 | 27 | 34 |

## Omezení

Omezení enginu (auto bez dopravy, polohy zastávek, ...) jsou v [engine/DOCS.md](engine/DOCS.md#omezení).
Popisky podkladu se načítají přímo z ČÚZK a při jeho výpadku chybí.

Data: © přispěvatelé OpenStreetMap (ODbL), jízdní řády © ROPID / PID a KORDIS JMK (otevřená data)
a Ministerstvo dopravy - CIS JŘ (ftp.cisjr.cz), výškopis © ČÚZK (DMR 5G), ortofoto a popisky
© ČÚZK (Geonames, RÚIAN).
