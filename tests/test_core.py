import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import pytest

import mock_live_client
from aram_coach import game_state, triggers
from aram_coach.advisor import SCHEMA, Advice, Advisor
from aram_coach.config import Config
from aram_coach.hotkeys import _vk
from aram_coach.items import filter_items


def make_state(level=3, dead=False, game_time=5.0):
    data = mock_live_client.snapshot()
    data["gameData"]["gameTime"] = game_time
    me = data["allPlayers"][0]
    me["level"], me["isDead"] = level, dead
    return game_state.parse(data)


def test_parse_splits_teams():
    s = make_state()
    assert s.me.champion == "Ezreal"
    assert len(s.allies) == 4 and len(s.enemies) == 5
    assert all(p.team == "CHAOS" for p in s.enemies)
    text = s.summary()
    assert "JIJ: Ezreal" in text and "Zed" in text and "AD 132" in text


def test_parse_matches_on_summoner_name_without_riot_id():
    data = mock_live_client.snapshot()
    for p in [data["activePlayer"], *data["allPlayers"]]:
        p.pop("riotId", None)
    assert game_state.parse(data).me.champion == "Ezreal"


def test_parse_spectator_returns_none():
    data = mock_live_client.snapshot()
    data["activePlayer"] = {}
    assert game_state.parse(data) is None


def test_find_augment_fields():
    assert game_state.find_augment_fields({"a": [{"Augments": []}]}) == ["a[0].Augments"]


def test_triggers_full_flow():
    t = triggers.TriggerState([3, 7, 11, 15])
    # start: fontein, level 3 -> augment
    assert t.update(make_state(3, game_time=2), 0) == [triggers.AUGMENT]
    assert t.update(make_state(3, game_time=3), 1) == []          # al bezig
    t.on_augment_result(3, True, 2)
    assert t.update(make_state(3, game_time=70), 10) == []
    # level 7 bereikt terwijl je leeft: nog niets
    assert t.update(make_state(7, game_time=80), 11) == []
    # sterven -> augment (niet ook nog items)
    assert t.update(make_state(7, dead=True, game_time=90), 12) == [triggers.AUGMENT]
    t.on_augment_result(7, False, 13)                              # kaarten nog niet zichtbaar
    assert t.update(make_state(7, dead=True, game_time=91), 14) == []   # wacht retry-delay
    assert t.update(make_state(7, dead=True, game_time=93), 16) == [triggers.AUGMENT]
    t.on_augment_result(7, True, 17)
    # respawn
    assert t.update(make_state(7, game_time=100), 20) == [triggers.RESPAWNED]
    # sterven zonder drempel -> enkel items
    assert t.update(make_state(8, dead=True, game_time=150), 30) == [triggers.ITEMS]


def test_triggers_give_up_after_misses():
    t = triggers.TriggerState([3, 7])
    t.handled.add(3)
    for i in range(triggers.MAX_MISSES):
        assert t.update(make_state(7, dead=True, game_time=100), 100 + i * 10) == [triggers.AUGMENT]
        t.on_augment_result(7, False, 101 + i * 10)
    assert 7 in t.handled


def test_filter_items():
    raw = {"data": {
        "1": {"name": "Kraken Slayer", "gold": {"total": 3000, "purchasable": True}, "maps": {"12": True}, "tags": ["Damage"]},
        "2": {"name": "B. F. Sword", "gold": {"total": 1300, "purchasable": True}, "maps": {"12": True}, "into": ["1"]},
        "3": {"name": "Berserker's Greaves", "gold": {"total": 1100, "purchasable": True}, "maps": {"12": True}, "tags": ["Boots"]},
        "4": {"name": "Rift-only", "gold": {"total": 3000, "purchasable": True}, "maps": {"12": False}},
        "5": {"name": "Health Potion", "gold": {"total": 50, "purchasable": True}, "maps": {"12": True}, "tags": ["Consumable"]},
        "6": {"name": "Champ item", "gold": {"total": 3000, "purchasable": True}, "maps": {"12": True}, "requiredChampion": "Gangplank"},
    }}
    raw["data"]["7"] = {"name": "Guardian's Orb", "gold": {"total": 950, "purchasable": True},
                        "maps": {"12": True}, "tags": ["SpellDamage"]}
    raw["data"]["8"] = {"name": "Mejai's Soulstealer", "gold": {"total": 1235, "purchasable": True},
                        "maps": {"12": True}, "tags": ["SpellDamage"]}
    lines = filter_items(raw)
    names = [line.split(" (")[0] for line in lines]
    assert names == ["Berserker's Greaves", "Guardian's Orb", "Kraken Slayer", "Mejai's Soulstealer"]
    assert "Guardian's Orb (950) [start-item]" in lines


