# Verder werken aan claram

Stand van zaken op 20 december 2026, branch `betere-context`. Geschreven voor Tim en voor een nieuwe
Claude Code-sessie op de Windows-pc. Hoe de coach werkt, staat in `README.md`; hier staat alleen wat
daar niet in staat: waar we zijn, wat beslist is en wat nog moet gebeuren.

## Starten op Windows

In de map van de coach:

```
git fetch
git switch betere-context
git pull
```

Start de coach daarna met `start.bat`, vóór of tijdens het laadscherm. Stond hij nog open, sluit hem
dan eerst.

Om met Claude verder te werken, open je Claude Code in dezelfde map en typ je:

> Lees VERDER-WERKEN.md en bekijk mijn nieuwste games in logs/games.

Tests draaien (na minstens één keer `start.bat`):

```
.venv\Scripts\python -m pip install pytest
.venv\Scripts\python -m pytest -q tests
```

Er horen 79 tests te slagen.

## Doel

Beter advies, vooral voor **items**. De augmentratings zijn meestal oké. De klacht: de coach kiest
niet altijd de juiste buildrichting voor de vijanden en de augments. Voorbeeld: Varus kreeg na
Manamune on-hit items, terwijl lethality beter was.

Randvoorwaarden: F7 hooguit ongeveer 8 seconden, en zuinig met de limiet van het abonnement.

## Klaar

**Stap 1 (commit `e14d2b2`)**
- De korte kits van de andere 9 champions worden niet meer afgeknipt, zodat CC, silences, heals en
  shields behouden blijven.
- Alle items gaan met hun stats mee naar Claude.
- Het game plan geeft geen openingsitems meer, want die hangen af van de eerste augment.
- `medium` denktijd bij de eerste augmentkeuze en als je nog minstens 20 seconden dood bent, anders
  `low` (instelling `effort_dead`).
- F8 vraagt één reserve-item extra.

**Gnar-bug (na stap 1)**
- De API noemt Gnar "Mega Gnar" zolang hij getransformeerd is. De coach zag dat telkens als een nieuwe
  game en vergat dan de augments, het vorige itemadvies en de lijst met sterke augments.
- In de Varus-game van 16 december gaf dat 32 logmappen voor één game. Bij 9 van de 11 F8's dacht
  Claude dat er nog geen augments waren.
- Een game wordt nu herkend aan de spelers (`game_key` in `aram_coach/game_state.py`), en Mega Gnar
  krijgt de kit van Gnar (`FORM_NAMES`).
- Gecontroleerd door de echte logs opnieuw af te spelen: 1 game in plaats van 32. Nog niet getest in
  een echte game.

De bug zat er al sinds 12 december in. Of hij ook de oude on-hit-build van Varus verklaart, is niet
meer na te gaan: die log is weg, en de fout was in nagebootste situaties niet te herhalen.

**Games van 18 december (Varus, Ezreal, Azir, Blitzcrank)**
- Eén map per game; Gnar zat er niet in, dus de Gnar-fix is nog niet in een echte game getest.
- Verloren augmentkeuzes (Varus, Azir, Ezreal): opgelost in commit `bc06887`.
- **Trage F7's opgelost (20 december).** Claude Code controleert het antwoord tegen het JSON-schema.
  Laat het model een veld weg (vooral `items` bij F7, want "leave items empty") of voegt het een veld
  toe (`rating_note`), dan keurt Claude Code het af en antwoordt het model opnieuw. Dat kost een
  tweede aanroep, 2,5 à 3 s, en dubbele output-tokens. Het gebeurde bij 9 van de 30 F7's
  op 18 december (4 van de 7 bij Blitzcrank). Herkenbaar in oudere logs: `output_tokens` in `tokens` is
  het dubbele van die in `tokens.iterations`.
  Nu heeft elke soort aanvraag een eigen schema (`SCHEMAS` in `advisor.py`: F7 en game plan samen,
  F8 apart). Het schema bevat alleen de velden van die aanvraag, met weinig verplichte velden, en
  extra velden mogen. Bij het opnieuw afspelen van echte Blitzcrank-aanvragen: 0 afkeuringen in 12
  aanroepen, F7 in 3,8 à 4,1 s (was 7,8 à 8,6 s) en ongeveer 365 output-tokens (was 1000 à 1300).
  Keurt Claude Code toch nog iets af, dan staat de reden als `rejected` bij het `advice`-event en
  als WARNING in `aram_coach.log`.
- Opgevallen, niet aangepakt: het game plan van Blitzcrank zette vooral AP-augments in de lijst met
  sterke augments (Archmage, Eureka, Lich Brain), terwijl hij tank bouwde. F7 beoordeelde Eureka daarna
  als "bad, 0 AP". Die lijst stuurt de reroll-afweging, dus een verkeerde buildrichting op het
  laadscherm werkt door. Dit is een argument voor stap 2 (routes).
- Sommige F8's duren nog 8 à 10 s, telkens als Sonnet lang nadenkt (500 à 600 denktokens). Dat is
  nog niet onderzocht.

**Caitlyn-game van 20 december**
- Schemafix bevestigd in een echte game: 0 afkeuringen, F7 3,8 à 4,5 s (één keer 8,4 s door lang
  nadenken).
