# ✻ CLARAM

A small overlay for **ARAM: Mayhem**. Press a key and it rates the augment cards on your screen,
or tells you which items to build next. The advice takes your champion, your build, your
augments, your allies and the enemies into account.

Claude is only asked when you press **F7** or **F8**, plus **once on the loading screen** for
your game plan (skill order; turn it off with `"game_plan": false`). F7
never waits for the game plan: it is asked right away, next to it, and while an augment choice
is on screen the plan doesn't replace the ratings but waits under F8 ("plan ready · F8"): F8
then shows the skill order, with the items below it. There are no opening items in the plan:
those depend on your first augment, so press F8 after picking it.

```
✻ CLARAM · ZERI                                  game plan · 6s
SKILLS
max Q > E > W  start Q, E, W · R at 6/11/16 · Q is your poke vs 4 ranged
```

That loading-screen request uses the same fixed instructions, augment list and kits as F7,
so Claude has them cached before the first augment screen and your first F7 answers faster.

```
✻ CLARAM · EZREAL                                    4s
AUGMENTS  (left → right)
› Spellblade Echo ★  Q spam, attack weaving              (green)
› Iron Hide  survivability vs Zed dive                  (yellow)
› Mana Shield  small, long-cooldown shield              (red)
F7 rate augments  F8 items  F9 hide
```

The bottom line of the overlay always shows what the hotkeys do.

The cards are listed in the same order as on your screen. **Green** = good pick,
**yellow** = usable but probably reroll, **red** = definitely reroll. ★ = the best card.

Each card is weighed against the **augment pool**, not only against the cards next to it:
what a reroll (a random other augment of the same tier) and the later screens can bring.
Once per game (with the game plan on the loading screen, or else with your first F7) Claude
lists the augments that are strong for your champion in this game. Every F7 then gets that
list per tier, with its share of the tier (e.g. "Gold: 8 of 99 strong for you"). A card
that is fine but below the strong ones of a tier with plenty of them: reroll. A strong card
stays green, whatever shows up next to it. The list is kept if you restart the coach mid-game.

```
NEXT ITEMS
1. Trinity Force  now: Sheen  first: Sheen procs with Spellblade Echo
2. Mortal Reminder  anti-heal vs Soraka and Vladimir
3. Maw of Malmortius  if Zed keeps one-shotting you
```

