# ARAM Coach

Een kleine overlay voor **ARAM: Mayhem**. Als je augments mag kiezen, zie je rechtsboven (onder je KDA)
de aangeboden augments met een kleur (goed, twijfel, slecht) en een korte reden, plus het volgende
item om te kopen. Het advies houdt rekening met je champion, je build en de vijanden.

```
ARAM COACH · EZREAL                                  6s
AUGMENTS  (links → rechts)
› Spellblade Echo ★  ability-spam plus autos              (groen)
› Iron Hide  overleven tegen Zed-burst                    (geel)
› Mana Shield  te klein schild, lange cooldown            (rood)
```

De kaarten staan in dezelfde volgorde als op je scherm. **Groen** = goede keuze,
**geel** = bruikbaar maar waarschijnlijk rerollen, **rood** = zeker rerollen. ★ = de beste kaart.

Nadat je een augment kiest, krijg je de volgende 3 items, genummerd in de volgorde waarin je
ze bouwt, elk met waarom of wanneer:
```
VOLGENDE ITEMS
1. Trinity Force  eerst: Sheen-effect versterkt je Spellblade Echo
2. Mortal Reminder  anti-heal tegen Soraka en Vladimir
3. Guardian Angel  als Zed je blijft oneshotten
```

Vraagt een augment om bepaalde items (bv. een quest: "bezit Rabadon's Deathcap en Zhonya's
Hourglass, krijg Wooglet's Witchcap"), dan plant het itemadvies die items in.

Kies je een augment die een willekeurige andere augment geeft (bv. een roll naar een
willekeurige Prismatic), dan leest de app de chat linksonder om te zien wat je kreeg (bv.
"Dual Wield"). Die augment telt dan mee voor het itemadvies. Laat de chat daarvoor op zijn
standaardplek linksonder staan.

Zodra je terug leeft, krimpt de overlay tot één regel met het eerstvolgende item.

## Hoe het werkt
1. Leest elke seconde Riot's officiële **Live Client Data API** (`127.0.0.1:2999`): champions,
   items, KDA, level, goud, of je dood bent. Leest geen geheugen en stuurt geen input naar de game.
2. Bij de start (level 3) en op level 7, 11 en 15, zodra je kan kiezen (in de fontein bij de
   start, of als je dood bent), neemt de app een screenshot van het midden van je scherm.
3. Claude leest de kaarten en geeft een rangschikking en het volgende item. Claude krijgt
   daarbij de kits van alle 10 champions met **exacte scalings en cooldowns** (LoL-wiki), de
   **ARAM-balansaanpassingen** per champion, je skillpunten, en de augments die je al hebt.
4. **Welke augment je koos** volgt de app via je klik: hij weet waar elke kaart staat en
   vergelijkt het scherm vlak voor en na je klik (lokaal, zonder extra vragen aan Claude):
   - klik **op een kaart** en het scherm sluit: die augment is gekozen;
   - klik **ernaast** (bv. verbergen) en het scherm sluit: keuze **uitgesteld**. Open je het
     scherm later terug, dan verschijnt hetzelfde advies opnieuw;
   - **één kaart** veranderde: dat was een **reroll**, de app analyseert automatisch opnieuw.
   Lukt het niet, dan staat er "onbekend".
5. Ga je dood zonder augmentkeuze, dan krijg je alleen itemadvies (zonder screenshot). Zijn
   jouw items en die van de vijanden niet veranderd sinds het vorige advies, dan toont de app
   dat opnieuw zonder Claude iets te vragen.

## Installatie (Windows)
1. Installeer **Python 3.11 of nieuwer** van python.org (vink *Add python.exe to PATH* aan).
2. Kopieer deze map naar je pc.
3. Installeer **Claude Code** en log in met je **Claude Pro-account**. Open PowerShell en voer uit:
   ```
   irm https://claude.ai/install.ps1 | iex
   claude
   ```
   Kies bij het inloggen je Claude-abonnement. Daarna mag je Claude Code sluiten.
   De app gebruikt het op de achtergrond (`claude -p`).
4. Zet League op **Borderless**: Settings → Video → Window Mode → Borderless.
   In Fullscreen kan geen enkele overlay over de game tekenen.
5. Dubbelklik **`start.bat`**. De eerste keer installeert die alles (±1 minuut).

## Sneltoetsen
| Toets | Wat |
|---|---|
| **F7** | Nu analyseren (screenshot + advies), als het automatisch niet lukte. |
| **F8** | Overlay tonen/verbergen |

## Instellingen (`config.json`)
| Instelling | Uitleg |
|---|---|
| `overlay_anchor` | `rechtsboven` (standaard, net onder je KDA en FPS/ms) of `linksboven` |
| `overlay_x`, `overlay_y` | Afstand tot de rand en de bovenkant. `overlay_y` is in pixels op een 1080p-scherm en schaalt mee met je resolutie; hoger = lager op je scherm |
| `overlay_width`, `font_size`, `overlay_opacity` | Grootte en doorzichtigheid |
| `claude_model` | `sonnet` (standaard, zuiniger) of `opus` |
| `effort` | `low` = snelst (standaard), `medium`/`high` = grondiger maar trager |
| `hotkey_analyze`, `hotkey_toggle` | F1 t/m F24 |
| `augment_levels` | Levels met een keuzescherm |
| `save_screenshots` | Bewaar de screenshots in `logs/` (handig bij problemen) |
| `dry_run` | Test zonder Claude: nep-advies |

## Verbruik
Alles loopt via je **Claude-abonnement**; er is geen API-key nodig. Volgens Anthropic telt
`claude -p` mee voor je gewone limieten (5-uursvenster en weeklimiet), gedeeld met de
Claude-app. Je verbruik zie je op claude.ai onder Settings → Usage.

- De vaste instructies, de itemlijst en de kits van de 10 champions (±15.000 tokens) staan in
  één systeemprompt die de hele game gelijk blijft. Claude Code cachet die, dus per vraag
  komt er maar ±2.500 tokens nieuw bij (gamestate + screenshot), plus ±600 tokens antwoord.
- Ongeveer 6–12 vragen per game: 4 augmentschermen, rerolls, en itemadvies als er iets veranderde.
- Standaard `sonnet` op `low` (ongeveer 3,5 s per advies). Grondiger? Zet `"effort": "medium"` (ongeveer 5,5 s).
- Is je limiet bereikt, dan toont de overlay "limiet van je abonnement bereikt".
- Een `ANTHROPIC_API_KEY` op je pc wordt bewust genegeerd, zodat er nooit API-tegoed verbruikt wordt.

## Testen zonder game
- Echte Claude-test met een screenshot van een augmentscherm (F12 in de game):
  `.venv\Scripts\python tools\test_advice.py C:\pad\naar\screenshot.png`
  - Draai je dit **terwijl de game loopt**, dan gebruikt het je echte gamestate.
  - Of geef een bewaarde gamestate mee: `--state logs\game-....json` (de app bewaart er een bij elke gamestart).
  - Zonder game en zonder `--state` gebruikt het een **nagemaakte** game. Dan test je alleen
    of Claude de kaarten leest; het advies past dan niet bij je screenshot.
- Hele app met een nep-game: start `tools\mock_live_client.py` en zet in `config.json`
  `"live_client_url": "http://127.0.0.1:2999"` en `"dry_run": true`.
- Unit tests: `.venv\Scripts\python -m pip install pytest` en dan `.venv\Scripts\python -m pytest tests`

## Regels en risico
- De overlay geeft een rangschikking; jij kiest en koopt zelf. Riot verbiedt apps die
  beslissingen voor je nemen, en ook het tonen van augment-winrates. Die zitten er dus niet in.
- Dezelfde aanpak als Porofessor of Blitz: Riot's officiële lokale game-API plus screenshots. Voor
  persoonlijk gebruik is het risico laag, maar een garantie geeft niemand. Verspreid deze
  tool niet zonder hem eerst bij Riot te registreren.

## Bekende beperkingen
- De klikherkenning gebruikt drempels die nog niet in een echte game zijn afgesteld. Elke klik
  wordt gelogd in `logs/aram_coach.log` als `Klik op kaart 2: verandering per kaart [...] -> picked`.
  Stuur die regels door als het misloopt, dan stel ik de drempels bij.
- Kies je een augment pas na je respawn in de fontein, of geeft een Headliner een extra
  scherm (Superfans, Pentakill, K/DA…), druk dan op **F7**.
- Kits en scalings komen van de LoL-wiki en worden per patch gecachet in `cache/`. Is de wiki
  even onbereikbaar, dan valt de app terug op Riot's data zonder getallen.
- Bij elke nieuwe game bewaart de app de ruwe API-data in `logs/`. Als Riot ooit augments
  in de API zet, zie je dat daar en in `logs/aram_coach.log`.
