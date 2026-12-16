"""Current item list for the Howling Abyss from Riot's Data Dragon (cached per patch)."""
from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path

DDRAGON = "https://ddragon.leagueoflegends.com"
ARAM_MAP = "12"
CACHE_DIR = Path(__file__).resolve().parent.parent / "cache"


def _get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _clean(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text or "").strip()


def is_aram_id(item_id: str) -> bool:
    """Normal items (up to 4 digits) and ARAM's own versions (12xxxx, e.g. Hubris).

    Data Dragon also holds copies of items for other modes (22xxxx Arena, 77xxxx, ...), some
    marked for the ARAM map too, while the normal item is not: Guardian Angel 773026 says ARAM,
    3026 (the real one) says no. Those copies don't exist in the ARAM shop.
    """
    return len(item_id) <= 4 or (len(item_id) == 6 and item_id.startswith("12"))


COMPONENT = "[component] "
ITEMS_CACHE = "v6"  # v6: finished items with their stats and passives
MAX_EFFECT_CHARS = 220  # per passive/active: the gist, not every number


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", _clean(re.sub(r"<br\s*/?>", " ", html or ""))).strip()


def describe(item: dict) -> str:
    """'55 Attack Damage, 25% Critical Strike Chance. Magnification: Deal up to ...' from
    the item's Data Dragon text. Many items have no short description at all (Hexoptics C44,
    Immortal Shieldbow), and Claude may not know new or changed items: the real stats and
    passives let it judge them like any other item."""
    html = item.get("description") or ""
    parts = []
    m = re.search(r"<stats>(.*?)</stats>", html, re.S)
    if m:
        stats = [_text(s) for s in re.split(r"<br\s*/?>", m.group(1))]
        if any(stats):
            parts.append(", ".join(s for s in stats if s))
        html = html[m.end():]
    for e in re.finditer(r"<(passive|active)>(.*?)</\1>(.*?)(?=<(?:passive|active)>|</mainText>|$)",
                         html, re.S):
        name, effect = _text(e.group(2)).rstrip(":"), _text(e.group(3))
        if len(effect) > MAX_EFFECT_CHARS:
            effect = effect[:MAX_EFFECT_CHARS].rsplit(" ", 1)[0] + " ..."
        if name:
            parts.append(f"{name}{' (active)' if e.group(1) == 'active' else ''}: {effect}")
    if not parts:
        return _clean(item.get("plaintext", ""))
    return ". ".join(p.rstrip(".") for p in parts)


def item_names(lines: list[str]) -> set[str]:
    """Names of the finished items in the lines of filter_items(), lower case."""
    return {line.split(" (")[0].strip().lower() for line in lines if not line.startswith(COMPONENT)}


def filter_items(item_json: dict) -> list[str]:
    """All finished, buyable items on ARAM (including cheap and starter items) as
    'Name (price): short description | from A + B', then the components as
    '[component] Name (price) | from A + B'. Consumables are left out."""
    data = item_json.get("data", {})
    names = {i: _clean(it.get("name", "?")) for i, it in data.items()}
    out: dict[str, str] = {}
    components: dict[str, str] = {}
    for item_id, item in data.items():
        if not is_aram_id(item_id):
            continue
        gold = item.get("gold") or {}
        tags = item.get("tags") or []
        if not gold.get("purchasable") or not (item.get("maps") or {}).get(ARAM_MAP):
            continue
        if item.get("inStore") is False or item.get("hideFromAll"):
            continue
        if item.get("requiredChampion") or item.get("requiredAlly") or "Consumable" in tags or "Trinket" in tags:
            continue
        total = gold.get("total", 0)
        is_boots = "Boots" in tags and total >= 900
        is_final = not item.get("into") and total > 0
        name = names[item_id]
        recipe = " + ".join(names[c] for c in item.get("from") or [] if c in names)
        if not (is_boots or is_final):
            if total > 0:
                components[name] = (f"{COMPONENT}{name} ({total})"
                                    + (f" | from {recipe}" if recipe else ""))
            continue
        desc = describe(item)
        label = " [start-item]" if total < 1000 and not is_boots else ""
        out[name] = (f"{name} ({total}){label}" + (f": {desc}" if desc else "")
                     + (f" | from {recipe}" if recipe else ""))
    return sorted(out.values()) + sorted(components.values())


