"""Exact ability scalings and ARAM balance changes from the official LoL wiki.

- Abilities:    Template:Data_<Champion>/<Ability>  (wikitext with e.g. '|leveling = ...')
- ARAM balance: Module:ChampionData/data            (["aram"] = { ["dmg_dealt"] = 0.95, ... })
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
    return args[0]                                # as, ap, fd, sbc, ci, tt, pplevel, ...


def wikitext_to_plain(text: str) -> str:
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    for _ in range(12):                           # nested templates from the inside out
        new = _TEMPLATE.sub(lambda m: _render_template(m.group(1)), text)
        if new == text:
            break
        text = new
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
