"""Tests the real Claude advice without the overlay.

Usage:  python tools/test_advice.py [screenshot.png] [--state gamestate.json]
  With a screenshot: rates the augment cards (like F7). Without: item advice (like F8).

The game state comes from, in this order:
  1. --state: a saved allgamedata JSON (the app saves one per game in logs/);
  2. the running game (if League is running now);
  3. otherwise a FAKE game (Ezreal vs Zed/Soraka/Vlad/Malphite/Kai'Sa).
     The advice then does NOT match the game on your screenshot: only meant to see
     whether Claude reads the cards.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import mock_live_client  # noqa: E402
from aram_coach import capture, game_state, wiki  # noqa: E402
from aram_coach.advisor import Advisor  # noqa: E402
from aram_coach.champions import Champions  # noqa: E402
from aram_coach.config import load_config  # noqa: E402
from aram_coach.items import load_aram_items, load_item_crit  # noqa: E402
from aram_coach.live_client import LiveClient  # noqa: E402


def main() -> None:
    from PIL import Image

    parser = argparse.ArgumentParser()
    parser.add_argument("screenshot", nargs="?")
    parser.add_argument("--state", help="allgamedata JSON, e.g. from logs/")
    args = parser.parse_args()
    cfg = load_config()

    shot = None
    if args.screenshot:
        shot = capture.crop_center(Image.open(args.screenshot).convert("RGB")).jpeg()

    if args.state:
        data, source = json.loads(Path(args.state).read_text("utf-8")), f"file {args.state}"
    elif (data := LiveClient(cfg.live_client_url).all_game_data()) is not None:
        source = "running game"
    else:
        data, source = mock_live_client.snapshot(), "FAKE game (advice won't match your screenshot!)"
        data["allPlayers"][0]["isDead"] = True
    state = game_state.parse(data)
    if state is None:
        sys.exit("Could not find your champion in the game state.")
    patch, items = load_aram_items()
    advisor = Advisor(cfg, items, patch, Champions(patch), wiki.mayhem_augments(patch),
                      load_item_crit(patch))
    print(f"Game state from: {source}\n")
    print(state.summary(), "\n")
    print(advisor.kits_text(state)[:1500], "...\n")
    started = time.monotonic()
    advice = advisor.advise(state, shot)
    print(f"Answer in {time.monotonic() - started:.1f}s")
    print(advice.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