def load_aram_items() -> tuple[str, list[str]]:
    """(patch version, item lines). Falls back to the cache if the internet fails."""
    CACHE_DIR.mkdir(exist_ok=True)
    try:
        version = _get_json(f"{DDRAGON}/api/versions.json")[0]
    except Exception:
        cached = sorted(CACHE_DIR.glob(f"items-{ITEMS_CACHE}-*.json"))
        if not cached:
            return "?", []
        return (cached[-1].stem.removeprefix(f"items-{ITEMS_CACHE}-"),
                json.loads(cached[-1].read_text("utf-8")))
    cache_file = CACHE_DIR / f"items-{ITEMS_CACHE}-{version}.json"
    if cache_file.exists():
        return version, json.loads(cache_file.read_text("utf-8"))
    try:
        items = filter_items(_get_json(f"{DDRAGON}/cdn/{version}/data/en_US/item.json"))
    except Exception:
        return version, []
    cache_file.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return version, items


def item_kinds(item_json: dict) -> dict[str, bool]:
    """Item id -> True if it is a small item: a component, a starter item or tier-1 boots.

    Those still have to become (or make room for) a finished item. Finished = legendary
    items, tier-2 boots and the cheaper finished items.
    """
    out: dict[str, bool] = {}
    for item_id, item in item_json.get("data", {}).items():
        total = (item.get("gold") or {}).get("total", 0)
        if "Boots" in (item.get("tags") or []):
            out[item_id] = total < 900
        else:
            # Builds into something: a component (expensive ones like Archangel's turn into
            # their upgrade by themselves, so those count as finished).
            out[item_id] = total < 1000 or (bool(item.get("into")) and total < 2000)
    return out


def load_item_kinds(version: str) -> dict[str, bool]:
    """item_kinds() for this patch (cached). Empty if the internet and the cache fail."""
    cache_file = CACHE_DIR / f"item-kinds-{version}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text("utf-8"))
    try:
        kinds = item_kinds(_get_json(f"{DDRAGON}/cdn/{version}/data/en_US/item.json"))
    except Exception:
        cached = sorted(CACHE_DIR.glob("item-kinds-*.json"))
        return json.loads(cached[-1].read_text("utf-8")) if cached else {}
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file.write_text(json.dumps(kinds), encoding="utf-8")
    return kinds


def is_small(kinds: dict[str, bool], raw_item: dict) -> bool:
    """For an item from the Live Client API. Unknown items count as finished."""
    item_id = str(raw_item.get("itemID", ""))
    if item_id in kinds:
        return kinds[item_id]
    base = re.match(r"Item_(\d+)_Name", str(raw_item.get("rawDisplayName", "")))
    return bool(base and kinds.get(base.group(1), False))


def item_crit(item_json: dict) -> dict[str, float]:
    """Item name -> crit chance it gives (0.25 = 25%), only items that give crit.

    The Live Client API never shows more than 100% crit, so the coach adds it up itself to
    see crit that is wasted above the cap.
    """
    out: dict[str, float] = {}
    for item_id, item in item_json.get("data", {}).items():
        crit = float((item.get("stats") or {}).get("FlatCritChanceMod") or 0.0)
        if crit > 0 and is_aram_id(item_id):
            out[_clean(item.get("name", ""))] = crit
    return out


def load_item_crit(version: str) -> dict[str, float]:
    """item_crit() for this patch (cached). Empty if the internet and the cache fail."""
    cache_file = CACHE_DIR / f"item-crit-{version}.json"
    if cache_file.exists():
        return json.loads(cache_file.read_text("utf-8"))
    try:
        crit = item_crit(_get_json(f"{DDRAGON}/cdn/{version}/data/en_US/item.json"))
    except Exception:
        cached = sorted(CACHE_DIR.glob("item-crit-*.json"))
        return json.loads(cached[-1].read_text("utf-8")) if cached else {}
    CACHE_DIR.mkdir(exist_ok=True)
    cache_file.write_text(json.dumps(crit), encoding="utf-8")
    return crit


_AUGMENT_CRIT = re.compile(r"(\d+(?:\.\d+)?)\s*%\s*(?:bonus\s+)?crit(?:ical(?:\s+strike)?)?\s+chance",
                           re.IGNORECASE)


def augment_crit(text: str) -> float:
    """Flat crit chance an augment text grants ('Gain 50% critical strike chance' -> 0.5).

    Conditional crit ('per', 'for each', 'converts', 'up to') is not counted: only a plain
    flat bonus, which is what goes to waste above 100%.
    """
    total = 0.0
    for m in _AUGMENT_CRIT.finditer(text or ""):
        before = text[max(0, m.start() - 14):m.start()].lower()
        after = text[m.end():m.end() + 14].lower()
        if any(w in before for w in ("up to", "convert", "into")) or any(
                w in after for w in (" per ", " for each", " for every", " while", " during", " after")):
            continue
        total += float(m.group(1)) / 100
    return total


_LINE = re.compile(r"^(?:\[component\] )?(.+?) \((\d+)\)")


