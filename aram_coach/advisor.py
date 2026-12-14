"""Asks Claude to rate the augment cards on screen, or for the next items."""
from __future__ import annotations

import base64
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time

from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, PrivateAttr

from .champions import Champions
from .items import COMPONENT, Recipes, augment_crit, item_names
from .config import Config
from .game_state import GameState

log = logging.getLogger("aram_coach")


class Pick(BaseModel):
    name: str
    reason: str


class ItemPick(Pick):
    sell: str = ""      # item to sell first to make room (only when the inventory is full)
    buy_now: str = ""   # first item only: what the current gold buys towards it


RATINGS = ("good", "ok", "bad")   # green = take, yellow = probably reroll, red = reroll


class AugmentPick(Pick):
    x: float               # centre of the card in the screenshot, 0 = left, 1 = right
    left: float = -1.0     # left edge of the card (fraction of the screenshot width)
    right: float = -1.0    # right edge of the card
    rating: str = "ok"     # good / ok / bad
    random_augment: bool = False  # grants a random other augment (result shows in the chat)
    effect: str = ""              # short summary of the card text, with its conditions
    reroll_used: bool = False  # the screenshot shows this card's reroll button greyed out
    rerolled: bool = False  # this card was already rerolled (cannot be rerolled again)


class Advice(BaseModel):
    cards_visible: bool
    cards_top: float = 0.2      # top of the cards in the screenshot (0 = top)
    cards_bottom: float = 0.8   # bottom of the cards (without reroll buttons)
    augments: list[AugmentPick]
    items: list[ItemPick]
    gained_augments: list[str] = []  # augments the chat says the player got / has chosen
    stat_anvils: bool = False  # the cards are Stat Anvil shards, not augments
    empower: bool = False      # an extra screen of ability Empower cards (HEAVY, POWER, ...)
    skill_order: str = ""     # game plan only: which abilities to max, first points
    strong_augments: list[str] = []  # once per game: the augments in the pool strong for you
    _late_game: bool = PrivateAttr(default=False)  # build swaps for a finished build
    _plan: bool = PrivateAttr(default=False)       # the game plan from the loading screen

    @property
    def late_game(self) -> bool:
        return self._late_game

    @property
    def plan(self) -> bool:
        return self._plan


class AdviceError(Exception):
    pass


