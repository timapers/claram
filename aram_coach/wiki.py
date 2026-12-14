"""Exact ability scalings and ARAM balance changes from the official LoL wiki.

- Abilities:    Template:Data_<Champion>/<Ability>  (wikitext with e.g. '|leveling = ...')
- ARAM balance: Module:ChampionData/data            (["aram"] = { ["dmg_dealt"] = 0.95, ... })
- Augments:     Module:MayhemAugmentData/data       (tier, description and notes per augment)
                and the headliner augments on the ARAM: Mayhem page (e.g. Pentakill's HEAVY)
Everything is cached on disk per patch, so each champion is only fetched once.
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
import urllib.request

from .items import CACHE_DIR

WIKI = "https://wiki.leagueoflegends.com/en-us"
HEADERS = {"User-Agent": "aram-coach/1.0 (personal overlay; cached per patch)"}
KEEP_FIELDS = ("description", "leveling", "cooldown")
MAX_FIELD_CHARS = 420
_CACHE_LOCK = threading.Lock()


def _get_text(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8")


# -- wikitext to plain text ------------------------------------------------------
_TEMPLATE = re.compile(r"\{\{([^{}]*)\}\}")


def _render_template(inner: str) -> str:
    parts = [p.strip() for p in inner.split("|")]
    name, args = parts[0].lower(), [p for p in parts[1:] if "=" not in p]
    if not args:
        return ""
    if name == "st" and len(args) >= 2:          # {{st|Physical Damage|20 to 120 ...}}
        return f"{args[0]}: {args[1]}"
    if name in ("tip", "sti"):                    # {{tip|ability|basic abilities}} -> display text
        return args[-1]
    if name == "ai" and len(args) >= 3:           # {{ai|Void Seeker 2|Kai'Sa|evolved}}
        return args[2]
    if name == "rd" and len(args) >= 2:           # {{rd|200|100}}: melee / ranged
        return f"{args[0]} (melee) / {args[1]} (ranged)"
    return args[0]                                # as, ap, fd, sbc, ci, tt, pplevel, ...


def wikitext_to_plain(text: str) -> str:
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for _ in range(12):                           # nested templates from the inside out
        new = _TEMPLATE.sub(lambda m: _render_template(m.group(1)), text)
        if new == text:
            break
        text = new
    text = re.sub(r"\[\[File:[^\]]*\]\]", "", text)                  # images
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)   # [[link|text]] -> text
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.replace("'''", "").replace("''", "")
    return re.sub(r"\s+", " ", text).strip()


def parse_ability_page(raw: str) -> dict[str, str]:
    """Extracts the '|field = value' lines from a Data_ template."""
    fields: dict[str, str] = {}
    key = None
    for line in raw.splitlines():
        m = re.match(r"^\|\s*([a-z][a-z0-9 ]*?)\s*=\s*(.*)$", line)
        if m:
            key = m.group(1)
            fields[key] = m.group(2)
        elif key and not line.startswith("}}"):
            fields[key] += " " + line
    return fields


def format_ability(fields: dict[str, str]) -> str:
    out = []
    def order(key: str) -> tuple[int, int]:
        base, num = re.match(r"(.*?)(\d*)$", key).groups()
        return KEEP_FIELDS.index(base), int(num or 1)
    for key in sorted((k for k in fields if re.sub(r"\d+$", "", k) in KEEP_FIELDS), key=order):
        base = re.sub(r"\d+$", "", key)
        text = wikitext_to_plain(fields[key])
        if not text:
            continue
        if len(text) > MAX_FIELD_CHARS:
            text = text[:MAX_FIELD_CHARS].rsplit(" ", 1)[0] + " …"
        out.append(f"CD {text}" if base == "cooldown" else text)
    return " | ".join(out)


# -- fetching with a cache ---------------------------------------------------------
def ability_text(version: str, champion: str, ability: str) -> str | None:
    """Plain text with description + scalings, or None if the wiki page doesn't exist."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"wiki-{version}.json"
    key = f"{champion}/{ability}"
    with _CACHE_LOCK:
        data = json.loads(cache.read_text("utf-8")) if cache.exists() else {}
    if key in data:
        return data[key]
    title = f"Template:Data_{champion}/{ability}".replace(" ", "_")
    url = f"{WIKI}/{urllib.parse.quote(title, safe=':/_')}?action=raw"
    try:
        text = format_ability(parse_ability_page(_get_text(url))) or None
    except Exception:
        return None  # don't cache: try again next time
    with _CACHE_LOCK:  # read again: other threads may have written in the meantime
        data = json.loads(cache.read_text("utf-8")) if cache.exists() else {}
        data[key] = text
        cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return text


def parse_aram_modifiers(lua: str) -> dict[str, dict[str, float]]:
    """{'Ezreal': {'dmg_dealt': 1.0, ...}, ...} from Module:ChampionData/data."""
    result: dict[str, dict[str, float]] = {}
    chunks = re.split(r'^  \["(.+?)"\]\s*=\s*\{', lua, flags=re.M)
    for name, body in zip(chunks[1::2], chunks[2::2]):
        m = re.search(r'\["aram"\]\s*=\s*\{(.*?)\}', body, flags=re.S)
        if not m:
            continue
        mods = {k: float(v) for k, v in re.findall(r'\["(\w+)"\]\s*=\s*(-?[\d.]+)', m.group(1))}
        if mods:
            result[name] = mods
    return result


