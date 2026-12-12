"""Instellingen: standaardwaarden, eventueel overschreven door config.json."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(os.environ.get("ARAM_COACH_CONFIG", ROOT / "config.json"))


@dataclass
class Config:
    # Claude (via Claude Code, ingelogd met je Claude-abonnement)
    claude_model: str = "opus"           # opus of sonnet (sonnet verbruikt minder van je limiet)
    effort: str = "low"                  # low = snelst; medium/high = grondiger maar trager
    claude_path: str = ""                # leeg = automatisch zoeken

    # Game
    live_client_url: str = "https://127.0.0.1:2999"
    poll_interval_s: float = 1.0
    augment_levels: list[int] = field(default_factory=lambda: [3, 7, 11, 15])
    screenshot_delay_s: float = 1.2      # wachten tot het keuzescherm getekend is
    monitor: int = 1                     # 1 = hoofdscherm

    # Overlay
    overlay_x: int = 12
    overlay_y: int = 12
    overlay_width: int = 400
    overlay_opacity: float = 0.86
    font_size: int = 11
    collapse_after_respawn_s: float = 6.0

    # Sneltoetsen (F1-F24)
    hotkey_analyze: str = "F7"
    hotkey_toggle: str = "F8"

    # Diagnose
    dry_run: bool = False                # geen Claude-call, nep-advies (om te testen)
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
