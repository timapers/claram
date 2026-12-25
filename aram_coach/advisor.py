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

# Augments that can't be combined (Tim, 20 December: no Tap Dancer with Big Shot any more).
# With one of them, the other is worthless: rated "bad" and left out of the pool.
EXCLUSIVE: list[set[str]] = [{"Tap Dancer", "Big Shot"}]


# Wounds don't stack: one anti-heal item is enough (Garen, 20 December: Thornmail advised next
# to Chempunk Chainsword). The finished ones are found through "Wounds" in their text; the
# components have no text in the list.
ANTI_HEAL = "Anti-heal (Wounds don't stack)"
ANTI_HEAL_COMPONENTS = ("Executioner's Calling", "Bramble Vest", "Oblivion Orb")


def anti_heal_items(items: list[str]) -> list[str]:
    """The item lines' names that apply Wounds."""
    names = [line.split(" (", 1)[0] for line in items
             if not line.startswith(COMPONENT) and "Wounds" in line.split(" | from ", 1)[0]]
    parts = {line[len(COMPONENT):].split(" (", 1)[0] for line in items if line.startswith(COMPONENT)}
    return names + [c for c in ANTI_HEAL_COMPONENTS if c in parts]


def excluded_by(owned: list[str] | None) -> dict[str, str]:
    """Augment -> the owned augment it can't be combined with."""
    mine = {_norm(o): o for o in owned or []}
    out = {}
    for group in EXCLUSIVE:
        holder = next((mine[_norm(n)] for n in group if _norm(n) in mine), None)
        if holder:
            out.update({n: holder for n in group if _norm(n) != _norm(holder)})
    return out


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
    """The answer of every kind of request; each fills only its own fields (see SCHEMAS)."""
    cards_visible: bool = False
    cards_top: float = 0.2      # top of the cards in the screenshot (0 = top)
    cards_bottom: float = 0.8   # bottom of the cards (without reroll buttons)
    augments: list[AugmentPick] = []
    items: list[ItemPick] = []
    gained_augments: list[str] = []  # augments the chat says the player got / has chosen
    stat_anvils: bool = False  # the cards are Stat Anvil shards, not augments
    empower: bool = False      # an extra screen of ability Empower cards (HEAVY, POWER, ...)
    skill_order: str = ""     # from the game plan: which abilities to max, first points
    strong_augments: list[str] = []  # once per game: the augments in the pool strong for you
    _late_game: bool = PrivateAttr(default=False)  # build swaps for a finished build

    @property
    def late_game(self) -> bool:
        return self._late_game


class AdviceError(Exception):
    pass


# One schema per kind of request, with only the fields that request fills. Claude Code checks
# the answer against it and lets the model answer again when it doesn't fit: in the games of
# 18 December that happened to about a third of the F7s (a left-out "items", an extra
# "rating_note"), each costing a second call of 2.5 to 3 s. So: few required fields, and
# extra fields are allowed (the answer model ignores them).
_AUGMENT_CARD = {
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
}
_ITEM = {
    "type": "object",
    "properties": {"name": {"type": "string"}, "reason": {"type": "string"},
                   "sell": {"type": "string"}, "buy_now": {"type": "string"}},
    "required": ["name", "reason", "sell", "buy_now"],
}
_NAMES = {"type": "array", "items": {"type": "string"}}

SCHEMAS = {
    # F7 and the game plan share one schema: the schema is part of the cached prompt, and the
    # game plan warms the cache for the first F7.
    "augments": {
        "type": "object",
        "properties": {
            "cards_visible": {"type": "boolean"},
            "cards_top": {"type": "number"},
            "cards_bottom": {"type": "number"},
            "augments": {"type": "array", "items": _AUGMENT_CARD},
            "gained_augments": _NAMES,
            "stat_anvils": {"type": "boolean"},
            "empower": {"type": "boolean"},
            "skill_order": {"type": "string"},
            "strong_augments": _NAMES,
        },
        "required": ["cards_visible", "cards_top", "cards_bottom", "augments"],
    },
    # F8 (also with a chat screenshot after a random augment).
    "items": {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": _ITEM},
            "gained_augments": _NAMES,
        },
        "required": ["items"],
    },
}
STRUCTURED_OK = "Structured output provided successfully"