def aram_modifiers(version: str) -> dict[str, dict[str, float]]:
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"aram-mods-{version}.json"
    if cache.exists():
        return json.loads(cache.read_text("utf-8"))
    try:
        mods = parse_aram_modifiers(_get_text(f"{WIKI}/Module:ChampionData/data?action=raw"))
    except Exception:
        return {}
    cache.write_text(json.dumps(mods), encoding="utf-8")
    return mods


def format_modifiers(mods: dict[str, float]) -> str:
    """'damage dealt 95%, damage taken 105%' (only what differs from normal)."""
    labels = {"dmg_dealt": "damage dealt", "dmg_taken": "damage taken", "healing": "healing",
              "shielding": "shields", "ability_haste": "ability haste", "tenacity": "tenacity",
              "attack_speed": "attack speed", "total_as": "attack speed", "energy_regen": "energy regen", "mana_regen": "mana regen"}
    out = []
    for key, value in mods.items():
        if key == "ability_haste":
            if value:
                out.append(f"ability haste {value:+.0f}")
        elif value != 1:
            out.append(f"{labels.get(key, key)} {value * 100:.0f}%")
    return ", ".join(out)


# -- item limits ----------------------------------------------------------------
_ITEM = re.compile(r'^    \["(.+?)"\]\s*=\s*\{', flags=re.M)  # start of an item entry


def parse_item_limits(lua: str) -> dict[str, list[str]]:
    """{'Fatality': ['Black Cleaver', 'Last Whisper', "Lord Dominik's Regards", ...], ...}
    from Module:ItemData/data: groups of which you can hold only one item (the shop refuses
    a second). Only items on ARAM, only groups with at least two of them."""
    groups: dict[str, list[str]] = {}
    chunks = _ITEM.split(lua)
    for name, body in zip(chunks[1::2], chunks[2::2]):
        limit = re.search(r'\["itemlimit"\]\s*=\s*"([^"]+)"', body)
        if limit and re.search(r'\["aram"\]\s*=\s*true', body):
            groups.setdefault(limit.group(1), []).append(name)
    return {g: sorted(items) for g, items in groups.items() if len(items) > 1}


def item_limits(version: str) -> dict[str, list[str]]:
    """parse_item_limits() for this patch (cached). An older cache, or empty, if the wiki
    can't be reached."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"item-limits-{version}.json"
    if cache.exists():
        return json.loads(cache.read_text("utf-8"))
    try:
        limits = parse_item_limits(_get_text(f"{WIKI}/Module:ItemData/data?action=raw"))
    except Exception:
        limits = {}
    if not limits:
        older = sorted(CACHE_DIR.glob("item-limits-*.json"))
        return json.loads(older[-1].read_text("utf-8")) if older else {}
    cache.write_text(json.dumps(limits, ensure_ascii=False), encoding="utf-8")
    return limits


# -- ARAM: Mayhem augments ------------------------------------------------------
_AUGMENT = re.compile(r'^\t\["(.+?)"\]\s*=\s*\{', flags=re.M)  # start of an entry
# * [[File:Pentakill HEAVY mayhem augment.png|40px|link=]]'''POWER:''' Your champion's ...
_HEADLINER_AUGMENT = re.compile(
    r"^\*\s*(?:\[\[File:[^\]]*\]\])?'''([A-Z][A-Z0-9 '!-]+):'''\s*(.+)$", flags=re.M)


def parse_augments(lua: str) -> dict[str, str]:
    """{'Firebrand': 'Gold: Basic attacks on-hit apply a Burn ...', ...}"""
    out: dict[str, str] = {}
    chunks = _AUGMENT.split(lua)  # [before, name, body, name, body, ...]
    for name, body in zip(chunks[1::2], chunks[2::2]):
        tier = re.search(r'\["tier"\]\s*=\s*"(\w+)"', body)
        desc = (re.search(r'\["description"\]\s*=\s*"((?:[^"\\]|\\.)*)"', body)
                or re.search(r'\["description"\]\s*=\s*\[=*\[(.*?)\]=*\]', body, flags=re.S))
        notes = re.search(r'\["notes"\]\s*=\s*\[=\[(.*?)\]=\]', body, flags=re.S)
        if not desc:
            continue
        text = wikitext_to_plain(desc.group(1).replace('\\"', '"'))
        if notes:
            text += " Notes: " + wikitext_to_plain(notes.group(1).replace("*", " "))
        out[name] = f"{tier.group(1) if tier else '?'}: {text}"
    return out


def parse_headliner_augments(page: str) -> dict[str, str]:
    """Augments a headliner adds (e.g. Pentakill: HEAVY, POWER, THRASH, DOOM)."""
    return {name.strip(): "Headliner: " + wikitext_to_plain(text)
            for name, text in _HEADLINER_AUGMENT.findall(page)}


def mayhem_augments(version: str) -> dict[str, str]:
    """All ARAM: Mayhem augments with their exact values. Empty if the wiki can't be reached."""
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"augments-v2-{version}.json"
    if cache.exists():
        return json.loads(cache.read_text("utf-8"))
    try:
        augments = parse_augments(_get_text(f"{WIKI}/Module:MayhemAugmentData/data?action=raw"))
    except Exception:
        return {}
    try:
        known = {n.split(":", 1)[-1].strip().lower() for n in augments}  # "Pentakill: DOOM"
        for name, text in parse_headliner_augments(_get_text(f"{WIKI}/ARAM:_Mayhem?action=raw")).items():
            if name.lower() not in known:
                augments[name] = text
    except Exception:
        pass
    if augments:
        cache.write_text(json.dumps(augments, ensure_ascii=False), encoding="utf-8")
    return augments
