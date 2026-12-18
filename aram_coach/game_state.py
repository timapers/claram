"""Turns the raw allgamedata into a compact overview for the advice."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

STAT_KEYS = [
    ("attackDamage", "AD"), ("abilityPower", "AP"), ("armor", "armor"),
    ("magicResist", "MR"), ("maxHealth", "HP"), ("attackSpeed", "AS"),
    ("critChance", "crit"), ("abilityHaste", "AH"), ("lifeSteal", "lifesteal"),
    ("omnivamp", "omnivamp"), ("moveSpeed", "MS"),
]
# The API gives these as a fraction (0.125 = 12.5% life steal): rounded to whole numbers
# they would always read 0.
PERCENT_STATS = {"lifeSteal", "omnivamp"}
# Champions the API renames while they are transformed: same champion, same kit.
FORM_NAMES = {"Mega Gnar": "Gnar"}


def _stat(key: str, label: str, value: float) -> str:
    if key in ("attackSpeed", "critChance"):
        return f"{label} {value:.2f}"
    if key in PERCENT_STATS:
        return f"{label} {value:.0%}"
    return f"{label} {value:.0f}"


@dataclass
class Player:
    champion: str
    team: str
    level: int
    kills: int
    deaths: int
    assists: int
    is_dead: bool
    respawn_timer: float
    items: list[str] = field(default_factory=list)
    spells: list[str] = field(default_factory=list)
    slots_used: int = 0   # inventory slots taken (0-6, trinket not counted)
    small_items: list[str] = field(default_factory=list)  # components, starter items, tier-1 boots

    @property
    def build_finished(self) -> bool:
        """Late game: all 6 slots hold a finished item."""
        return self.slots_used >= 6 and not self.small_items

    @property
    def kda(self) -> str:
        return f"{self.kills}/{self.deaths}/{self.assists}"

    def line(self) -> str:
        items = ", ".join(self.items) if self.items else "no items"
        return f"{self.champion} (lvl {self.level}, {self.kda}) - {items}"


@dataclass
class GameState:
    game_mode: str
    game_time: float
    me: Player
    allies: list[Player]
    enemies: list[Player]
    gold: float
    stats: dict[str, float]
    ability_levels: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        minutes, seconds = divmod(int(self.game_time), 60)
        stats = ", ".join(_stat(k, label, self.stats[k]) for k, label in STAT_KEYS if k in self.stats)
        status = "DEAD" if self.me.is_dead else "alive"
        if self.me.build_finished:
            full = " - INVENTORY FULL, all finished items"
        elif self.me.slots_used >= 6:
            full = (" - INVENTORY FULL, but not finished yet: "
                    + ", ".join(self.me.small_items) + " (component/starter item)")
        elif self.me.small_items:
            full = " - not finished yet: " + ", ".join(self.me.small_items)
        else:
            full = ""
        lines = [
            f"Mode: {self.game_mode}, game time {minutes}:{seconds:02d}",
            f"YOU: {self.me.champion} lvl {self.me.level}, KDA {self.me.kda}, "
            f"{self.gold:.0f} gold, {status}",
            f"  items ({self.me.slots_used}/6 slots{full}): {', '.join(self.me.items) or 'none'}",
            f"  spells: {', '.join(self.me.spells)}",
            f"  skill points: {' '.join(f'{k}{v}' for k, v in self.ability_levels.items()) or '?'}",
            f"  stats: {stats}",
            "ALLIES (your team):",
            *[f"  {p.line()}" for p in self.allies],
            "ENEMIES (the other team, the only opponents):",
            *[f"  {p.line()}" for p in self.enemies],
        ]
        return "\n".join(lines)


def _champion(raw: dict) -> str:
    name = raw.get("championName") or raw.get("rawChampionName") or "?"
    return FORM_NAMES.get(name, name)


def _player(raw: dict, is_small: Callable[[dict], bool] | None = None) -> Player:
    scores = raw.get("scores") or {}
    spells_raw = raw.get("summonerSpells") or {}
    spells = [s.get("displayName", "?") for s in spells_raw.values() if isinstance(s, dict)]
    raw_items = sorted(raw.get("items") or [], key=lambda i: i.get("slot", 0))
    items = [i.get("displayName", "?") for i in raw_items if not i.get("consumable")]
    slots_used = len({i.get("slot") for i in raw_items if 0 <= int(i.get("slot", 6)) <= 5})
    small = [i.get("displayName", "?") for i in raw_items
             if is_small and not i.get("consumable") and 0 <= int(i.get("slot", 6)) <= 5
             and is_small(i)]
    return Player(
        champion=_champion(raw),
        team=raw.get("team", "?"),
        level=int(raw.get("level") or 0),
        kills=int(scores.get("kills") or 0),
        deaths=int(scores.get("deaths") or 0),
        assists=int(scores.get("assists") or 0),
        is_dead=bool(raw.get("isDead")),
        respawn_timer=float(raw.get("respawnTimer") or 0.0),
        items=items,
        spells=spells,
        slots_used=slots_used,
        small_items=small,
    )


def _is_me(raw_player: dict, active: dict) -> bool:
    for key in ("riotId", "summonerName", "riotIdGameName"):
        mine = active.get(key)
        if mine and raw_player.get(key) == mine:
            return True
    return False


def parse(data: dict, is_small: Callable[[dict], bool] | None = None) -> GameState | None:
    """is_small(raw item) tells components/starter items apart from finished items."""
    active = data.get("activePlayer") or {}
    raw_players = data.get("allPlayers") or []
    me_raw = next((p for p in raw_players if _is_me(p, active)), None)
    if me_raw is None:
        return None  # e.g. spectator mode
    me = _player(me_raw, is_small)
    others = [_player(p) for p in raw_players if p is not me_raw]
    game = data.get("gameData") or {}
    return GameState(
        game_mode=str(game.get("gameMode", "?")),
        game_time=float(game.get("gameTime") or 0.0),
        me=me,
        allies=[p for p in others if p.team == me.team],
        enemies=[p for p in others if p.team != me.team],
        gold=float(active.get("currentGold") or 0.0),
        stats={k: float(v) for k, v in (active.get("championStats") or {}).items()
               if isinstance(v, (int, float))},
        ability_levels={slot: int((active.get("abilities") or {}).get(slot, {}).get("abilityLevel") or 0)
                        for slot in ("Q", "W", "E", "R") if slot in (active.get("abilities") or {})},
    )


def game_key(data: dict) -> list[str]:
    """Identifies a game: you and all players. The same game after a restart of the coach (or a
    short gap in the API) gives the same key. Without champions, because their names can change
    during a game (Gnar <-> Mega Gnar). A next game with the same ten players is told apart by
    its game time (App._tick) or its start time (load_saved_augments)."""
    active = data.get("activePlayer") or {}
    me = active.get("riotId") or active.get("summonerName") or "?"
    players = sorted(str(p.get("riotId") or p.get("summonerName")) for p in data.get("allPlayers") or [])
    return [str((data.get("gameData") or {}).get("gameMode")), me, *players]


def find_augment_fields(data, path: str = "") -> list[str]:
    """Finds fields with 'augment' in the name (to notice if Riot ever exposes them)."""
    found: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            sub = f"{path}.{key}" if path else key
            if "augment" in key.lower():
                found.append(sub)
            found.extend(find_augment_fields(value, sub))
    elif isinstance(data, list):
        for i, value in enumerate(data[:12]):
            found.extend(find_augment_fields(value, f"{path}[{i}]"))
    return found
