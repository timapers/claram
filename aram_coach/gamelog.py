"""A log per game, to improve the coach afterwards by looking at what really happened.

logs/games/<date>-<time>-<champion>/
  start.json        raw game data (Live Client API) at the start
  end.json          raw game data just before the game ended (final items, KDA, levels)
  snapshots.jsonl   raw game data every minute (one JSON per line)
  events.jsonl      everything the coach did, one JSON per line: hotkeys, what Claude was
                    asked and answered, clicks on the choice screen with the measured values,
                    picks, rerolls, errors
  shot-*.jpg        the screenshots Claude read (F7) and the chat after a random augment

Everything stays on your PC. Zip the folder of a game to share it.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

SNAPSHOT_EVERY_S = 60.0


class GameLog:
    def __init__(self, root: Path):
        self.root = root
        self.dir: Path | None = None
        self.game_time = 0.0
        self.last_data: dict | None = None
        self.last_snapshot = 0.0
        self.lock = threading.Lock()

    def start(self, data: dict, champion: str, folder: str | None = None,
              game_time: float = 0.0) -> str:
        """Opens the folder of a new game (or the existing one after a restart). Returns its name."""
        with self.lock:
            name = folder or f"{time.strftime('%Y%m%d-%H%M%S')}-{_safe(champion)}"
            self.dir = self.root / "games" / name
            self.dir.mkdir(parents=True, exist_ok=True)
            start = self.dir / "start.json"
            if not start.exists():
                start.write_text(json.dumps(data, indent=1), encoding="utf-8")
            self.last_data, self.last_snapshot = data, time.monotonic()
            self.game_time = game_time
            return name

    def update(self, data: dict, game_time: float) -> None:
        """Call on every poll: keeps the latest data and writes a snapshot every minute."""
        with self.lock:
            if self.dir is None:
                return
            self.last_data, self.game_time = data, game_time
            if time.monotonic() - self.last_snapshot < SNAPSHOT_EVERY_S:
                return
            self.last_snapshot = time.monotonic()
            self._append("snapshots.jsonl", data)

    def event(self, kind: str, **fields) -> None:
        with self.lock:
            if self.dir is None:
                return
            self._append("events.jsonl", {"time": time.strftime("%H:%M:%S"),
                                          "game_time": round(self.game_time), "event": kind,
                                          **fields})

    def image(self, prefix: str, jpeg: bytes) -> str:
        """Saves a screenshot in the game folder. Returns the file name (for the events)."""
        with self.lock:
            if self.dir is None:
                return ""
            name = f"{prefix}-{time.strftime('%H%M%S')}.jpg"
            (self.dir / name).write_bytes(jpeg)
            return name

    def end(self) -> None:
        with self.lock:
            if self.dir is None:
                return
            if self.last_data is not None:
                (self.dir / "end.json").write_text(json.dumps(self.last_data, indent=1),
                                                   encoding="utf-8")
            self.dir = None

    def _append(self, file: str, record: dict) -> None:
        assert self.dir is not None
        try:
            with open(self.dir / file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass  # a log must never break the coach


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "", name) or "game"
