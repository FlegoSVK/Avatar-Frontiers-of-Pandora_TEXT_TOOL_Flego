# Avatar: Frontiers of Pandora — TEXT TOOL (Flego)

Samostatný lokalizačný nástroj pre hru **Avatar: Frontiers of Pandora** (Ubisoft Snowdrop Engine, `WEST` v41 SDF / `.locpackbin`), určený pre **slovenský a český** preklad.


## Zdieľanie s komunitou (LEN 3 súbory)
1. `Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe`
2. `ORIGINAL.TXT`
3. `PREKLAD.TXT` (preložený)

## Použitie (2-krokový režim)
1. **1. spustenie (extrakcia)** — spustite `.exe` v prázdnom priečinku (bez `ORIGINAL.TXT` a `PREKLAD.TXT`).
   - Nástroj automaticky nájde hru (Ubisoft Connect / Steam / Epic / disky),
   - dešifruje všetky `.sdftoc` archívy (základná hra + budúce DLC),
   - extrahuje a deduplikuje všetky anglické `.locpackbin` texty (`menus`, `subtitles`, `subtitles_nocc`, `playstation_lines`),
   - vykoná audit všetkých latinkových UI fontov pre 40 SK+CS znakov a 8 typografických úvodzoviek/pomlčiek,
   - vytvorí `ORIGINAL.TXT`, `PREKLAD.TXT` a `EXTRACTION_REPORT.txt`.
2. **2. spustenie (import)** — keď sú v priečinku oba súbory `ORIGINAL.TXT` a `PREKLAD.TXT`, spustite `.exe` znova.
   - Spustí 3-úrovňový validátor (`CRITICAL`, `UI_ERROR`, `WARNING`),
   - bezpečne zapíše preložené `.locpackbin` súbory ako loose override do priečinka hry (s overením SHA-256 a round-trip),
   - zálohuje prípadné pôvodné loose súbory do `_FLEGO_AFOP_BACKUP\`,
   - ak v hre chýba modloader (`version.dll` / `dbgcore_old.dll`), automaticky nainštaluje pribalený `version.dll` + `version.ini`.

## Užitočné prepínače
| Prepínač | Význam |
| --- | --- |
| `--export` | Vynútená extrakcia textov |
| `--import` | Vynútený import prekladu |
| `--update` | Aktualizácia po patchi/DLC so zachovaním prekladu a TM |
| `--verify` | Len kontrola `PREKLAD.TXT` bez zápisu do hry |
| `--unify` | Zjednotenie opakujúcich sa prekladov + report konfliktov |
| `--fonts` | Audit (a prípadná oprava TTF) latinkových UI fontov |
| `--restore` | Obnova hry do pôvodného stavu zo `_FLEGO_AFOP_BACKUP\` |
| `--seed-from "CESTA"` | Prenesenie starého prekladu (Flego pár alebo staré `.locpackbin` podľa GUID) |
| `--keyfile "hunter-keys.json"` | Vlastné DES kľúče pre budúce verzie `WEST` `.sdftoc` |
| `--no-dedup` | Bez deduplikácie (každý riadok má `@AFOP/cesta\|GUID\|index` hlavičku) |
| `--no-fonts` | Import bez auditu/úpravy fontov |
| `--no-modloader` | Neinštalovať pribalený `version.dll` + `version.ini` |
| `--allow-ui-warnings` | Povoliť import aj pri `UI_ERROR` (`CRITICAL` vždy blokuje) |
| `--dry-run` | Simulácia importu/fontov bez zápisu do súborov hry |
| `--game "CESTA"` | Ručné zadanie priečinka hry |
| `--texts "CESTA"` | Ručné zadanie priečinka pre `.TXT` súbory |
| `--no-wait` | Nečakať na Enter na konci (vhodné pre skripty) |

## Fonty a slovenská/česká diakritika
Všetkých 5 latinkových UI `.otf` fontov hry (`0arame_regular.otf`, `toruk-regular.otf`, `van condensed pro-regular/bold/italic.otf`) už od výroby obsahuje kompletných **40/40** SK+CS znakov aj **8/8** typografických úvodzoviek a pomlčiek so skutočnými vektorovými obrysmi (`BoundsPen`). Nástroj ich vždy automaticky audituje; ak by budúci patch pridal neúplný latinkový `.ttf` font, vstavaný kompozitný syntetizátor chýbajúce glyfy doplní.

## Poznámka k starému prekladu
Pre prenos staršieho prekladu uloženého v `.locpackbin` súboroch (napr. záloha) môžete použiť:
```powershell
".\Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe" --export --seed-from "D:\ZALOHA PREKLADY\OLD 3\Avatar Frontiers of Pandora"
```