class Recipes:
    """Recipes from the lines of filter_items(), components included."""

    def __init__(self, lines: list[str]):
        self.price: dict[str, int] = {}
        self.parts: dict[str, list[str]] = {}
        self.finished: list[str] = []
        for line in lines:
            m = _LINE.match(line)
            if not m:
                continue
            name = m.group(1)
            self.price[name] = int(m.group(2))
            _, _, recipe = line.partition(" | from ")
            self.parts[name] = [p.strip() for p in recipe.split(" + ") if p.strip()]
            if not line.startswith(COMPONENT):
                self.finished.append(name)

    def built_from(self, component: str) -> list[str]:
        """Finished items with this component somewhere in their recipe."""
        def contains(item: str, depth: int = 0) -> bool:
            parts = self.parts.get(item, [])
            return component in parts or (depth < 4 and any(contains(p, depth + 1) for p in parts))
        return sorted(i for i in self.finished if contains(i))

    def upgrade_target(self, augment: str) -> list[str]:
        """'Upgrade Death's Dance' -> ["Death's Dance"]; 'Upgrade Collector' -> ["The Collector"];
        'Upgrade Sheen' -> the items built from Sheen. Empty if not an item augment."""
        if not augment.lower().startswith("upgrade "):
            return []
        target = augment[len("upgrade "):].strip().lower()
        exact = [i for i in self.finished if i.lower() == target]
        if exact:
            return exact
        partial = [i for i in self.finished
                   if re.search(rf"(^|\s){re.escape(target)}(\s|$)", i.lower())]
        if partial:
            return partial
        component = next((n for n in self.price if n.lower() == target and n not in self.finished), None)
        return self.built_from(component) if component else []


# -- which items get their full text in the item prompt ---------------------------
# Off-class items (support items for a marksman, tank items for a mage) only get name,
# price and recipe: Claude rarely needs their passives, and they make up a large part of
# the item list.
_STAT_GROUPS = {
    "ad": r"Attack Damage|Lethality|Armor Penetration|Life Steal",
    "crit": r"Critical Strike",
    "as": r"Attack Speed",
    "ap": r"Ability Power|Magic Penetration",
    "tank": r"Health(?! Regen)|\bArmor\b(?! Penetration)|Magic Resist|Tenacity",
    "support": r"Heal and Shield Power|Base Mana Regen",
}
_TAG_GROUPS = {
    "Marksman": {"ad", "crit", "as"},
    "Mage": {"ap"},
    "Assassin": {"ad"},
    "Fighter": {"ad", "tank"},
    "Tank": {"tank"},
    "Support": {"support"},
}


def item_stat_groups(line: str) -> set[str]:
    """Stat groups of an item line from filter_items(): only the plain stats in front
    ('55 Attack Damage, 25% Critical Strike Chance. Passive: ...'), not the passives."""
    if line.startswith(COMPONENT):
        return set()
    head = line.split(" | from ")[0]
    _, _, desc = head.partition(": ")
    stats = [s for s in desc.split(". ")[0].split(", ") if re.match(r"\d", s.strip())]
    text = ", ".join(stats)
    return {g for g, pattern in _STAT_GROUPS.items() if re.search(pattern, text)}


def champion_stat_groups(tags: list[str], kit: str = "") -> set[str]:
    """The stat groups a champion builds, from its class tags and its kit's scalings
    ('(+ 60% AP)', '(+ 6% bonus health)', on-hit, crit). Empty = unknown: describe all."""
    groups: set[str] = set()
    for tag in tags:
        groups |= _TAG_GROUPS.get(tag, set())
    if len(re.findall(r"\bAP\b", kit)) >= 2:
        groups.add("ap")
    if len(re.findall(r"\bAD\b", kit)) >= 2:
        groups.add("ad")
    if re.search(r"\(\+[^)]*(?:bonus|maximum) (?:health|armor|magic resistance)", kit, re.I):
        groups.add("tank")
    if re.search(r"on-hit|attack speed", kit, re.I):
        groups.add("as")
    if re.search(r"critical strike", kit, re.I):
        groups.add("crit")
    return groups


def short_line(line: str) -> str:
    """'Name (price) [start-item] | from A + B': the item line without its stats and passives."""
    head, sep, recipe = line.partition(" | from ")
    m = re.match(r"^(.+? \(\d+\)(?: \[start-item\])?)", head)
    return (m.group(1) if m else head.split(": ")[0]) + (sep + recipe if sep else "")


def fits(line: str, groups: set[str]) -> bool:
    """Full text for this item? Yes for boots, items without plain stats (only a passive),
    items whose stats the champion builds, and always when the champion is unknown."""
    if not groups:
        return True
    item = item_stat_groups(line)
    name = line.split(" (")[0]
    return not item or bool(item & groups) or bool(re.search(_BOOTS, name))


_BOOTS = r"Boots|Greaves|Treads|Steelcaps|Shoes|Soles|Souls"