- F8 met 5/6 slots gaf "Bloodthirster, sell Rapid Firecannon". Dat was geen late-game-aanvraag:
  Sonnet ruilde zelf een crit-item omdat de crit op 100% stond. Nu valt een verkoop weg zolang er op
  dat punt van de koopvolgorde nog een slot vrij is (`_drop_needless_sells`), behalve als de shop
  ze nodig heeft (zelfde limietgroep). De regel staat ook in de prompt.

**Augments die niet samen kunnen**
- Tap Dancer en Big Shot kunnen niet meer samen (Tim, 20 december). In de Kindred-game van die avond
  gaf de coach Big Shot nog "good" naast Tap Dancer. Zulke paren staan in `EXCLUSIVE` in
  `advisor.py`: de prompt noemt ze, de pool telt de andere niet mee, en een kaart die botst met een
  augment die je al hebt, wordt altijd rood. Komt er zo'n paar bij, voeg het daar toe.

**Eén anti-heal is genoeg**
- Garen, 20 december: met Chempunk Chainsword al in bezit raadde F8 twee keer Thornmail aan ("wounds").
  Anti-heal-items (alles met "Wounds" in de tekst, plus Executioner's Calling, Bramble Vest en Oblivion
  Orb) vormen nu een groep zoals de item-limieten (`heal_of`): een tweede wordt weggelaten, tenzij
  hetzelfde advies het eerste verkoopt. Een verkoop telt voortaan alleen bij hetzelfde of een eerder
  item in de koopvolgorde (dat geldt ook voor de shop-limieten).

## Nu te doen

1. **Speel een paar games** met deze versie (let op de snelheid van F7) en bewaar de mappen in `logs/games/`.
2. **Controleer de logs:** één map per game, en geen "none yet" bij de augments nadat er een gekozen is.
   Een andere champion die van naam verandert, splitst de game niet meer, maar mist zijn kit zolang zijn
   naam niet in `FORM_NAMES` staat.
3. **Beslis dan over stap 2.** Misschien zijn de routes minder nodig nu de coach de augments onthoudt.
4. Werkt alles goed, voeg de branch dan samen met `main`.

## Stap 2: routes (nog niet gebouwd)

- Opus stelt per champion en patch één keer 2 tot 4 routes op (bijvoorbeeld on-hit, lethality, tank),
  elk met kernitems, skill order en sterke augments. Dat gebeurt op het laadscherm, naast de gewone
  aanvraag, en komt in een cachebestand.
- Claude kiest de route op basis van de augments en de vijanden. Augments wegen zwaarder dan de
  standaardroute van de champion.
- De overlay toont de route, en F7 en F8 gebruiken ze allebei.
- De route blijft vrij tot er 2 augments én 2 afgewerkte items zijn. Daarna verandert ze alleen met een
  duidelijke reden, die erbij staat.
- Manamune hoort bij Varus ook in de lethality-route.

**Testen:** vergelijk met en zonder routes in ongeveer 8 situaties, vooral met ADC's en met reeksen van
meerdere F8's na elkaar. Gebruik hooguit 30 Claude-aanroepen. Claude stelt de situaties op; Tim zegt
alleen waar hij het niet mee eens is. Routes blijven alleen als het advies beter of duidelijk stabieler
wordt. In de eerste kleine test maakte een verplichte routekeuze nog geen verschil.

## Beslist, niet opnieuw bespreken

- Sonnet blijft voor F7 en F8; Opus is alleen voor de routes.
- Geen builds van externe statistieksites, tenzij de routes in de test zwak blijken.
- De cache niet delen tussen games: dat levert ongeveer evenveel op als het kost.
- Routes zelf bewerken wordt niet ingebouwd.
- Het game plan blijft, voor de skill order en om de cache op te warmen voor de eerste F7.

## Metingen uit de drie games van 16 december

| Aanvraag | Nieuwe tokens (gewoonlijk) | Tijd |
|---|---|---|
| Game plan (3x) | 31.500 à 33.400 | 4,2 à 7,2 s |
| F7 (24x) | 2.300 à 3.400 | 4,4 à 10,8 s |
| Eerste F8 van een game (3x) | 23.200 à 24.100 | 4,4 à 7,9 s |
| Volgende F8 (20x) | 1.500 à 3.200 | 4,1 à 9,1 s |

- 6 van de 24 F7's duurden langer dan 8 seconden. Dat is nog niet onderzocht.
- Eén F7 en één latere F8 verwerkten de volledige vaste tekst opnieuw (32.900 en ongeveer 24.000 tokens).
  Beide vielen op een moment dat Gnar Mega Gnar was: zonder zijn kit verandert de vaste tekst, en dan
  helpt de cache niet. Met de bugfix zou dat weg moeten zijn; controleer het in de volgende Gnar-game.

## Wat niet via git meekomt

- **Logs en cache:** `logs/` en `cache/` staan in `.gitignore`. De originele gamelogs staan op de
  Windows-pc. Er staan namen van andere spelers in, dus zet ze niet in de repo.
- **Gesprekken met Claude:** die staan alleen op de Mac. Daarom bestaat dit document.
- **De skills `grill-me` en `grilling`:** installeer ze opnieuw vanuit `mattpocock/skills` op GitHub in
  `%USERPROFILE%\.claude\skills\`.
- **Persoonlijke instructies:** kopieer `~/.claude/CLAUDE.md` van de Mac naar
  `%USERPROFILE%\.claude\CLAUDE.md` als je dezelfde antwoordstijl wilt.