def test_advisor_dry_run_and_owned_augments():
    adv = Advisor(Config(dry_run=True), ["Kraken Slayer (3000): x"], "26.24")
    a = adv.advise(make_state(), b"jpeg", ["Augment X"])
    assert a.cards_visible and a.augments[0].name == "Testaugment A" and 0 <= a.augments[0].x <= 1
    content = adv._user_content(make_state(), b"jpeg", ["Augment X", "onbekend"])
    assert content[0]["type"] == "image"
    assert "al heeft: Augment X; onbekend" in content[1]["text"]
    assert "patch 26.24" in adv.system


def test_schema_matches_model():
    assert set(SCHEMA["required"]) == set(Advice.model_fields)
    Advice.model_validate({"cards_visible": False, "augments": [], "items": []})


def test_vk():
    assert _vk("F7") == 0x76 and _vk("f12") == 0x7B
    with pytest.raises(ValueError):
        _vk("Q")


def test_clean_tooltip():
    from aram_coach.champions import clean_tooltip
    raw = "Deals <physicalDamage>{{ damage }} physical damage</physicalDamage> and slows.{{ x }}<br>Next."
    assert clean_tooltip(raw) == "Deals physical damage and slows. Next."


def test_skill_levels_in_summary():
    assert "skillpunten: Q2 W1 E1 R0" in make_state(3).summary()


# -- augmentkeuzes via klikken ------------------------------------------------
import random

from PIL import Image

from aram_coach.augment_tracker import HIDDEN, PICKED, REROLL, AugmentTracker, Card
from aram_coach.capture import Shot

W, H = 1000, 600
CARD_XS = [0.3, 0.5, 0.7]