COMMON_RULES = """\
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
items and KDA), the player's augments with their exact text, and a request. Fill only the \
answer fields the rules below describe for that request; leave out the fields it doesn't use.

Shared rules
- gained_augments: only when a chat screenshot is included: the exact names of the \
augments the chat says the PLAYER (their own champion, not an ally) just got: "has \
chosen X" lines and "<random augment> transformed into X" lines (a transmute can give \
two). Each augment once. Otherwise an empty list.
- In reasons, only champions under ENEMIES are opponents ("vs X", "shreds X", "X's burst"): \
never name an ally as a target or threat.
- You give a rating; the player decides. Never mention win rates or percentages.
- Weigh in this order: synergy with the kit (its scalings: AP, AD or HP, on-hit, ability \
spam...) and with the player's augments and items; then the enemy composition; then the \
team composition.
- Crit chance caps at 100%. The stats in the game state never show more than 1.00, so when \
a "Crit:" line is given, use that real total (items + augments). Crit above 100% is wasted.
"""

AUGMENT_RULES = """\
AUGMENT requests (a screenshot of the middle of the screen)
- cards_visible: true only if the screenshot clearly shows augment cards to choose from.
- augments: if cards are visible, ALL offered cards, best first, with the name exactly as \
on the card. x = horizontal position of the centre of that card in the screenshot \
(0 = left edge, 1 = right edge); left / right = the left and right edge of the card itself, \
as precisely as you can (the player's clicks are matched to these). Otherwise an empty list.
- cards_top / cards_bottom: vertical position of the top and bottom of the cards \
themselves (without reroll or other buttons), as a fraction of the screenshot height \
(0 = top, 1 = bottom). Without cards: 0 and 0.
- rating (per card): a rerolled card becomes a random other augment of the same tier. So \
weigh every card against the POOL, what a reroll and the later screens can bring (the \
request lists the augments of the pool that are strong for this player, per tier, with \
their share of the tier). A reroll is a gamble: that share of the time a strong augment, \
otherwise usually something average or weak for this champion. Rate each card on its own:
  - "good": as good as the strong augments of its tier for this player (or better): keep;
  - "ok": usable, but below the strong ones of its tier: probably reroll, more so when that \
tier holds many strong augments for this player; keep it when few are strong or its \
reroll is used;
  - "bad": poor fit, worse than an average reroll: definitely reroll.
  The same card gets the same rating whatever lies next to it. Several cards may share a \
rating. With the Headliner Command Line (Hacked Rerolls) a rerolled card goes up a tier: \
be stricter then.
- Think ahead: the remaining screens draw from the same pool. A card that works with \
several strong augments of the pool, or with the build the player is heading for, is worth \
more; one that duplicates what likely later picks give is worth less. Don't count on one \
specific later augment.
- strong_augments: only when the request asks for it. Every augment from the augment list \
at the end that would be a strong ("good") pick for THIS champion in THIS game (kit, likely \
build, enemies, allies), all tiers, exact names: roughly the best tenth to fifth of each tier.
- effect (per card): an EMPTY string when the card is in the augment list at the end. Only \
for a card that is not in that list: what it does, from the card text, at most 20 words. \
Copy conditions and rewards exactly (e.g. "Quest: own Rabadon's Deathcap and Zhonya's \
Hourglass, get Wooglet's Witchcap").
- reroll_used (per card): true if the reroll button just below that card is greyed out \
(gray, dimmed: already rerolled); false if the button is gold/active. A card whose reroll \
is used can only be taken or left: rate it against the other cards, not a random reroll.
- random_augment (per card): true if the card grants a random other augment (e.g. a \
"roll" into a random Prismatic, or a transmute). Otherwise false.
- stat_anvils: true if the cards are Stat Anvil shards (the small label "Stat Anvil" under \
the name, a single stat like "+20% Omnivamp") instead of augments. Rate them the same way.
- empower: true if the cards are ability Empower cards: a name in capitals (HEAVY = Q, \
POWER = W, THRASH = E, DOOM = R, the Pentakill augments), the text "Empower <ability \
name>!" and the ability's key under the icon (it follows the keyboard: [A] and [Z] are Q \
and W on AZERTY). An extra screen; it doesn't fill an augment slot. Rate which ability \
gains most from 20 ability haste and 10% more damage, healing and shielding (check which \
abilities already have such an augment) and fill each effect, e.g. "Q Dark Sphere: +20 \
ability haste, +10% damage".
- reason: English, at most 6 words, concrete (e.g. "sustain vs 3 assassins", "synergy with \
your on-hit", "reroll: Gold has many for you").
- First check whether the kit ALREADY has the augment's effect: then it is nearly \
worthless and gets "bad" (e.g. "abilities can crit" on Gangplank, whose Q and barrels \
already crit; on-hit for a champion without auto attacks; mana effects without mana). It \
only counts as the same when it is about as big and lasts about as long: compare the \
numbers (Ekko's R is untargetable for a moment, so "Can't Touch This" still adds a lot).
- Make every augment concrete for THIS player: its exact values from the augment list (if \
the card shows different numbers, the card is newer and wins), the kit's ratios and the \
player's current stats and level. Work out roughly what it adds now (e.g. "+30% AP" with \
250 AP = +75 AP) and how it grows with the build, and compare with the other cards. A big \
number on a stat the champion barely scales with is worth little. Headliner augments \
(e.g. HEAVY/POWER/THRASH/DOOM) use that ability's exact numbers from the kit.
- Count what an augment takes away, not only what it adds. An augment that changes attack \
range (Draw Your Sword: a ranged champion becomes melee at 200 range) costs the range, the \
kiting and the safety of fighting from behind the frontline. Against an enemy team with \
several engage or hard-CC champions (e.g. Jarvan IV, Galio, Sion, Leona, Nunu & Willump) \
it is "ok" at best, whatever stats it gives. Only "good" when the champion already fights \
up close, or the enemies have little CC and engage. The same goes for strong_augments.
- Can't be combined (taking one rules out the other, so never count on both): {exclusive}.
- Augments that are strong together (a set, or effects that amplify each other) may weigh \
heavily. When rating a quest augment, consider how well its items suit the champion. A \
crit-granting augment's crit is worth nothing above the 100% cap.
"""

