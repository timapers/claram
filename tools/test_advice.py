"""Test het echte Claude-advies los van de overlay.

Gebruik:  python tools/test_advice.py screenshot.png [--state gamestate.json]

De gamestate komt, in deze volgorde, uit:
  1. --state: een bewaarde allgamedata-JSON (de app bewaart er een per game in logs/);
  2. de lopende game (als League nu draait);
  3. anders een NAGEMAAKTE game (Ezreal tegen Zed/Soraka/Vlad/Malphite/Kai'Sa).
     Het advies past dan NIET bij de game op je screenshot: alleen bedoeld om te zien
     of Claude de kaarten leest.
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
from aram_coach import capture, game_state  # noqa: E402
from aram_coach.advisor import Advisor  # noqa: E402
from aram_coach.champions import Champions  # noqa: E402
from aram_coach.config import load_config  # noqa: E402
from aram_coach.items import load_aram_items  # noqa: E402
from aram_coach.live_client import LiveClient  # noqa: E402


def main() -> None:
    from PIL import Image

    parser = argparse.ArgumentParser()
    parser.add_argument("screenshot", nargs="?")
    parser.add_argument("--state", help="allgamedata-JSON, bv. uit logs/")
    args = parser.parse_args()
    cfg = load_config()

    shot = None
    if args.screenshot:
        shot = capture.crop_center(Image.open(args.screenshot).convert("RGB")).jpeg()

    if args.state:
        data, source = json.loads(Path(args.state).read_text("utf-8")), f"bestand {args.state}"
    elif (data := LiveClient(cfg.live_client_url).all_game_data()) is not None:
        source = "lopende game"
    else:
        data, source = mock_live_client.snapshot(), "NAGEMAAKTE game (advies past niet bij je screenshot!)"
        data["allPlayers"][0]["isDead"] = True
    state = game_state.parse(data)
    if state is None:
        sys.exit("Kon jouw champion niet vinden in de gamestate.")
    patch, items = load_aram_items()
    advisor = Advisor(cfg, items, patch, Champions(patch))
    print(f"Gamestate uit: {source}\n")
    print(state.summary(), "\n")
    print(advisor.kits_text(state)[:1500], "...\n")
    started = time.monotonic()
    advice = advisor.advise(state, shot)
    print(f"Antwoord in {time.monotonic() - started:.1f}s")
    print(advice.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
