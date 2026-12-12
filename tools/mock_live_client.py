"""Nagemaakte Live Client API om zonder League te testen.

Gebruik:  python tools/mock_live_client.py
en zet in config.json:  "live_client_url": "http://127.0.0.1:2999", "dry_run": true

Scenario (versneld): start op level 3, sterft op 20s (level 7), respawnt op 32s,
sterft opnieuw op 50s zonder level-drempel (alleen itemadvies).
"""
from __future__ import annotations

import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

START = time.monotonic()


def item(name: str, item_id: int, slot: int) -> dict:
    return {"displayName": name, "itemID": item_id, "slot": slot, "count": 1, "consumable": False}


def player(champ: str, team: str, name: str, level: int, kda=(0, 0, 0), items=(), dead=False) -> dict:
    return {
        "championName": champ, "team": team, "riotId": f"{name}#EUW", "summonerName": name,
        "level": level, "isDead": dead, "respawnTimer": 9.0 if dead else 0.0,
        "scores": {"kills": kda[0], "deaths": kda[1], "assists": kda[2], "creepScore": 0, "wardScore": 0},
        "items": [item(n, 1000 + i, i) for i, n in enumerate(items)],
        "summonerSpells": {"summonerSpellOne": {"displayName": "Flash"},
                           "summonerSpellTwo": {"displayName": "Mark"}},
    }


def snapshot() -> dict:
    t = time.monotonic() - START
    level = 3 if t < 15 else 7 if t < 45 else 8
    dead = 20 <= t < 32 or 50 <= t < 60
    me_items = [] if t < 15 else ["Kraken Slayer", "Berserker's Greaves"]
    me = player("Ezreal", "ORDER", "Speler", level, (2, 1 if t < 50 else 2, 3), me_items, dead)
    return {
        "activePlayer": {
            "riotId": "Speler#EUW", "summonerName": "Speler", "level": level, "currentGold": 1450.0,
            "abilities": {"Q": {"abilityLevel": min(5, (level + 1) // 2)}, "W": {"abilityLevel": 1},
                          "E": {"abilityLevel": max(1, level // 3)}, "R": {"abilityLevel": 1 if level >= 6 else 0}},
            "championStats": {"attackDamage": 132, "abilityPower": 20, "armor": 58, "magicResist": 42,
                              "maxHealth": 1480, "attackSpeed": 1.12, "critChance": 0.2,
                              "abilityHaste": 25, "lifeSteal": 0.0, "moveSpeed": 390},
        },
        "allPlayers": [
            me,
            player("Leona", "ORDER", "Ally1", level, (0, 1, 6), ["Locket of the Iron Solari"]),
            player("Brand", "ORDER", "Ally2", level, (3, 2, 2), ["Liandry's Torment"]),
            player("Garen", "ORDER", "Ally3", level, (1, 1, 1), ["Stridebreaker"]),
            player("Sona", "ORDER", "Ally4", level, (0, 0, 7), ["Moonstone Renewer"]),
            player("Zed", "CHAOS", "Enemy1", level + 1, (4, 1, 1), ["Youmuu's Ghostblade"]),
            player("Soraka", "CHAOS", "Enemy2", level, (0, 1, 8), ["Moonstone Renewer"]),
            player("Vladimir", "CHAOS", "Enemy3", level, (3, 2, 1), ["Riftmaker"]),
            player("Malphite", "CHAOS", "Enemy4", level, (1, 2, 4), ["Sunfire Aegis"]),
            player("Kai'Sa", "CHAOS", "Enemy5", level, (2, 2, 2), ["Guinsoo's Rageblade"]),
        ],
        "events": {"Events": [{"EventID": 0, "EventName": "GameStart", "EventTime": 0.0}]},
        "gameData": {"gameMode": "KIWI", "gameTime": round(t, 1), "mapName": "Map12", "mapNumber": 12},
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/liveclientdata/allgamedata"):
            body = json.dumps(snapshot()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    print("Mock Live Client API op http://127.0.0.1:2999 (Ctrl+C om te stoppen)")
    HTTPServer(("127.0.0.1", 2999), Handler).serve_forever()