AUGMENT_RULES = AUGMENT_RULES.replace("{exclusive}", "; ".join(
    " + ".join(sorted(group)) for group in EXCLUSIVE))

ITEM_RULES = """\
ITEM requests (no screenshot)
- items: the next 4 items in buy order (the player sees 3, the 4th is a spare), taking \
into account what the player already has, their augments and the enemies (anti-heal vs \
healing, armor vs AD, MR vs AP, tenacity vs CC). Use exact item names from the item list: ONLY those can be bought on ARAM (e.g. \
Guardian Angel cannot). No items the player already has. Look at the allies' items too: \
don't duplicate what the team already covers (e.g. a second anti-heal) unless it clearly \
helps.
- Wounds (anti-heal) don't stack: one anti-heal item is enough. With one, never advise \
another (e.g. Thornmail next to Chempunk Chainsword), unless that same item sells the held \
one, and don't name Wounds as the reason to buy an item then.
- boots: without tier-2 boots, include the best ones for THIS game, usually as the 1st or \
2nd item (Berserker's Greaves for attack speed, Plated Steelcaps vs auto-attack damage, \
Mercury's Treads vs CC or magic damage, Sorcerer's Shoes for mages, Ionian Boots for \
ability haste). Basic Boots in the inventory: upgrade them soon. Skip boots only for a \
champion that barely needs them (e.g. Cassiopeia).
- sell (per item): only when no slot is free at that point of the buy order (count the \
slots: with 5/6 the 1st item fits, the 2nd needs a sale; components it builds from free \
their slot), the exact name of the item to sell; otherwise empty. A free slot is never a \
reason to sell, also not with crit at the cap. Sell what adds least now: first starter \
items (Doran's, Guardian's), then the weakest item for this game; boots only very late. \
Never sell boots whose defense this game needs (Plated Steelcaps vs physical auto attacks, \
Mercury's Treads vs CC or magic damage). Never sell an item a quest augment still needs. \
If nothing is worth replacing, say so in the reason of a single item.
- buy_now (first item only; empty for the others): what the current gold buys towards it \
now, using the prices and recipes: the item itself if the gold covers it (owned components \
lower the price); otherwise the most useful component(s) that fit together (e.g. \
"Noonquiver", or "B. F. Sword + Long Sword"); empty if not even a component fits. In the \
late game: only if the gold plus the sell value covers the swap.
- LATE GAME (only when the request says so): optimize the finished build for THIS game. \
Look at the whole build with the player's augments (items that amplify an augment are worth \
more; never sell an item a quest augment needs or an augment upgrades), against the enemies \
(damage types, healing, shields, CC, dive, tanks, burst vs sustained) and next to the \
allies (what they already cover). Return the swaps worth making, most impactful first, \
each with sell = the item it replaces: the weakest for this matchup, not the cheapest. \
At most 3, fewer is fine. If the build is right, a single entry "Keep build", sell empty.
- Consistency: when your previous item advice is given, stick to it unless something \
changed (enemy items, augments, the player keeps dying to something new). Never tell the \
player to sell an item listed as bought recently, unless the build is clearly wrong for \
this game; then say why.
- reason: English, at most 10 words: why, or in which situation (e.g. "first: anti-heal \
vs Soraka and Vlad", "if Zed keeps snowballing").
- An augment that upgrades an item (e.g. Upgrade Death's Dance) does nothing until the \
player owns that item: it comes next (only tier-2 boots before it), unless it really \
doesn't fit. A quest augment that asks for items: plan them in and say so in the reason.
- Crit above 100% is wasted: don't recommend items for their crit then (Infinity Edge's \
crit damage is still fine), and suggest swapping an item bought mostly for crit.
"""