def _noise(seed, size):
    """Willekeurige blokken (zoals kaartart of de spelwereld, niet pixelruis)."""
    rnd = random.Random(seed)
    small = (max(1, size[0] // 20), max(1, size[1] // 20))
    raw = bytes(rnd.randrange(256) for _ in range(small[0] * small[1] * 3))
    return Image.frombytes("RGB", small, raw).resize(size, Image.NEAREST)


def screen(card_seeds, background=(40, 40, 50)):
    img = Image.new("RGB", (W, H), background)
    for x, seed in zip(CARD_XS, card_seeds):
        cw, ch = int(W * 0.17), int(H * 0.7)
        img.paste(_noise(seed, (cw, ch)), (int(W * x) - cw // 2, (H - ch) // 2))
    return img


def make_tracker():
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=100, top=50)
    t.open_round(7, [Card("B", 0.5), Card("A", 0.3), Card("C", 0.7)], shot, top=0.15, bottom=0.85)
    return t, shot


def thumb(img):
    return Shot(img, 100, 50).thumb()


def test_card_at_maps_clicks():
    t, shot = make_tracker()
    assert [c.name for c in t.round.cards] == ["A", "B", "C"]          # links -> rechts
    assert t.card_at(100 + int(W * 0.31), 50 + H // 2) == 0
    assert t.card_at(100 + int(W * 0.69), 50 + H // 2) == 2
    assert t.card_at(100 + int(W * 0.05), 50 + H // 2) is None          # naast de kaarten
    assert t.card_at(100 + int(W * 0.5), 50 + int(H * 0.92)) is None    # onder de kaart (reroll/verberg)


def test_classify_pick_hide_reroll_and_noise():
    t, shot = make_tracker()
    before = shot.thumb()
    world = thumb(_noise(99, (W, H)))                                   # scherm dicht: spelwereld
    assert t.classify(before, world, 1) == (PICKED, 1)                  # klik op kaart 2
    assert t.classify(before, world, None) == (HIDDEN, None)            # klik op 'verbergen'
    rerolled = thumb(screen([1, 7, 3]))                                 # middelste kaart nieuw
    assert t.classify(before, rerolled, None) == (REROLL, 1)            # klik op reroll-knop
    hover = thumb(screen([1, 2, 3], background=(48, 48, 58)))
    assert t.classify(before, hover, 1) == (None, None)
    assert t.record_pick(1) == "B" and t.owned == ["B"] and not t.is_open()


def test_hide_and_reopen():
    t, shot = make_tracker()
    t.hide()
    assert t.is_hidden() and not t.is_open()
    assert not t.expire(t.round.opened_at + 1000)                       # verborgen: verloopt niet
    assert not t.looks_open_again(thumb(_noise(99, (W, H))))
    assert t.looks_open_again(thumb(screen([1, 2, 3])))
    t.reopen()
    assert t.is_open() and t.same_cards(["a", "B", "c"])


def test_round_expires_as_unknown():
    t, _ = make_tracker()
    assert t.expire(t.round.opened_at + 1000)
    assert t.owned == ["onbekend"]


def test_reroll_with_same_card_frame():
    """Kaarten van dezelfde tier: zelfde kader, alleen het icoon in het midden verandert."""
    t = AugmentTracker()
    def framed(icon_seeds):
        img = screen([5, 5, 5])                                          # identieke 'kaders'
        for x, seed in zip(CARD_XS, icon_seeds):
            img.paste(_noise(seed, (90, 90)), (int(W * x) - 45, int(H * 0.35)))
        return img
    shot = Shot(framed([1, 2, 3]), 100, 50)
    t.open_round(7, [Card("A", 0.3), Card("B", 0.5), Card("C", 0.7)], shot, top=0.15, bottom=0.85)
    after = thumb(framed([1, 9, 3]))
    assert t.classify(shot.thumb(), after, None) == (REROLL, 1)


def test_reroll_seen_against_reference_when_before_already_changed():
    t, shot = make_tracker()
    rerolled = thumb(screen([1, 7, 3]))
    assert t.classify(rerolled, rerolled, None) == (REROLL, 1)          # 'voor' was al veranderd


def test_ratings_and_rerolled_marker():
    adv = Advisor(Config(dry_run=True), [], "?")
    a = adv.advise(make_state(), b"jpeg", [], rerolled=[2])             # C staat rechts (x=0.8)
    assert {p.name: p.rating for p in a.augments} == {
        "Testaugment A": "good", "Testaugment B": "ok", "Testaugment C": "bad"}
    assert [p.name for p in a.augments if p.rerolled] == ["Testaugment C"]
    assert "positie 3e van links" in adv._user_content(make_state(), b"j", [], [2])[1]["text"]


def test_random_augment_replaced_by_chat_result():
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=0, top=0)
    t.open_round(3, [Card("Prismatic Roll", 0.3, random=True), Card("B", 0.5), Card("C", 0.7)],
                 shot, top=0.15, bottom=0.85)
    assert t.record_pick(0) == "Prismatic Roll" and t.last_pick_random
    t.replace_last("Prismatic Roll", "Dual Wield (via Prismatic Roll)")
    assert t.owned_for_advice() == ["Dual Wield (via Prismatic Roll)"]
    assert t.owned == ["Dual Wield (via Prismatic Roll)"]
    adv = Advisor(Config(dry_run=True), [], "?")
    a = adv.advise(make_state(), None, t.owned, chat=(b"jpeg", "Prismatic Roll"))
    assert a.gained_augment == "Testprismatic" and a.items
    content = adv._user_content(make_state(), None, t.owned, chat=(b"j", "Prismatic Roll"))
    assert content[0]["type"] == "image" and "Prismatic Roll" in content[1]["text"]


def test_quest_effect_goes_with_owned_augment():
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=0, top=0)
    quest = "Quest: koop Rabadon's Deathcap en Zhonya's Hourglass, krijg Wooglet's Witchcap"
    t.open_round(3, [Card("Quest: Wooglet's Witchcap", 0.3, effect=quest), Card("B", 0.5)],
                 shot, top=0.15, bottom=0.85)
    t.record_pick(0)
    assert t.owned_for_advice() == [f"Quest: Wooglet's Witchcap ({quest})"]
    text = Advisor(Config(dry_run=True), [], "?")._user_content(make_state(), None, t.owned_for_advice())[0]["text"]
    assert "Zhonya's Hourglass" in text
