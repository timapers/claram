"""Settings: defaults, optionally overridden by config.json."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("ARAM_COACH_CONFIG", ROOT / "config.json"))


@dataclass
class Config:
    # Claude (through Claude Code, signed in with your Claude subscription)
    claude_model: str = "sonnet"         # sonnet (lighter on your limits) or opus, or a fixed version such as claude-opus-5-5
    effort: str = "low"                  # low = fastest (default); medium/high = more thorough but slower
    claude_path: str = ""                # empty = find it automatically
    effort_dead: str = "medium"          # used when there is time: the first augment choice, and
                                         # while you stay dead for a while. Same as effort = off
    game_plan: bool = True               # on the loading screen: skill order + strong augments
                                         # (one automatic request, also warms up the cache)

    # Game
    live_client_url: str = "https://127.0.0.1:2999"
    poll_interval_s: float = 1.0
    monitor: int = 1                     # 1 = primary monitor

    # Overlay
    overlay_anchor: str = "top-center"   # top-center, top-left or top-right
    overlay_x: int = 8                   # distance from the screen edge (pixels; not for top-center)
    overlay_y: int = 6                   # distance from the top, in pixels on a 1080p screen
                                         # (scales with your resolution); 6 = level with the KDA
    overlay_width: int = 400
    overlay_opacity: float = 0.86
    font_size: int = 11
    collapse_after_respawn_s: float = 6.0

    # Hotkeys (F1-F24). Besides the game plan on the loading screen, the coach only asks
    # Claude when you press one of the first two.
    hotkey_augments: str = "F7"          # read and rate the augment cards on screen
    hotkey_items: str = "F8"             # next items (accounts for your augments)
    hotkey_toggle: str = "F9"            # show/hide the overlay

    # Diagnostics
    dry_run: bool = False                # no Claude calls, fake advice (for testing)
    save_screenshots: bool = False


def load_config(path: Path = CONFIG_PATH) -> Config:
    cfg = Config()
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(Config)}
        for key, value in data.items():
            if key in known:
                setattr(cfg, key, value)
    return cfg
