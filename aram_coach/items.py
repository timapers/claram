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


def filter_items(item_json: dict) -> list[str]:
    """All finished, buyable items on ARAM (including cheap and starter items) as
    'Name (price): short description'. Components and consumables are left out."""
    out: dict[str, str] = {}
    for item in item_json.get("data", {}).values():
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
        if not (is_boots or is_final):
            continue
        name = _clean(item.get("name", "?"))
        desc = _clean(item.get("plaintext", ""))
        label = " [start-item]" if total < 1000 and not is_boots else ""
        out[name] = f"{name} ({total}){label}" + (f": {desc}" if desc else "")
    return sorted(out.values())


def load_aram_items() -> tuple[str, list[str]]:
    """(patch version, item lines). Falls back to the cache if the internet fails."""
    CACHE_DIR.mkdir(exist_ok=True)
    try:
        version = _get_json(f"{DDRAGON}/api/versions.json")[0]
    except Exception:
        cached = sorted(CACHE_DIR.glob("items-v2-*.json"))
        if not cached:
            return "?", []
        return cached[-1].stem.removeprefix("items-v2-"), json.loads(cached[-1].read_text("utf-8"))
    cache_file = CACHE_DIR / f"items-v2-{version}.json"  # v2: includes cheap and starter items
    if cache_file.exists():
        return version, json.loads(cache_file.read_text("utf-8"))
    try:
        items = filter_items(_get_json(f"{DDRAGON}/cdn/{version}/data/en_US/item.json"))
    except Exception:
        return version, []
    cache_file.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return version, items
