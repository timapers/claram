"""Champion-kits voor het advies, per patch gecachet.

- Data Dragon (Riot): namen, rollen, resource en de abilitylijst.
- LoL-wiki: per ability de beschrijving met exacte scalings en cooldowns, plus de
  ARAM-balansaanpassingen. Faalt de wiki, dan valt het terug op de Data Dragon-tekst
  (mechanics en schadetypes, zonder getallen).
"""
from __future__ import annotations

import json
import re
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import wiki
from .items import CACHE_DIR, DDRAGON

SLOTS = ["Q", "W", "E", "R"]


def _get_json(url: str):
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def clean_tooltip(text: str) -> str:
    text = re.sub(r"\{\{[^}]*\}\}", "", text or "")
    text = re.sub(r"<br\s*/?>", " ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\(\s*\)", "", text)
    return re.sub(r"\s+", " ", text).replace(" .", ".").replace(" ,", ",").strip()


def _norm(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def format_kit(champ: dict, wiki_texts: dict[str, str | None] | None = None,
               aram_mods: str = "") -> str:
    wiki_texts = wiki_texts or {}
    head = f"{champ['name']} ({', '.join(champ.get('tags', []))}), resource: {champ.get('partype', '?')}"
    if aram_mods:
        head += f". ARAM-balans: {aram_mods}"
    lines = [head]
    passive = champ.get("passive") or {}
    p_text = wiki_texts.get("P") or clean_tooltip(passive.get("description", ""))
    lines.append(f"  Passive {passive.get('name', '?')}: {p_text}")
    for slot, spell in zip(SLOTS, champ.get("spells", [])):
        text = wiki_texts.get(slot) or clean_tooltip(spell.get("tooltip") or spell.get("description", ""))
        lines.append(f"  {slot} {spell.get('name', '?')}: {text}")
    return "\n".join(lines)


class Champions:
    """Zoekt kits op naam zoals de Live Client API ze geeft ("Kai'Sa", "Nunu & Willump")."""

    def __init__(self, version: str):
        self.version = version
        self._index: dict[str, str] | None = None
        self._kits: dict[str, str] = {}
        self._tags: dict[str, list[str]] = {}
        self._lock = threading.Lock()
        self._aram_mods: dict[str, dict[str, float]] | None = None
        self.use_wiki = True

    def _load_index(self) -> dict[str, str]:
        if self._index is None:
            cache = CACHE_DIR / f"champions-{self.version}.json"
            try:
                if cache.exists():
                    data = json.loads(cache.read_text("utf-8"))
                else:
                    data = _get_json(f"{DDRAGON}/cdn/{self.version}/data/en_US/champion.json")
                    CACHE_DIR.mkdir(exist_ok=True)
                    cache.write_text(json.dumps(data), encoding="utf-8")
            except Exception:
                data = {"data": {}}
            self._index = {}
            for champ_id, champ in data.get("data", {}).items():
                self._index[_norm(champ.get("name", ""))] = champ_id
                self._index[_norm(champ_id)] = champ_id
                self._tags[champ_id] = champ.get("tags", [])
        return self._index

    def champ_id(self, name: str) -> str | None:
        return self._load_index().get(_norm(name))

    def tags(self, name: str) -> list[str]:
        cid = self.champ_id(name)
        return self._tags.get(cid, []) if cid else []

    def kit(self, name: str) -> str | None:
        with self._lock:
            cid = self.champ_id(name)
            if cid is None:
                return None
            if cid not in self._kits:
                cache = CACHE_DIR / f"champ-{self.version}-{cid}.json"
                try:
                    if cache.exists():
                        champ = json.loads(cache.read_text("utf-8"))
                    else:
                        champ = _get_json(f"{DDRAGON}/cdn/{self.version}/data/en_US/champion/{cid}.json")["data"][cid]
                        cache.write_text(json.dumps(champ), encoding="utf-8")
                except Exception:
                    return None
                self._kits[cid] = self._build_kit(champ)
            return self._kits[cid]

    def _build_kit(self, champ: dict) -> str:
        if not self.use_wiki:
            return format_kit(champ)
        name = champ["name"]
        abilities = {"P": (champ.get("passive") or {}).get("name")}
        abilities.update({slot: sp.get("name") for slot, sp in zip(SLOTS, champ.get("spells", []))})
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = {slot: pool.submit(wiki.ability_text, self.version, name, ab)
                       for slot, ab in abilities.items() if ab}
            texts = {slot: f.result() for slot, f in futures.items()}
        if self._aram_mods is None:
            self._aram_mods = wiki.aram_modifiers(self.version)
        mods = wiki.format_modifiers(self._aram_mods.get(name, {}))
        return format_kit(champ, texts, mods)

    def prefetch(self, names: list[str]) -> None:
        """Alle kits parallel ophalen (bij de start van een game)."""
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.kit, names))