SCHEMA = {
    "type": "object",
    "properties": {
        "cards_visible": {"type": "boolean"},
        "cards_top": {"type": "number"},
        "cards_bottom": {"type": "number"},
        "augments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "reason": {"type": "string"},
                               "x": {"type": "number"},
                               "left": {"type": "number"}, "right": {"type": "number"},
                               "rating": {"type": "string", "enum": list(RATINGS)},
                               "random_augment": {"type": "boolean"},
                               "effect": {"type": "string"},
                               "reroll_used": {"type": "boolean"}},
                "required": ["name", "reason", "x", "left", "right", "rating", "random_augment",
                             "effect", "reroll_used"],
                "additionalProperties": False,
            },
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "reason": {"type": "string"},
                               "sell": {"type": "string"}, "buy_now": {"type": "string"}},
                "required": ["name", "reason", "sell", "buy_now"],
                "additionalProperties": False,
            },
        },
        "gained_augments": {"type": "array", "items": {"type": "string"}},
        "stat_anvils": {"type": "boolean"},
        "empower": {"type": "boolean"},
        "skill_order": {"type": "string"},
        "strong_augments": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["cards_visible", "cards_top", "cards_bottom", "augments", "items", "gained_augments",
                 "stat_anvils", "empower", "skill_order", "strong_augments"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
You are a coach for League of Legends ARAM: Mayhem, watching along in a small overlay \
with an experienced player. The player wants to play, not read: be extremely brief.

About ARAM: Mayhem
- ARAM on the Howling Abyss, with augments. Choice screens at the start (level 3) and at \
levels 7, 11 and 15 (some Headliners give extra screens or 4 options).
- Each screen shows 3 augments (sometimes 4) of the same tier: Silver, Gold or Prismatic. \
Each card can be rerolled once into another augment of the same tier.
- No runes; some keystone effects exist as augments. No Exhaust.
- There are Mayhem-specific items and Stat Bonus anvils.
- The player has 6 item slots. Gold keeps coming, so late in the game the inventory fills up \
and items have to be sold to buy better ones (selling returns part of the price).

You get the game state (your champion, stats, items and slots, allies, enemies with their \
items and KDA). The player asks either to rate the augment cards (with a screenshot of the \
middle of the screen) or for the next items (no screenshot). On the loading screen the \
coach asks once for a GAME PLAN: the skill order and the opening items, so the player \
knows the plan before the game starts.

What you return
- cards_visible: true only if the screenshot clearly shows augment cards to choose from.
- augments: if cards are visible, ALL offered cards, best first, with the name exactly as \
on the card. x = horizontal position of the centre of that card in the screenshot \
(0 = left edge, 1 = right edge); left / right = the left and right edge of the card itself, \
as precisely as you can (the player's clicks are matched to these). Otherwise an empty list.
- cards_top / cards_bottom: vertical position of the top and bottom of the cards \
themselves (without reroll or other buttons), as a fraction of the screenshot height \
(0 = top, 1 = bottom). Without cards: 0 and 0.
- rating (per card): each card can be rerolled once; the player then loses it and gets a \
random other augment of the same tier. So don't just pick the best card on screen: weigh \
every card against the POOL, what a reroll and the later screens can bring (the request \
lists the augments in the pool that are strong for this player, per tier, with their share \
of the tier). A reroll is a gamble: that share of the time a strong augment, otherwise \
usually something average or weak for this champion. Rate each card on its own:
  - "good": as good as the strong augments of its tier for this player (or better): keep;
  - "ok": usable, but below the strong ones of its tier: probably reroll, more so when that \
tier holds many strong augments for this player; keep it when few are strong or its \
reroll is used;
  - "bad": poor fit, worse than an average reroll: definitely reroll.
  The same card gets the same rating whatever lies next to it: a strong card stays "good" \
when a stronger one shows up after a reroll. Several cards may share a rating (e.g. three \
times "good"). With the Headliner Command Line (Hacked Rerolls) a rerolled card goes up a \
tier: be stricter then.
- Think ahead too: the remaining screens (levels 7, 11 and 15) draw from the same pool. A \
card that works with several strong augments of the pool, or with the build the player is \
heading for, is worth more; one that blocks or duplicates what likely later picks give is \
worth less. Don't count on one specific later augment.
- strong_augments: only when the request asks for it, otherwise an empty list. Every \
augment from the augment list at the end that would be a strong ("good") pick for THIS \
champion in THIS game (kit, likely build, enemies, allies), all tiers, exact names: \
roughly the best tenth to fifth of each tier.
- effect (per card): an EMPTY string when the card is in the augment list at the end (its \
exact text is known). Only for a card that is not in that list: what it does, taken from \
the card text, at most 20 words. Always copy conditions and rewards exactly: which items \
to buy or own, what you get for it (e.g. "Quest: own Rabadon's Deathcap and Zhonya's \
Hourglass, get Wooglet's Witchcap").
- reroll_used (per card): true if the reroll button just below that card is greyed out \
(gray, dimmed: this card was already rerolled and cannot be rerolled again); false if the \
button is gold/active. A card whose reroll is used can only be taken or left: rate it \
against the other cards, not against "a random reroll".
- random_augment (per card): true if the card grants a random other augment (e.g. a \
"roll" into a random Prismatic, or a transmute). The game then reports in the chat which \
augment the player got. Otherwise false.
- gained_augments: only when a chat screenshot is included: the exact names of the \
augments the chat says the PLAYER (their own champion, not an ally) just got: "has \
chosen X" lines and "<random augment> transformed into X" lines (a transmute can give \
two). Each augment once. Otherwise an empty list.
- stat_anvils: true if the cards on the screenshot are Stat Anvil shards (the small label \
"Stat Anvil" under the name, a single stat like "+20% Omnivamp") instead of augments. \
Rate them the same way (they are not augments and don't count as an augment pick). \
Otherwise false.
- empower: true if the cards are ability Empower cards: a name in capitals (HEAVY = Q, \
POWER = W, THRASH = E, DOOM = R, the Pentakill augments), the text "Empower <ability \
name>!" and the ability's key under the icon (it follows the player's keyboard: [A] and \
[Z] are Q and W on AZERTY). An extra screen besides the 4 augment screens; it doesn't \
fill an augment slot. Rate the cards like augments (which ability gains most from 20 \
ability haste and 10% more damage, healing and shielding; check which abilities already \
have such an augment) and fill each card's effect, e.g. "Q Dark Sphere: +20 ability \
haste, +10% damage". Otherwise false.
- items: (only when asked) the next 3 items in buy order, taking into account what the \
player already has, their augments and the enemies (e.g. anti-heal against lots of \
healing, armor against lots of AD, MR against lots of AP, tenacity against lots of CC). \
Use the exact item names from the list below: ONLY those can be bought on ARAM (e.g. \
Guardian Angel cannot). No items the player already has.
- boots: if the player has no tier-2 boots yet, include the best ones for THIS game, \
usually as the 1st or 2nd item (e.g. Berserker's Greaves for attack speed, Plated Steelcaps \
vs mostly auto-attack damage, Mercury's Treads vs lots of CC or magic damage, Sorcerer's \
Shoes for mages, Ionian Boots of Lucidity for ability haste). Basic Boots in the inventory: \
upgrade them soon. Only skip boots for a champion that can't or barely needs them \
(e.g. Cassiopeia).
- sell (per item): if buying that item needs a free slot and the inventory is full (or \
will be full after the earlier items in your list), the exact name of the item to sell \
for it; otherwise an empty string. Sell the item that adds least now: first starter \
items (Doran's, Guardian's), then the weakest item for this game; boots only very late \
and only if the upgrade is clearly worth more. Never sell boots whose defense this game \
needs: Plated Steelcaps while most enemy damage is physical auto attacks, Mercury's Treads \
vs lots of CC or magic damage; selling boots also costs a lot of movement speed. Never \
sell an item a quest augment still needs. If nothing is worth replacing, say so in the \
reason of a single item.
- buy_now (first item only; empty for the others): what the player's current gold buys \
towards that item right now, using the prices and recipes in the lists below: the item \
itself if the gold covers it (components the player already owns lower the price); \
otherwise the most useful component(s) of its recipe that fit in the gold together \
(e.g. "Noonquiver", or "B. F. Sword + Long Sword"); empty if not even a component fits. \
In the late game: only if the gold plus the sell value of the sold item covers the swap.
- LATE GAME (only when the request says so: inventory full of finished items, usually all \
augments picked): the player \
does not want the standard next items but the finished build optimized for THIS game. Look \
at the whole build together with the player's augments (items that amplify an augment, \
e.g. Sheen items with Spellblade Echo, are worth more; never sell an item a quest augment \
needs or that an augment turns into something stronger), against the enemies (damage \
types, healing, shields, CC, dive, tanks, burst vs sustained damage) and next to the \
allies (what they already cover: anti-heal, armor shred, frontline, peel). Return the swaps worth making, most impactful first, each \
with sell = the current item it replaces: the weakest item for this matchup, not just the \
cheapest. Fewer than 3 is fine. If the build is already right, return a single entry with \
name "Keep build", sell empty, and the reason.
- skill_order: only for the GAME PLAN request, otherwise an empty string. Which basic \
ability to max first, second and third, for THIS champion in THIS matchup (use the kit's \
ratios and cooldowns per rank, and the augment-free core build), plus the first points: \
ARAM: Mayhem starts at level 3, so name the three points to put in right away. R whenever \
it can be leveled, unless the kit says otherwise. Format, at most 14 words: \
"max Q > E > W · start Q, E, W · R at 6/11/16", optionally one short reason after " · " \
(e.g. "Q is your poke vs 4 ranged").
- Consistency (item requests): when your previous item advice is given, stick to it \
unless something changed since (enemy items, augments, the player keeps dying to \
something new). Never tell the player to sell an item listed as bought recently, unless \
the build is clearly wrong for this game; then say why in the reason.
- reason for augments: English, at most 6 words, concrete (e.g. "sustain vs 3 assassins", \
"synergy with your on-hit", "reroll: Gold has many for you").
- reason for items: English, at most 10 words: why, or in which situation (e.g. "first: \
anti-heal vs Soraka and Vlad", "if Zed keeps snowballing", "later, more teamfight burst").
- In reasons, only champions under ENEMIES are opponents ("vs X", "shreds X", "X's burst"): \
never name an ally as a target or threat (e.g. a Dr. Mundo on your team is no reason for \
Blade of The Ruined King).

Rules
- You give a rating; the player decides.
- Never mention win rates or percentages.
- Look at the allies' items too: don't duplicate what the team already covers (e.g. a \
second anti-heal) unless it clearly helps.
- Weigh in this order: synergy with the kit (use the scalings: AP, AD or HP scaling, \
on-hit, ability spam...) and with the augments and items the player already has; then \
the enemy composition; then the team composition.
- For every augment, first check whether the kit ALREADY has that effect. An augment that \
gives what the champion already has on its own is nearly worthless and gets "bad". \
Examples: "abilities can crit" on Gangplank (Q and the barrels already crit; R is magic \
damage with a low ratio), extra on-hit for a champion without auto attacks, or mana \
effects for a champion without mana. Also check which part of the kit the effect really \
hits (which damage type, which ratios). It only counts as the same when it is about as big \
and lasts about as long: compare the numbers. Untargetable only while dashing or rewinding \
(e.g. Ekko's R, a fraction of a second) is NOT invulnerability for 2 seconds after it, so \
"Can't Touch This" on Ekko adds a lot; one short shield is not a shield on every cast.
- Make every augment concrete for THIS player: take its exact values from the augment list \
at the end (LoL wiki; if the card on screen shows different numbers, the card is newer and \
wins), the kit's exact ratios and the player's current stats (AD, AP, HP, attack speed, \
crit, ability haste) and level. Work out roughly what it adds now (e.g. "+30% AP" with \
250 AP = +75 AP; an on-hit of 20 (+10% AP) per auto at 1.4 attacks per second; a shield \
of 10% max HP with 2400 HP = 240) and how it grows with the expected build and levels, and \
compare that with what the other cards add. A big number on a stat the champion barely \
scales with is worth little; a modest bonus to its main ratio can be worth a lot. \
Headliner augments (e.g. Pentakill's HEAVY/POWER/THRASH/DOOM for Q/W/E/R) work on the \
player's own ability: use that ability's exact numbers from the kit.
- An augment that upgrades an item (e.g. Upgrade Death's Dance) does nothing until the \
player owns that item: in the item advice, that item comes next (only tier-2 boots before \
it), unless it really doesn't fit.
- If an augment the player already has asks to buy or own certain items (e.g. a quest that \
gives a better item), plan those items into the item advice unless they really don't fit. \
Say in the reason that it's for the quest and what it gives. When rating such an augment, \
consider how well those items suit the champion.
- Augments that are strong together (a set, or effects that amplify each other) may weigh \
heavily.
- Crit chance caps at 100%. The stats in the game state never show more than 1.00, so when \
a "Crit:" line is given, use that real total (items + augments). Crit above 100% is wasted: \
don't recommend items for their crit then (crit items still worth it for other stats, e.g. \
Infinity Edge's crit damage, are fine), suggest swapping an item bought mostly for crit, \
and count a crit-granting augment's crit as worth nothing.
"""


RECENT_BUY_S = 300.0     # an item bought less than 5 minutes ago (game time) is "recent"
MAX_AUGMENT_CHARS = 500  # per augment in the list (a few have long ability texts)


def _augment_list(augments: dict[str, str]) -> str:
    """Compact: '- Firebrand [G]: Basic attacks ...' (tier S/G/P/H, notes left out)."""
    lines = []
    for name, text in sorted(augments.items()):
        tier, _, desc = text.partition(": ")
        desc = desc.split(" Notes: ")[0]
        if len(desc) > MAX_AUGMENT_CHARS:
            desc = desc[:MAX_AUGMENT_CHARS].rsplit(" ", 1)[0] + " ..."
        lines.append(f"- {name} [{tier[:1]}]: {desc}")
    return "\n".join(lines)


def _build_system(items: list[str], patch: str, augments: dict[str, str] | None = None,
                  limits: dict[str, list[str]] | None = None) -> str:
    finished = [line for line in items if not line.startswith(COMPONENT)]
    components = [line[len(COMPONENT):].replace(" | from ", " = ")
                  for line in items if line.startswith(COMPONENT)]
    item_block = "\n".join(finished) if finished else "(item list unavailable; use your own knowledge)"
    text = f"{SYSTEM_PROMPT}\nAll finished items on ARAM (patch {patch}), price and recipe:\n{item_block}"
    if components:
        text += "\n\nComponents (price = recipe): " + ", ".join(components)
    if limits:
        text += ("\n\nItem limits: the player can hold only ONE item of each group below (the "
                 "shop refuses a second one; a component counts too, unless it builds into the "
                 "item). Never advise an item of a group the player already holds an item of, "
                 "unless that same advice sells the held one; never advise two items of one "
                 "group:\n" + "\n".join(f"- {g}: {', '.join(names)}" for g, names in sorted(limits.items())))
    if augments:
        text += ("\n\nAll ARAM: Mayhem augments with their exact values (LoL wiki; tier S = "
                 "Silver, G = Gold, P = Prismatic, H = headliner; \"X to Y\" = grows with level; "
                 "\"(melee) / (ranged)\" = value per attack type):\n" + _augment_list(augments))
    return text


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


class AugmentBook:
    """The exact augment texts from the wiki, found by name (small differences allowed)."""

    def __init__(self, augments: dict[str, str] | None):
        self.augments = augments or {}
        self.index = {_norm(name): name for name in self.augments}
        for name in self.augments:  # "Pentakill: DOOM" can also be found as "DOOM"
            if ":" in name:
                self.index.setdefault(_norm(name.split(":", 1)[1]), name)

    def find(self, name: str) -> str | None:
        key = _norm(re.sub(r"\s*\(.*\)$", "", name))  # "Dual Wield (via Prismatic Roll)"
        if not key:
            return None
        if key in self.index:
            return self.index[key]
        close = difflib.get_close_matches(key, self.index, n=1, cutoff=0.85)
        return self.index[close[0]] if close else None

    def describe(self, name: str) -> str | None:
        """Full text, notes included."""
        found = self.find(name)
        return f"{found} ({self.augments[found]})" if found else None


@dataclass
class ChatShot:
    """The chat at the bottom left, grabbed just after a pick."""
    jpeg: bytes
    card: str            # the card that was picked, or probably picked
    random: bool = True  # the card grants random augment(s); else: confirm a probable pick


def _clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _image(jpeg: bytes) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(jpeg).decode("ascii")}}


class Advisor:
    def __init__(self, cfg: Config, items: list[str], patch: str, champions: Champions | None = None,
                 augments: dict[str, str] | None = None, item_crit: dict[str, float] | None = None,
                 item_limits: dict[str, list[str]] | None = None):
        self.cfg = cfg
        self.item_crit = item_crit or {}  # item name -> crit chance (0.25 = 25%)
        # item name -> its limit group (only one item per group, e.g. Fatality)
        self.limit_of = {n: g for g, names in (item_limits or {}).items() for n in names}
        self.system = _build_system(items, patch, augments, item_limits)
        self.book = AugmentBook(augments)
        self.allowed = item_names(items)  # empty = no list (offline): don't filter
        self.recipes = Recipes(items)
        self.champions = champions
        self._kits_key: tuple[str, ...] = ()
        self._kits_text = ""
        # Per thread: F7 may run while the game plan is still on its way, and each writes
        # its own question and answer to the game log.
        self._call = threading.local()
        self.last_items: tuple[float, str] | None = None  # (game time, previous item advice)
        # The augments of the pool that are strong for you this game (asked once per game).
        self.strong: list[str] = []

    def reset(self) -> None:
        self._kits_key = ()
        self.last_items = None
        self.strong = []

    def set_strong(self, names: list[str]) -> None:
        """Keep the strong augments: exact names from the augment list, each once."""
        out = []
        for name in names:
            found = self.book.find(name) if self.book.augments else name.strip()
            if found and found not in out:
                out.append(found)
        self.strong = out

    def pool_text(self, owned: list[str] | None) -> str:
        """What a reroll or a later screen can bring, per tier: the strong augments for this
        player and their share of the tier. Owned augments don't come again."""
        if not self.strong:
            return ("Augment pool: no shortlist for this game yet. Judge what a reroll or a later "
                    "screen can bring from the augment list yourself (same tier).")
        mine = {self.book.find(o) or o for o in owned or []}
        tiers: dict[str, list[str]] = {}
        for name in self.book.augments:
            if name not in mine:
                tiers.setdefault(self.book.augments[name].split(":", 1)[0], []).append(name)
        lines = ["Augment pool (a reroll gives a random other augment of the card's tier; the "
                 "later screens draw from it too). Strong for this player:"]
        listed = set()
        for tier, names in tiers.items():
            strong = [n for n in self.strong if n in names]
            listed.update(strong)
            if strong:
                lines.append(f"- {tier}: {len(strong)} of {len(names)} "
                             f"({len(strong) / len(names):.0%}): {', '.join(strong)}")
            else:
                lines.append(f"- {tier}: none of {len(names)}")
        rest = [n for n in self.strong if n not in listed and n not in mine]
        if rest:  # no augment list (wiki offline): tiers unknown
            lines.append("- " + ", ".join(rest))
        return "\n".join(lines)

    def history_text(self, state: GameState, bought: dict[str, float] | None) -> str:
        """What the player bought lately and what you advised last time: against advice
        that flips (buy Death's Dance, three minutes later: sell Death's Dance)."""
        lines = []
        recent = [(n, t) for n, t in (bought or {}).items()
                  if n in state.me.items and state.game_time - t < RECENT_BUY_S]
        if recent:
            lines.append("Bought recently: " + ", ".join(
                f"{n} ({_clock(state.game_time - t)} ago)" for n, t in sorted(recent, key=lambda x: x[1])))
        if self.last_items:
            t, text = self.last_items
            lines.append(f"Your previous item advice ({_clock(state.game_time - t)} ago): {text}")
        return "\n".join(lines)

    # The last question, Claude's answer before any clean-up, and the token usage, of the
    # request made in this thread (for the game log).
    last_request = property(lambda self: getattr(self._call, "request", ""),
                            lambda self, v: setattr(self._call, "request", v))
    last_answer = property(lambda self: getattr(self._call, "answer", {}),
                           lambda self, v: setattr(self._call, "answer", v))
    last_usage = property(lambda self: getattr(self._call, "usage", {}),
                          lambda self, v: setattr(self._call, "usage", v))

    def kits_text(self, state: GameState) -> str:
        """Kits of all 10 champions; stays the same for the whole game (so it can be cached)."""
        names = (state.me.champion, *[p.champion for p in state.allies], *[p.champion for p in state.enemies])
        if self.champions is None:
            return ""
        if names != self._kits_key:
            def block(title: str, champs) -> str:
                kits = [self.champions.kit(c) or f"{c}: (kit unknown, use your own knowledge)" for c in champs]
                return f"{title}\n" + "\n".join(kits)
            self._kits_text = "\n\n".join([
                "Kits in this game (current patch, scalings from the LoL wiki; if a number is "
                "missing, fill it in from your own knowledge):",
                block("YOUR CHAMPION", [state.me.champion]),
                block("ALLIES", [p.champion for p in state.allies]),
                block("ENEMIES", [p.champion for p in state.enemies]),
            ])
            self._kits_key = names
        return self._kits_text

    def upgrades_text(self, state: GameState, owned: list[str] | None) -> str:
        """An 'Upgrade X' augment only pays off once you own X: say so with every item
        request until it's bought."""
        lines = []
        for aug in owned or []:
            targets = self.recipes.upgrade_target(aug)
            if not targets or any(t in state.me.items for t in targets):
                continue
            what = targets[0] if len(targets) == 1 else "one of " + ", ".join(targets)
            lines.append(f"Augment {aug} upgrades {what}, but the player doesn't own it yet: "
                         "it only pays off once bought, so make it the next finished item "
                         "(only tier-2 boots may come first), unless it really doesn't fit.")
        return "\n".join(lines)

    def _owned_text(self, owned: list[str] | None) -> str:
        """The player's augments, each with its full exact text (they matter all game long)."""
        if not owned:
            return "Augments the player already has: none yet"
        lines = ["Augments the player already has"
                 + (" ('unknown' = picked but not recognized)" if "unknown" in owned else "") + ":"]
        for name in owned:
            exact = self.book.describe(name)
            lines.append(f"- {name}" + (f" | exact: {exact}" if exact else ""))
        return "\n".join(lines)

    def crit_text(self, state: GameState, owned: list[str] | None) -> str:
        """The real crit total (the API caps it at 100%), when it matters: an augment gives
        crit, or the items alone get near the cap. Empty otherwise."""
        items = [(n, self.item_crit[n]) for n in state.me.items if self.item_crit.get(n)]
        augs = []
        for entry in owned or []:
            name = re.sub(r"\s*\(.*\)$", "", entry).strip()
            found = self.book.find(entry)
            text = self.book.augments[found] if found else entry[len(name):]
            crit = augment_crit(text)
            if crit:
                augs.append((name, crit))
        total = sum(c for _, c in items) + sum(c for _, c in augs)
        shown = float(state.stats.get("critChance") or 0.0)
        parts = ", ".join(f"{n} {c:.0%}" for n, c in items + augs)
        if shown > total + 0.02 and (shown >= 0.75 or augs):
            # The game counts crit we don't know of (an augment whose pick was missed, or a
            # champion passive): the game's number is the floor, at 100% the real total may be
            # higher.
            source = (f"the items and augments listed give only {total:.0%} ({parts or 'none'}); "
                      f"the other {shown - total:.0%}+ comes from something not listed (an augment "
                      "missing from the list, or the champion's passive)")
            if shown >= 1.0 - 1e-6:
                return (f"Crit: the game shows 100%, the cap; {source}. So at least at the cap: "
                        "more crit adds nothing, and an item bought mostly for crit can be swapped.")
            return (f"Crit: {shown:.0%} as the game shows it; {source}. {1 - shown:.0%} below the "
                    "100% cap: only that much more crit is useful.")
        if not total or (not augs and total < 0.75):
            return ""
        if total > 1.0 + 1e-6:
            verdict = (f"the cap is 100%, so {total - 1:.0%} is WASTED: more crit adds nothing, "
                       "and an item bought mostly for crit can be swapped")
        elif total >= 1.0 - 1e-6:
            verdict = "exactly at the 100% cap: more crit adds nothing"
        else:
            verdict = f"{1 - total:.0%} below the 100% cap: only that much more crit is useful"
        return f"Crit: {total:.0%} in total ({parts}); {verdict}."

    def limits_text(self, state: GameState) -> str:
        """Which limit groups the player's items already fill (e.g. Black Cleaver: no
        Serylda's Grudge). Empty if none."""
        held = []
        for item in dict.fromkeys(state.me.items):
            group = self.limit_of.get(item)
            if not group:
                continue
            upgrades = set(self.recipes.built_from(item))
            others = [n for n, g in self.limit_of.items()
                      if g == group and n != item and n not in upgrades and n in self.recipes.finished]
            if others:
                held.append(f"{item} ({group}: no {', '.join(sorted(others))}"
                            + (f"; it can still become {', '.join(sorted(upgrades))}" if upgrades else "")
                            + ")")
        if not held:
            return ""
        return ("Item limits the player's items already fill (only one item per group; to get "
                "another one of a group, the held one must be sold in the same advice): "
                + "; ".join(held) + ".")

    def _limit_conflicts(self, advice: Advice, state: GameState) -> list[str]:
        """Advised items the shop would refuse: a second item of a limit group (Black
        Cleaver held -> no Serylda's Grudge), unless the advice sells the held one, or the held
        one is a component that builds into it."""
        sold = {s.strip().lower() for p in advice.items for s in re.split(r",| and ", p.sell) if s.strip()}
        taken: dict[str, str] = {}  # group -> item already held or advised
        for item in state.me.items:
            group = self.limit_of.get(item)
            if group and item.lower() not in sold:
                taken.setdefault(group, item)
        bad = []
        for pick in advice.items:
            group = self.limit_of.get(pick.name)
            if not group:
                continue
            holder = taken.get(group)
            if holder and holder != pick.name and pick.name not in self.recipes.built_from(holder):
                bad.append(f"{pick.name} (holds {holder})")
                continue
            taken[group] = pick.name
        return bad

    def _user_content(self, state: GameState, screenshot: bytes | None,
                      owned: list[str] | None = None,
                      rerolled: list[int] | None = None,
                      chat: ChatShot | None = None,
                      plan: bool = False, bought: dict[str, float] | None = None,
                      earlier: dict[str, tuple[str, str]] | None = None) -> list[dict]:
        parts = [f"Game state:\n{state.summary()}", self._owned_text(owned)]
        crit = self.crit_text(state, owned)
        if crit:
            parts.append(crit)
        if not screenshot and not plan:
            limits = self.limits_text(state)
            if limits:
                parts.append(limits)
            history = self.history_text(state, bought)
            if history:
                parts.append(history)
            upgrades = self.upgrades_text(state, owned)
            if upgrades:
                parts.append(upgrades)
        if screenshot and not plan:
            parts.append(self.pool_text(owned))
            if earlier:
                parts.append("Rated before on this same screen (a card still there was not rerolled; "
                             "keep its rating, the new cards next to it don't change it): "
                             + "; ".join(f"{n} = {r} ({why})" for n, (r, why) in earlier.items()))
        if screenshot and rerolled:
            pos = ", ".join(_ordinal(i + 1) for i in sorted(rerolled))
            parts.append(f"Seen being rerolled on this screen (cannot be rerolled again): "
                         f"the {pos} card from the left. The greyed-out buttons on the "
                         "screenshot count too.")
        if plan:
            parts.append("Request: GAME PLAN (loading screen: stats, gold and levels are not loaded "
                         "yet, ignore those numbers). Give skill_order, and in items the opening "
                         "build for this matchup: up to 4 items in buy order (boots per the boots "
                         "rule), with buy_now on the first = what to buy first with the starting "
                         "gold. augments empty. Also fill strong_augments for this game.")
        elif screenshot:
            parts.append("Request: AUGMENTS. Read and rate the augment cards on the screenshot. "
                         "Leave items EMPTY. If no cards are visible, set cards_visible to false."
                         + ("" if self.strong else " Also fill strong_augments for this game "
                            "(there is no shortlist yet), and use it for the ratings."))
        elif state.me.build_finished:
            parts.append(f"Request: ITEMS - LATE GAME ({len(owned or [])} augments, inventory "
                         "full of finished items). Optimize the finished build for the player's augments, these enemies and these allies: the "
                         "swaps worth making (augments empty), or \"Keep build\".")
        elif state.me.slots_used >= 6:
            parts.append("Request: ITEMS - INVENTORY FULL, STILL BUILDING (not late game yet: "
                         f"{', '.join(state.me.small_items)} still to replace). Give the next "
                         "finished items (augments empty), tuned to the augments the player "
                         "already has. For each, sell = the component or starter item to sell "
                         "for room (never one that is part of that item's recipe: it gets used "
                         "up when buying), or empty if buying frees a slot itself.")
        else:
            parts.append("Request: ITEMS. Give only the next items (augments empty), tuned to the "
                         "augments the player already has.")
        content: list[dict] = []
        if screenshot:
            content.append(_image(screenshot))
        if chat:
            content.append(_image(chat.jpeg))
            img = "Second" if screenshot else "Only"
            if chat.random:
                parts.append(f"{img} image: the chat at the bottom left, just after the player "
                             f"({state.me.champion}) picked '{chat.card}', an augment that grants "
                             "random augment(s). Put every augment the chat says the player got in "
                             "gained_augments (exact names), or an empty list if you can't see it. "
                             "Also use those augments for the advice.")
            else:
                parts.append(f"{img} image: the chat at the bottom left, just after the player "
                             f"({state.me.champion}) probably picked '{chat.card}' (not sure). Put "
                             "the augment(s) the chat says the player has chosen or got in "
                             "gained_augments (exact names), or an empty list if the chat shows no "
                             "such line for the player.")
        content.append({"type": "text", "text": "\n\n".join(parts)})
        return content

    def advise(self, state: GameState, screenshot: bytes | None,
               owned: list[str] | None = None, rerolled: list[int] | None = None,
               chat: ChatShot | None = None, plan: bool = False,
               bought: dict[str, float] | None = None,
               earlier: dict[str, tuple[str, str]] | None = None) -> Advice:
        """With a screenshot: rate the augment cards. Without: the next items. plan: the game
        plan on the loading screen (skill order + opening items). bought: finished items with
        the game time they were bought. earlier: the ratings of the cards on this same screen
        before a reroll (name -> rating, reason); a card still there keeps its rating."""
        content = self._user_content(state, None if plan else screenshot, owned, rerolled, chat,
                                     plan, bought, earlier)
        self.last_request, self.last_answer, self.last_usage = content[-1]["text"], {}, {}
        if self.cfg.dry_run:
            advice = _fake_advice(state, screenshot is not None and not plan)
            if plan:
                advice.skill_order = "max Q > E > W · start Q, E, W · R at 6/11/16"
            if plan or (screenshot is not None and not self.strong):
                advice.strong_augments = sorted(self.book.augments)[:3] or ["Testaugment A"]
            if chat:
                advice.gained_augments = ["Testprismatic"] if chat.random else [chat.card]
        else:
            advice = self._call_claude_code(state, content)
        self.last_answer = advice.model_dump()
        advice.augments = advice.augments[:4]
        for pick in advice.augments:
            if pick.rating not in RATINGS:
                pick.rating = "ok"
        if earlier and screenshot and not plan:
            _keep_ratings(advice, earlier)
        # Mark cards that were already rerolled (position = order from the left).
        by_x = sorted(range(len(advice.augments)), key=lambda i: advice.augments[i].x)
        for pos, i in enumerate(by_x):
            pick = advice.augments[i]
            pick.rerolled = bool(rerolled and pos in rerolled) or pick.reroll_used
        if screenshot and not plan:
            advice.items = []
        advice._plan = plan
        if not plan:
            advice.skill_order = ""
        if (plan or screenshot) and not self.strong and advice.strong_augments:
            self.set_strong(advice.strong_augments)
            log.info("Strong augments in the pool for this game: %s", self.strong)
        advice.skill_order = advice.skill_order.strip()
        advice._late_game = screenshot is None and not plan and state.me.build_finished
        if self.allowed:
            dropped = [p.name for p in advice.items
                       if p.name.lower() != "keep build" and p.name.lower() not in self.allowed]
            if dropped:
                log.warning("Advice named items that don't exist on ARAM, left out: %s", dropped)
                advice.items = [p for p in advice.items if p.name not in dropped]
        if self.limit_of and advice.items:
            refused = self._limit_conflicts(advice, state)
            if refused:
                log.warning("Advice named items the shop would refuse (item limit), left out: %s",
                            refused)
                names = {r.split(" (holds ")[0] for r in refused}
                advice.items = [p for p in advice.items if p.name not in names]
        advice.items = advice.items[:4 if plan else 3]
        for i, pick in enumerate(advice.items):
            if pick.sell.strip().lower() in ("", "none", "-", "nothing"):
                pick.sell = ""
            if i > 0 or pick.buy_now.strip().lower() in ("", "none", "-", "nothing"):
                pick.buy_now = ""
        advice.gained_augments = list(dict.fromkeys(
            n.strip() for n in advice.gained_augments if n.strip()))[:3] if chat else []
        if not screenshot or plan:
            advice.stat_anvils = advice.empower = False
        if advice.items and (screenshot is None or plan):
            self.last_items = (state.game_time, ", ".join(
                f"{p.name} (sell {p.sell})" if p.sell else p.name for p in advice.items))
        return advice

    # -- through Claude Code (your Claude Pro/Max subscription) ------------------
    def _claude_exe(self) -> str:
        exe = self.cfg.claude_path or shutil.which("claude")
        if not exe:
            raise AdviceError("Claude Code not found (see README)")
        return exe

    def _system_file(self, state: GameState) -> Path:
        """Instructions + item list + kits of this game in one fixed system prompt.

        It stays identical for the whole game, so Claude Code can cache it: each request
        only adds the game state (+ screenshot) as new input.
        """
        text = f"{self.system}\n\n{self.kits_text(state)}".strip()
        path = Path(__file__).resolve().parent.parent / "cache" / "system-prompt.txt"
        path.parent.mkdir(exist_ok=True)
        if not path.exists() or path.read_text("utf-8") != text:
            path.write_text(text, encoding="utf-8")
        return path

    def _call_claude_code(self, state: GameState, content: list[dict]) -> Advice:
        """One non-interactive Claude Code call (`claude -p`), signed in with your subscription.

        No tools, no session history, no project settings: just this question.
        """
        cmd = [
            self._claude_exe(), "-p",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(SCHEMA),
            "--system-prompt-file", str(self._system_file(state)),
            "--tools", "", "--model", self.cfg.claude_model, "--effort", self.cfg.effort,
            "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
            "--setting-sources", "",
        ]
        message = {"type": "user", "message": {
            "role": "user", "content": content}}
        # Without these variables Claude Code uses your subscription instead of API credit.
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        workdir = Path(__file__).resolve().parent.parent / "cache"
        workdir.mkdir(exist_ok=True)
        # No console window and a lower priority, so the game comes first.
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                 if sys.platform == "win32" else 0)
        try:
            proc = subprocess.run(cmd, input=json.dumps(message) + "\n", capture_output=True,
                                  text=True, encoding="utf-8", env=env, cwd=workdir,
                                  timeout=60, creationflags=flags)
        except subprocess.TimeoutExpired as e:
            raise AdviceError("Claude Code did not answer in time") from e
        except OSError as e:
            raise AdviceError("Claude Code could not start") from e

        result = None
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "result":
                result = event
        if result is None:
            err = (proc.stderr or proc.stdout or "").strip().splitlines()
            hint = err[-1][:120] if err else f"exit code {proc.returncode}"
            if "login" in hint.lower() or "auth" in hint.lower():
                raise AdviceError("not signed in: run 'claude' and log in")
            raise AdviceError(f"Claude Code: {hint}")
        if result.get("is_error"):
            status = result.get("api_error_status")
            text = str(result.get("result") or "")
            if status == 429 or "limit" in text.lower():
                raise AdviceError("subscription usage limit reached")
            if status in (401, 403):
                raise AdviceError("not signed in: run 'claude' and log in")
            raise AdviceError(f"Claude Code error: {text[:80] or status}")
        self.last_usage = result.get("usage") or {}
        data = result.get("structured_output")
        if data is None:
            try:
                data = json.loads(result.get("result") or "")
            except ValueError as e:
                raise AdviceError("unreadable answer") from e
        try:
            return Advice.model_validate(data)
        except ValueError as e:
            raise AdviceError("unreadable answer") from e


def _ordinal(n: int) -> str:
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n, "th")
    return f"{n}{suffix}"


def allies_named(advice: Advice, state: GameState) -> list[str]:
    """Reasons that name an ally (e.g. "shreds Mundo, Poppy" with Dr. Mundo on your team):
    usually Claude took the ally for an enemy. Only for the game log, to see how often."""
    enemy_words = {w.lower() for p in state.enemies for w in re.findall(r"[\w']+", p.champion)}
    found = []
    for p in state.allies:
        words = [w for w in re.findall(r"[\w']+", p.champion)
                 if len(w) >= 4 and w.lower() not in enemy_words]
        for pick in [*advice.items, *advice.augments]:
            if any(re.search(rf"\b{re.escape(w)}\b", pick.reason, re.I) for w in words):
                found.append(f"{pick.name}: {pick.reason}")
    return found


def _keep_ratings(advice: Advice, earlier: dict[str, tuple[str, str]]) -> None:
    """A card that was on the screen before the reroll keeps its rating and reason: a green
    card doesn't turn yellow because a stronger one showed up next to it. Best first again."""
    before = {_norm(n): v for n, v in earlier.items()}
    for pick in advice.augments:
        kept = before.get(_norm(pick.name))
        if kept and kept[0] in RATINGS and kept[0] != pick.rating:
            log.info("%s keeps its rating %s (Claude now said %s)", pick.name, kept[0], pick.rating)
            pick.rating, pick.reason = kept
    advice.augments.sort(key=lambda p: RATINGS.index(p.rating))


def _fake_advice(state: GameState, with_cards: bool) -> Advice:
    time.sleep(1.0)
    augments = [AugmentPick(name="Testaugment A", reason="fits your kit", x=0.5, left=0.42, right=0.58, rating="good"),
                AugmentPick(name="Testaugment B", reason="good vs their burst", x=0.2, left=0.12, right=0.28, rating="ok"),
                AugmentPick(name="Testaugment C", reason="little synergy", x=0.8, left=0.72, right=0.88, rating="bad",
                            random_augment=True, effect="get a random Prismatic")
                ] if with_cards else []
    full = state.me.build_finished
    items = [] if with_cards else [
        ItemPick(name="Mercury's Treads", reason=f"first: {len(state.enemies)} enemies with CC",
                 buy_now="Boots" if state.gold >= 300 else ""),
        ItemPick(name="Mortal Reminder", reason="vs the healing of Soraka and Vlad",
                 sell=state.me.items[0] if full and state.me.items else ""),
        ItemPick(name="Maw of Malmortius", reason="if their magic burst gets too much")]
    return Advice(cards_visible=with_cards, cards_top=0.2 if with_cards else 0,
                  cards_bottom=0.75 if with_cards else 0, augments=augments,
                  items=items)