PLAN_RULES = """\
GAME PLAN request (loading screen)
- skill_order: which basic ability to max first, second and third for THIS champion in \
THIS matchup (the kit's ratios and cooldowns per rank, the augment-free core build), plus \
the first points: ARAM: Mayhem starts at level 3, so name the three points to put in right \
away. R whenever it can be leveled, unless the kit says otherwise. At most 14 words: \
"max Q > E > W · start Q, E, W · R at 6/11/16", optionally a short reason after " · ".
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


def _item_block(items: list[str], patch: str, limits: dict[str, list[str]] | None = None,
                anti_heal: list[str] | None = None) -> str:
    """Item list, components and item limits. Every item with its stats: augments can make an
    unusual build (tank items on a mage) the best one."""
    finished = [line for line in items if not line.startswith(COMPONENT)]
    components = [line[len(COMPONENT):].replace(" | from ", " = ")
                  for line in items if line.startswith(COMPONENT)]
    item_block = "\n".join(finished) if finished else "(item list unavailable; use your own knowledge)"
    text = f"All finished items on ARAM (patch {patch}), price and recipe:\n{item_block}"
    if components:
        text += "\n\nComponents (price = recipe): " + ", ".join(components)
    if limits:
        text += ("\n\nItem limits: the player can hold only ONE item of each group below (the "
                 "shop refuses a second one; a component counts too, unless it builds into the "
                 "item). Never advise an item of a group the player already holds an item of, "
                 "unless that same advice sells the held one; never advise two items of one "
                 "group:\n" + "\n".join(f"- {g}: {', '.join(names)}" for g, names in sorted(limits.items())))
    if anti_heal:
        text += ("\n\nAnti-heal items (Wounds don't stack: one per player is enough; with one, "
                 "never advise another unless that same advice sells the held one): "
                 + ", ".join(anti_heal))
    return text


def _augment_block(augments: dict[str, str] | None) -> str:
    if not augments:
        return ""
    return ("All ARAM: Mayhem augments with their exact values (LoL wiki; tier S = "
            "Silver, G = Gold, P = Prismatic, H = headliner; \"X to Y\" = grows with level; "
            "\"(melee) / (ranged)\" = value per attack type):\n" + _augment_list(augments))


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
        # item name -> ANTI_HEAL (not a shop limit, but a second one adds nothing)
        self.heal_of = {n: ANTI_HEAL for n in anti_heal_items(items)}
        self._items, self._patch = items, patch
        self._augments, self._limits = augments, item_limits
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

    @property
    def system(self) -> str:
        """Every instruction, the full item list and all augments (for tests and tools; the
        requests themselves get only the part they need, see system_text)."""
        parts = [COMMON_RULES, AUGMENT_RULES, ITEM_RULES, PLAN_RULES,
                 _item_block(self._items, self._patch, self._limits, list(self.heal_of)),
                 _augment_block(self._augments)]
        return "\n".join(p for p in parts if p).strip()

    def system_text(self, mode: str) -> str:
        """The fixed instructions of one kind of request: "augments" (F7 and the game plan,
        so the game plan warms the cache for the first F7) or "items" (F8)."""
        if mode == "augments":
            parts = [COMMON_RULES, AUGMENT_RULES, _augment_block(self._augments)]
        else:
            parts = [COMMON_RULES, ITEM_RULES,
                     _item_block(self._items, self._patch, self._limits, list(self.heal_of))]
        return "\n".join(p for p in parts if p).strip()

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
        mine |= {self.book.find(n) or n for n in excluded_by(owned)}  # can't be combined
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
    # Why Claude Code rejected an answer and asked again (each costs a second call).
    last_rejected = property(lambda self: getattr(self._call, "rejected", []),
                             lambda self, v: setattr(self._call, "rejected", v))

    def kits_text(self, state: GameState) -> str:
        """Kits of all 10 champions; stays the same for the whole game (so it can be cached)."""
        names = (state.me.champion, *[p.champion for p in state.allies], *[p.champion for p in state.enemies])
        if self.champions is None:
            return ""
        if names != self._kits_key:
            def block(title: str, champs, full: bool = False) -> str:
                get = self.champions.kit if full else self.champions.brief
                kits = [get(c) or f"{c}: (kit unknown, use your own knowledge)" for c in champs]
                return f"{title}\n" + "\n".join(kits)
            self._kits_text = "\n\n".join([
                "Kits in this game (current patch). Your champion with exact scalings and "
                "cooldowns from the LoL wiki (if a number is missing, fill it in from your own "
                "knowledge); allies and enemies in short (what each ability does):",
                block("YOUR CHAMPION", [state.me.champion], full=True),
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
        for item, groups in ((i, g) for i in dict.fromkeys(state.me.items)
                             for g in (self.limit_of, self.heal_of)):
            group = groups.get(item)
            if not group:
                continue
            upgrades = set(self.recipes.built_from(item))
            others = [n for n, g in groups.items()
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

    def _drop_needless_sells(self, advice: Advice, state: GameState) -> None:
        """No selling while a slot is still free at that point of the buy order (Caitlyn,
        20 December: 5/6 slots and "Bloodthirster, sell Rapid Firecannon"). Bought in order,
        each item without a sale takes a slot. A sale stays when the shop needs it: the sold
        item is in the same limit group (Lord Dominik's Regards -> Mortal Reminder) or both
        are anti-heal (Chempunk Chainsword -> Thornmail)."""
        used = state.me.slots_used
        for pick in advice.items:
            if pick.name.lower() == "keep build":
                continue
            if used < 6:
                sold = [s.strip() for s in re.split(r",| and ", pick.sell) if s.strip()]
                needed = any(g.get(pick.name) and any(g.get(s) == g[pick.name] for s in sold)
                             for g in (self.limit_of, self.heal_of))
                if pick.sell and not needed:
                    log.info("Sell dropped, a slot is still free: %s (sell %s)", pick.name, pick.sell)
                    pick.sell = ""
                if not pick.sell:
                    used += 1
            # A full inventory: the advised sale makes room (or Claude left it out).

    def _limit_conflicts(self, advice: Advice, state: GameState,
                         groups: dict[str, str] | None = None) -> list[str]:
        """Advised items the shop would refuse: a second item of a limit group (Black
        Cleaver held -> no Serylda's Grudge), unless that item or one before it in the buy
        order sells the held one, or the held one is a component that builds into it.
        groups: item -> group (default the shop's limits; also used for anti-heal)."""
        groups = self.limit_of if groups is None else groups
        taken: dict[str, list[str]] = {}  # group -> items held or advised
        for item in state.me.items:
            if groups.get(item):
                taken.setdefault(groups[item], []).append(item)
        bad = []
        for pick in advice.items:
            for sold in (s.strip().lower() for s in re.split(r",| and ", pick.sell) if s.strip()):
                for names in taken.values():
                    names[:] = [n for n in names if n.lower() != sold]
            group = groups.get(pick.name)
            if not group:
                continue
            holder = next((h for h in taken.get(group, []) if h != pick.name
                           and pick.name not in self.recipes.built_from(h)), None)
            if holder:
                bad.append(f"{pick.name} (holds {holder})")
                continue
            taken.setdefault(group, []).append(pick.name)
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
            blocked = excluded_by(owned)
            if blocked:
                parts.append("Can't be combined with what the player has (rate such a card "
                             "\"bad\"): " + ", ".join(f"{n} (has {h})" for n, h in blocked.items()))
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
            parts.append(PLAN_RULES.strip())
            parts.append("Request: GAME PLAN (loading screen: stats, gold and levels are not loaded "
                         "yet, ignore those numbers). Give skill_order and fill strong_augments for "
                         "this game. No cards: cards_visible false, cards_top and cards_bottom 0, "
                         "augments empty.")
        elif screenshot:
            parts.append("Request: AUGMENTS. Read and rate the augment cards on the screenshot. "
                         "If no cards are visible, set cards_visible to false."
                         + ("" if self.strong else " Also fill strong_augments for this game "
                            "(there is no shortlist yet), and use it for the ratings."))
        elif state.me.build_finished:
            parts.append(f"Request: ITEMS - LATE GAME ({len(owned or [])} augments, inventory "
                         "full of finished items). Optimize the finished build for the player's augments, these enemies and these allies: the "
                         "swaps worth making, or \"Keep build\".")
        elif state.me.slots_used >= 6:
            parts.append("Request: ITEMS - INVENTORY FULL, STILL BUILDING (not late game yet: "
                         f"{', '.join(state.me.small_items)} still to replace). Give the next "
                         "finished items, tuned to the augments the player "
                         "already has. For each, sell = the component or starter item to sell "
                         "for room (never one that is part of that item's recipe: it gets used "
                         "up when buying), or empty if buying frees a slot itself.")
        else:
            parts.append("Request: ITEMS. Give only the next items, tuned to the "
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
               earlier: dict[str, tuple[str, str]] | None = None,
               effort: str | None = None) -> Advice:
        """With a screenshot: rate the augment cards. Without: the next items. plan: the game
        plan on the loading screen (skill order + strong augments). bought: finished items with
        the game time they were bought. earlier: the ratings of the cards on this same screen
        before a reroll (name -> rating, reason); a card still there keeps its rating.
        effort: how long Claude may think (default: the setting)."""
        content = self._user_content(state, None if plan else screenshot, owned, rerolled, chat,
                                     plan, bought, earlier)
        self.last_request, self.last_answer, self.last_usage = content[-1]["text"], {}, {}
        self.last_rejected = []
        if self.cfg.dry_run:
            advice = _fake_advice(state, screenshot is not None and not plan)
            if plan:
                advice.skill_order = "max Q > E > W · start Q, E, W · R at 6/11/16"
            if plan or (screenshot is not None and not self.strong):
                advice.strong_augments = sorted(self.book.augments)[:3] or ["Testaugment A"]
            if chat:
                advice.gained_augments = ["Testprismatic"] if chat.random else [chat.card]
        else:
            mode = "augments" if (screenshot is not None or plan) else "items"
            advice = self._call_claude_code(state, content, mode, effort)
        self.last_answer = advice.model_dump()
        advice.augments = advice.augments[:4]
        for pick in advice.augments:
            if pick.rating not in RATINGS:
                pick.rating = "ok"
        if earlier and screenshot and not plan:
            _keep_ratings(advice, earlier)
        if screenshot and not plan:
            _block_exclusive(advice, owned)
        # Mark cards that were already rerolled (position = order from the left).
        by_x = sorted(range(len(advice.augments)), key=lambda i: advice.augments[i].x)
        for pos, i in enumerate(by_x):
            pick = advice.augments[i]
            pick.rerolled = bool(rerolled and pos in rerolled) or pick.reroll_used
        if screenshot or plan:
            advice.items = []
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
        for groups, why in ((self.limit_of, "the shop would refuse (item limit)"),
                            (self.heal_of, "a second anti-heal")):
            refused = self._limit_conflicts(advice, state, groups) if groups and advice.items else []
            if refused:
                log.warning("Advice named %s, left out: %s", why, refused)
                names = {r.split(" (holds ")[0] for r in refused}
                advice.items = [p for p in advice.items if p.name not in names]
        advice.items = advice.items[:3]  # the 4th was a spare for one left out above
        for i, pick in enumerate(advice.items):
            if pick.sell.strip().lower() in ("", "none", "-", "nothing"):
                pick.sell = ""
            if i > 0 or pick.buy_now.strip().lower() in ("", "none", "-", "nothing"):
                pick.buy_now = ""
        if not screenshot and not plan:
            self._drop_needless_sells(advice, state)
        advice.gained_augments = list(dict.fromkeys(
            n.strip() for n in advice.gained_augments if n.strip()))[:3] if chat else []
        if not screenshot or plan:
            advice.stat_anvils = advice.empower = False
        if advice.items:
            self.last_items = (state.game_time, ", ".join(
                f"{p.name} (sell {p.sell})" if p.sell else p.name for p in advice.items))
        return advice

    # -- through Claude Code (your Claude Pro/Max subscription) ------------------
    def _claude_exe(self) -> str:
        exe = self.cfg.claude_path or shutil.which("claude")
        if not exe:
            raise AdviceError("Claude Code not found (see README)")
        return exe

    def _system_file(self, state: GameState, mode: str = "augments") -> Path:
        """Instructions + augment list or item list + kits of this game in one fixed system
        prompt per kind of request.

        Each stays identical for the whole game, so Claude Code can cache it: each request
        only adds the game state (+ screenshot) as new input.
        """
        text = f"{self.system_text(mode)}\n\n{self.kits_text(state)}".strip()
        path = Path(__file__).resolve().parent.parent / "cache" / f"system-prompt-{mode}.txt"
        path.parent.mkdir(exist_ok=True)
        if not path.exists() or path.read_text("utf-8") != text:
            # F7 can run next to the game plan: write to a temporary file and swap it in, so
            # Claude Code never reads a half-written prompt.
            tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
        return path

    def _call_claude_code(self, state: GameState, content: list[dict], mode: str = "augments",
                          effort: str | None = None) -> Advice:
        """One non-interactive Claude Code call (`claude -p`), signed in with your subscription.

        No tools, no session history, no project settings: just this question.
        """
        cmd = [
            self._claude_exe(), "-p",
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(SCHEMAS[mode]),
            "--system-prompt-file", str(self._system_file(state, mode)),
            "--tools", "", "--model", self.cfg.claude_model, "--effort", effort or self.cfg.effort,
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

        result, rejected = None, []
        for line in proc.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "result":
                result = event
            elif event.get("type") == "user":
                # Claude Code's reply to the answer: a rejected answer costs a second call.
                for part in (event.get("message") or {}).get("content") or []:
                    text = part.get("content") if isinstance(part, dict) else None
                    if isinstance(text, str) and text != STRUCTURED_OK:
                        rejected.append(text[:300])
        self.last_rejected = rejected
        if rejected:
            log.warning("Claude Code rejected an answer, asked again: %s", rejected)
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


def _block_exclusive(advice: Advice, owned: list[str] | None) -> None:
    """A card that can't be combined with an owned augment is red, whatever Claude said."""
    blocked = {_norm(n): h for n, h in excluded_by(owned).items()}
    for pick in advice.augments:
        holder = blocked.get(_norm(pick.name))
        if holder:
            pick.rating, pick.reason = "bad", f"not with your {holder}"
    advice.augments.sort(key=lambda p: RATINGS.index(p.rating))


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