Items are numbered in build order, each with why or when. The first item also says what
your gold buys **now** towards it (green): the item itself, or the best component(s) of its
recipe you can afford. If an augment asks for certain
items (e.g. a quest: "own Rabadon's Deathcap and Zhonya's Hourglass, get Wooglet's
Witchcap"), the item advice plans those items in.

**Late game** (all 6 slots hold a finished item, usually all augments picked): F8 then optimizes your finished
build for this specific game. It looks at the enemies (damage types, healing, shields, CC,
dive) and your allies (what they already cover, e.g. anti-heal), and suggests swaps:
which item to **sell** and what to buy instead, most impactful first. If the build is
already right, it says so.

```
BUILD SWAPS
1. Mercurial Scimitar  sell Lord Dominik's Regards  cleanse Malphite ult and Zed's mark
2. Death's Dance  sell Manamune  Zed and Kai'Sa dive you
```

With a full inventory that still has components or starter items (Long Sword, Tear, Doran's,
basic Boots), it is not late game yet: F8 gives the next finished items, with which small item
to sell for room.

## Hotkeys
| Key | What |
|---|---|
| **F7** | Rate the augment cards on screen (screenshot + advice) |
| **F8** | Next items, or late-game build optimization when all 6 slots hold a finished item |
| **F9** | Show/hide the overlay |

You can change them in `config.json` (`hotkey_augments`, `hotkey_items`, `hotkey_toggle`, F1–F24).

## How it works
1. Every second it reads Riot's official **Live Client Data API** (`127.0.0.1:2999`): champions,
   items, inventory slots, KDA, level, gold, whether you're dead. It reads no game memory and
   sends no input to the game.
2. **F7** takes a screenshot of the middle of your screen. Claude reads the cards and rates
   each one. Claude gets your champion's kit with **exact scalings and cooldowns** (LoL wiki),
   short kits of the other 9 (what each ability does, CC and heals included), the **ARAM balance changes** per
   champion, your skill points and the augments
   you already have, plus **every Mayhem augment with its exact values** (LoL wiki, compact,
   cached for the whole game). It works out what each card adds with your current stats.
   Your own augments go along with their full exact text on every F7 and F8. It also checks
   whether an augment gives something your kit already has
   (e.g. "abilities can crit" on Gangplank, whose Q already crits).
3. **Which augment you picked** is followed through your click, locally and without asking
   Claude: the coach knows where each card is and compares the screen just before and after
   your click:
   - click **inside a card** (its exact area in the screenshot) while the cards are on screen,
     and that card changes (the screen closes, or the next choice appears): that augment is
     picked;
   - click **next to the cards** (e.g. hide) and the screen closes: choice **deferred**.
     Reopen it later and the same advice shows again. Until you pick, the overlay keeps a
     yellow line "⚠ Level 15 augment not picked yet?", also when it shrinks after you
     respawn, so a hidden choice isn't forgotten. The same line shows when a screen stays
     open for 2.5 minutes without a recognized pick. It goes away once you pick, the screen
     is open again, or the next choice screen is rated with F7;
   - click on the **reroll button** under a card and that card changes: that card was
     **rerolled**. The button you clicked decides which card; every click is checked on its
     own, so three quick rerolls in a row are all seen. Press F7 again to rate the new cards.
     Claude also reads the greyed-out reroll buttons on the screenshot. F7 right after a
     reroll first waits (at most 1.5 s) until that reroll has been checked, and F7 or F8
     pressed while Claude is still busy runs right after, instead of being dropped. If the
     cards still look exactly like the ones Claude just rated (no reroll), F7 shows that
     advice again without asking Claude;
   - click **inside a card** and the whole screen changes a lot, but not quite enough to be
     sure (a pick animation): that card was **probably picked** (overlay: ✓?). The coach saves
     the chat ("… has chosen X") and Claude confirms the pick with your next F7 or F8. If a
     new choice screen comes first, the card is noted as "X (probably)".
   **Stat Anvil** screens (stat shards with the label "Stat Anvil") are rated with F7 like
   augments, but they are not counted as an augment and don't affect an augment choice you
   deferred. **Empower** screens (HEAVY, POWER, THRASH, DOOM: +20 ability haste and 10% more
   damage on Q, W, E or R; an extra screen, e.g. right after your level 3 augment) are rated
   and followed like augments, and Claude knows your pick, but it doesn't fill one of the 4
   augment slots. If it can't tell, the augment is noted as "unknown". The same goes for picking a card you
   rerolled after the last F7: the coach doesn't know its name, so press F7 after rerolling.
4. **Crit above 100%**: the game never reports more than 100% crit. The coach adds up the crit
   of your items (Riot's data) and of your augments itself, and tells Claude how much is
   wasted (e.g. It's Critical + three crit items = 150%), so it stops recommending crit.
5. **F8** asks for items. Claude knows every recipe, components included (Steel Sigil =
   Cloth Armor + Long Sword + Cloth Armor), and the stats and passives of every finished item
   from Riot's data, so new or changed items (e.g. Hexoptics C44) are weighed like any other.
   It also knows the item limits from the LoL wiki (one item per group: Black Cleaver and
   Serylda's Grudge are both Fatality items), and advice the shop would refuse is left out
   (Claude names one spare item, so you still see three).
   If you have an augment that upgrades an item (Upgrade Death's Dance), that item comes
   next in the advice until you own it. If your
   items, your augments and the enemies' items haven't changed since the last item advice,
   it shows that advice again without asking Claude. Claude also
   gets what you bought in the last 5 minutes and its own previous item advice, so it doesn't
   tell you to sell the item it just had you buy. Buy something while Claude is still
   thinking, and the advice leaves out what you just bought; press F8 again for advice on
   your items as they are now (it doesn't show the old advice again).
6. If you pick an augment that grants a random other augment (e.g. a roll into a random
   Prismatic), the coach saves a screenshot of the chat at the bottom left. With your next F7
   or F8, Claude reads which augment(s) you got (e.g. "Dual Wield", or both augments of
   Transmute: Chaos) and uses them, each with its exact text, from then on.
   Keep the chat in its default bottom-left spot for this.
7. After you respawn the overlay shrinks to one line with your next item.

## Installation (Windows)
1. Install **Python 3.11 or newer** from python.org (tick *Add python.exe to PATH*).
2. Get this folder onto your PC: `git clone https://github.com/timapers/claram`.
3. Install **Claude Code** and log in with your **Claude Pro account**. Open PowerShell and run:
   ```
   irm https://claude.ai/install.ps1 | iex
   claude
   ```
   Choose your Claude subscription when logging in. You can close Claude Code afterwards.
   The coach uses it in the background (`claude -p`).
4. Set League to **Borderless**: Settings → Video → Window Mode → Borderless.
   In Fullscreen no overlay can draw on top of the game.
5. Double-click **`start.bat`**. The first time it installs everything (about 1 minute).

Update later with `git pull`.

## Settings (`config.json`)
| Setting | Meaning |
|---|---|
| `overlay_anchor` | `top-center` (default, centred at the top of the screen), `top-left` (in the top left corner, level with the KDA on the right) or `top-right` (use `overlay_y` 46 to sit just below your KDA and FPS/ms) |
| `overlay_x`, `overlay_y` | Distance from the screen edge (not used with `top-center`) and from the top. `overlay_y` is in pixels on a 1080p screen and scales with your resolution; higher = lower on your screen |
| `overlay_width`, `font_size`, `overlay_opacity` | Size and transparency |
| `claude_model` | `sonnet` (default, lighter on your limits) or `opus`, or a fixed version such as `claude-opus-5-5` |
| `effort` | `low` = fastest (default), `medium`/`high` = more thorough but slower |
| `effort_dead` | `medium` (default): used instead of `effort` when you have the time: for the first augment choice, and while you stay dead for at least 20 more seconds. Set it to the same as `effort` to turn this off |
| `game_plan` | `true` (default): skill order on the loading screen, and the strong augments for your champion; `false` = only on F7/F8 |
| `hotkey_augments`, `hotkey_items`, `hotkey_toggle` | F1 to F24 |
| `save_screenshots` | Keep the screenshots Claude read in the game log (useful when something goes wrong) |
| `dry_run` | Test without Claude: fake advice |

## Game log
While you play, the coach keeps a log per game in `logs/games/<date>-<time>-<champion>/`,
to improve the coach afterwards:

| File | What |
|---|---|
| `events.jsonl` | Everything that happened: level-ups (augment screens at 3, 7, 11 and 15), items bought and sold, deaths, hotkeys, what Claude was asked and answered (and how fast), the choice screens with card positions, every click with the measured values, picks, rerolls, errors |
| `start.json`, `end.json` | Raw game data at the start and just before the end (final items, KDA, levels) |
| `snapshots.jsonl` | Raw game data every minute |
| `shot-*.jpg`, `chat-*.jpg` | The screenshots Claude read (with `save_screenshots`) |

If you restart the coach during a game, it continues in the same folder. Everything stays on
your PC; zip the folder of a game to share it.

## Usage of your subscription
Everything goes through your **Claude subscription**; no API key is needed. According to
Anthropic, `claude -p` counts towards your normal limits (5-hour window and weekly limit),
shared with the Claude app. You can see your usage on claude.ai under Settings → Usage.

- Each request gets only what it needs, in a system prompt that stays the same for the whole
  game, so Claude Code caches it:
  - F7 and the game plan: the augment instructions and every augment;
  - F8: the item instructions and the full item list;
  - both: your champion's full kit and short kits of the other 9.
  Each request adds the game state (and a screenshot, at most 1000 px wide), plus about 500
  tokens of answer.
- Only your own key presses cost anything, plus the one game plan on the loading screen:
  typically 4–6 augment ratings and a few item requests per game.
- Default `sonnet` on `low` (about 3.5 s per answer). With time to spare (see
  `effort_dead`) it thinks longer, on `medium`: about 5.5 s for augments, up to 8 s for items.
- When your limit is reached, the overlay shows "subscription usage limit reached".
- An `ANTHROPIC_API_KEY` on your PC is deliberately ignored, so API credit is never used.

## Testing without a game
- Real Claude test with a screenshot of an augment screen (F12 in game):
  `.venv\Scripts\python tools\test_advice.py C:\path\to\screenshot.png`
  - Without a screenshot it asks for items instead.
  - Run it **while a game is running** to use your real game state.
  - Or pass a saved game state: `--state logs\games\<game>\start.json` (or `end.json`).
  - Without a game and without `--state` it uses a **fake** game. Then you only test whether
    Claude reads the cards; the advice won't match your screenshot.
- The whole coach with a fake game: start `tools\mock_live_client.py` and set in `config.json`
  `"live_client_url": "http://127.0.0.1:2999"` and `"dry_run": true`.
- Unit tests: `.venv\Scripts\python -m pip install pytest`, then `.venv\Scripts\python -m pytest tests`

## Rules and risk
- The overlay gives a rating; you choose and buy yourself. Riot forbids apps that make
  decisions for you, and showing augment win rates. Neither is in here.
- The same approach as Porofessor or Blitz: Riot's official local game API plus screenshots.
  For personal use the risk is low, but nobody can guarantee it. Don't distribute this tool
  without registering it with Riot first.

## Known limitations
- The click recognition thresholds are tuned on one real game so far (rerolls change a card
  by 7–17%, an untouched card by 0%). Every
  click is logged in `logs/aram_coach.log` as `Click on card 2: change per card [...] -> picked`.
  Share those lines if it goes wrong, so the thresholds can be adjusted.
- If a pick isn't recognized it's noted as "unknown". Press F7 while the cards are open to
  pick the screen up again.
- Kits and scalings come from the LoL wiki and are cached per patch in `cache/`. If the wiki is
  unreachable, the coach falls back to Riot's data without numbers.
- Every game gets its own folder in `logs/games/` (see below). If Riot ever puts augments
  in the API, you'll see it in `start.json` there and in `logs/aram_coach.log`.
