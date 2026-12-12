"""Reads Riot's official Live Client Data API (local, port 2999)."""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request

# The game uses a self-signed certificate on localhost.
_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE


class LiveClient:
    def __init__(self, base_url: str, timeout: float = 1.5):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def all_game_data(self) -> dict | None:
        """Full game state, or None if there is no (loaded) game."""
        url = f"{self.base_url}/liveclientdata/allgamedata"
        try:
            ctx = _SSL if url.startswith("https") else None
            with urllib.request.urlopen(url, timeout=self.timeout, context=ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError):
            return None
        # During the loading screen the API answers with an error object.
        if not isinstance(data, dict) or "allPlayers" not in data:
            return None
        return data
