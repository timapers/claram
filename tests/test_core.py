import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import pytest

import mock_live_client
from aram_coach import game_state
from aram_coach.advisor import SCHEMAS, Advice, Advisor, ChatShot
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
    assert "YOU: Ezreal" in text and "Zed" in text and "AD 132" in text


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


LIMITS = {"Fatality": ["Black Cleaver", "Last Whisper", "Lord Dominik's Regards", "Serylda's Grudge"],
          "Lifeline": ["Maw of Malmortius", "Sterak's Gage"]}
LIMIT_ITEMS = ["Black Cleaver (3000) | from Phage + Kindlegem + Pickaxe",
               "Death's Dance (3300) | from Pickaxe + Chain Vest",
               "Lord Dominik's Regards (3100) | from Last Whisper + B. F. Sword",
               "Maw of Malmortius (3100) | from Hexdrinker + Caulfield's Warhammer",
               "Serylda's Grudge (3000) | from Last Whisper + Caulfield's Warhammer",
               "Sterak's Gage (3200) | from Giant's Belt + Tunneler",
               "[component] Last Whisper (1450) | from Long Sword + Pickaxe"]


def test_item_limits_from_the_wiki():
    from aram_coach.wiki import parse_item_limits
    lua = ('return {\n    ["Black Cleaver"] = {\n        ["itemlimit"] = "Fatality",\n'
           '        ["modes"] = {\n            ["aram"] = true,\n        },\n    },\n'
           '    ["Last Whisper"] = {\n        ["itemlimit"] = "Fatality",\n'
           '        ["modes"] = {\n            ["aram"] = true,\n        },\n    },\n'
           '    ["Void Immolation"] = {\n        ["itemlimit"] = "Immolate",\n'
           '        ["modes"] = {\n            ["aram"] = false,\n        },\n    },\n'
           '    ["Momentum Item"] = {\n        ["itemlimit"] = "Momentum",\n'
           '        ["modes"] = {\n            ["aram"] = true,\n        },\n    },\n}')
    assert parse_item_limits(lua) == {"Fatality": ["Black Cleaver", "Last Whisper"]}


def test_advice_never_asks_for_a_second_item_of_a_limit_group():
    """Naafiri game: Black Cleaver built, then Serylda's Grudge advised three times, which the
    shop refused (both are Fatality items)."""
    from aram_coach.advisor import ItemPick
    adv = Advisor(Config(dry_run=True), LIMIT_ITEMS, "?", item_limits=LIMITS)
    assert "- Fatality: Black Cleaver, Last Whisper" in adv.system
    state = make_state()
    state.me.items = ["Eclipse", "Plated Steelcaps", "Black Cleaver"]
    text = adv.limits_text(state)
    assert "Black Cleaver (Fatality: no Lord Dominik's Regards, Serylda's Grudge)" in text
    advice = Advice(cards_visible=False, augments=[], items=[
        ItemPick(name="Serylda's Grudge", reason="armor pen"),
        ItemPick(name="Maw of Malmortius", reason="vs Brand"),
        ItemPick(name="Sterak's Gage", reason="second Lifeline")])
    assert adv._limit_conflicts(advice, state) == ["Serylda's Grudge (holds Black Cleaver)",
                                                   "Sterak's Gage (holds Maw of Malmortius)"]
    advice.items[0].sell = "Black Cleaver"                              # swap: allowed
    assert adv._limit_conflicts(advice, state) == ["Sterak's Gage (holds Maw of Malmortius)"]
    # A held component that builds into the advised item is fine.
    state.me.items = ["Last Whisper"]
    advice = Advice(cards_visible=False, augments=[], items=[ItemPick(name="Serylda's Grudge", reason="")])
    assert adv._limit_conflicts(advice, state) == []
    assert "it can still become Lord Dominik's Regards, Serylda's Grudge" in adv.limits_text(state)


def test_no_selling_while_a_slot_is_free():
    """Caitlyn, 20 December: 5/6 slots and "Bloodthirster, sell Rapid Firecannon"."""
    from aram_coach.advisor import ItemPick
    adv = Advisor(Config(dry_run=True), LIMIT_ITEMS, "?", item_limits=LIMITS)
    state = make_state()
    state.me.items = ["Berserker's Greaves", "Infinity Edge", "Phantom Dancer",
                      "Rapid Firecannon", "Black Cleaver"]
    state.me.slots_used = 5
    advice = Advice(items=[
        ItemPick(name="Bloodthirster", reason="", sell="Rapid Firecannon"),
        ItemPick(name="Maw of Malmortius", reason="", sell="Phantom Dancer"),
        ItemPick(name="Mercury's Treads", reason="", sell="Berserker's Greaves")])
    adv._drop_needless_sells(advice, state)
    assert [p.sell for p in advice.items] == ["", "Phantom Dancer", "Berserker's Greaves"]
    # A sale the shop needs (same limit group) stays, even with a free slot.
    advice = Advice(items=[ItemPick(name="Serylda's Grudge", reason="", sell="Black Cleaver")])
    adv._drop_needless_sells(advice, state)
    assert advice.items[0].sell == "Black Cleaver"
    # A full inventory keeps its sales; so does the late game.
    state.me.slots_used = 6
    advice = Advice(items=[ItemPick(name="Bloodthirster", reason="", sell="Rapid Firecannon")])
    adv._drop_needless_sells(advice, state)
    assert advice.items[0].sell == "Rapid Firecannon"
    assert "A free slot is never a reason to sell" in adv.system


def test_one_anti_heal_is_enough():
    """Garen, 20 December: Thornmail ("wounds") advised twice next to Chempunk Chainsword."""
    from aram_coach.advisor import ItemPick
    items = ["Chempunk Chainsword (3000): 45 Attack Damage. Hackshorn: applies 40% Wounds | "
             "from Executioner's Calling + Giant's Belt",
             "Thornmail (2450): 75 Armor. Thorns: apply 40% Wounds | from Bramble Vest + Chain Vest",
             "Death's Dance (3300): 60 Attack Damage, 50 Armor | from Pickaxe + Chain Vest",
             "Frozen Heart (2500): 65 Armor | from Glacial Buckler + Chain Vest",
             "[component] Bramble Vest (800) | from Cloth Armor + Cloth Armor",
             "[component] Executioner's Calling (800) | from Long Sword"]
    adv = Advisor(Config(dry_run=True), items, "?")
    assert set(adv.heal_of) == {"Chempunk Chainsword", "Thornmail", "Bramble Vest",
                                "Executioner's Calling"}
    assert "Wounds (anti-heal) don't stack" in adv.system
    assert "Anti-heal items (Wounds don't stack" in adv.system
    state = make_state()
    state.me.items = ["Plated Steelcaps", "Sterak's Gage", "Chempunk Chainsword", "Black Cleaver"]
    state.me.slots_used = 4
    assert "Chempunk Chainsword (Anti-heal (Wounds don't stack): no Thornmail)" in adv.limits_text(state)
    # Selling the held one only two items later doesn't count: Thornmail first holds both.
    advice = Advice(items=[ItemPick(name="Death's Dance", reason=""),
                           ItemPick(name="Thornmail", reason="wounds"),
                           ItemPick(name="Frozen Heart", reason="", sell="Chempunk Chainsword")])
    assert adv._limit_conflicts(advice, state, adv.heal_of) == ["Thornmail (holds Chempunk Chainsword)"]
    # A swap is fine, and its sale stays even with a free slot.
    advice = Advice(items=[ItemPick(name="Thornmail", reason="", sell="Chempunk Chainsword")])
    assert adv._limit_conflicts(advice, state, adv.heal_of) == []
    adv._drop_needless_sells(advice, state)
    assert advice.items[0].sell == "Chempunk Chainsword"
    # A held component of the advised item is fine.
    state.me.items = ["Bramble Vest"]
    advice = Advice(items=[ItemPick(name="Thornmail", reason="")])
    assert adv._limit_conflicts(advice, state, adv.heal_of) == []


def test_finished_items_carry_stats_and_passives():
    from aram_coach.items import describe
    hexoptics = {"plaintext": "", "description":
                 "<mainText><stats><attention>55</attention> Attack Damage<br><attention>25%</attention>"
                 " Critical Strike Chance</stats><br><br><passive>Magnification</passive><br>Deal up "
                 "to 10% increased damage with Attacks.<br><br><passive>Arcane Aim:</passive><br>Gain "
                 "100 additional attack range. </mainText>"}
    assert describe(hexoptics) == ("55 Attack Damage, 25% Critical Strike Chance. Magnification: "
                                   "Deal up to 10% increased damage with Attacks. Arcane Aim: Gain "
                                   "100 additional attack range")
    zhonya = {"description": "<mainText><stats><attention>105</attention> Ability Power</stats>"
                             "<br><br><active>Time Stop</active><br>Enter Stasis.</mainText>"}
    assert describe(zhonya) == "105 Ability Power. Time Stop (active): Enter Stasis"
    assert describe({"plaintext": "Slows", "description": ""}) == "Slows"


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
    raw["data"]["1"]["from"] = ["2", "9"]
    raw["data"]["9"] = {"name": "Dagger", "gold": {"total": 250, "purchasable": True}, "maps": {"12": True},
                        "into": ["1"]}
    lines = filter_items(raw)
    names = [line.split(" (")[0] for line in lines]
    assert names == ["Berserker's Greaves", "Guardian's Orb", "Kraken Slayer", "Mejai's Soulstealer",
                     "[component] B. F. Sword", "[component] Dagger"]
    assert "Guardian's Orb (950) [start-item]" in lines
    assert "Kraken Slayer (3000) | from B. F. Sword + Dagger" in lines
    from aram_coach.items import item_names
    assert "dagger" not in item_names(lines) and "kraken slayer" in item_names(lines)
    system = Advisor(Config(dry_run=True), lines, "?").system
    assert "Components (price = recipe): B. F. Sword (1300), Dagger (250)" in system


def test_advisor_dry_run_and_owned_augments():
    adv = Advisor(Config(dry_run=True), ["Kraken Slayer (3000): x"], "26.24")
    a = adv.advise(make_state(), b"jpeg", ["Augment X"])
    assert a.cards_visible and a.augments[0].name == "Testaugment A" and 0 <= a.augments[0].x <= 1
    content = adv._user_content(make_state(), b"jpeg", ["Augment X", "unknown"])
    assert content[0]["type"] == "image"
    assert "already has ('unknown' = picked but not recognized):\n- Augment X\n- unknown" in content[1]["text"]
    assert "Request: AUGMENTS" in content[1]["text"] and not a.items
    assert "patch 26.24" in adv.system


def test_schema_matches_model():
    # Together the schemas cover every answer field, each only what its request fills.
    fields = set(Advice.model_fields)
    assert set(SCHEMAS["augments"]["properties"]) | set(SCHEMAS["items"]["properties"]) == fields
    assert "items" not in SCHEMAS["augments"]["properties"]
    assert set(SCHEMAS["items"]["properties"]) == {"items", "gained_augments"}
    for schema in SCHEMAS.values():
        assert set(schema["required"]) <= set(schema["properties"])
    # An answer with only its own fields, or with an extra field, is fine (the games of
    # 18 December: Claude Code rejected those and asked again, 2.5 to 3 s extra).
    Advice.model_validate({"items": []})
    Advice.model_validate({"cards_visible": True, "cards_top": 0.1, "cards_bottom": 0.7,
                           "augments": [{"name": "A", "reason": "", "x": 0.5, "rating": "ok",
                                         "rating_note": "extra"}]})
    assert all("additionalProperties" not in str(schema) for schema in SCHEMAS.values())


def test_each_request_sends_its_own_schema_and_a_rejected_answer_is_logged(monkeypatch):
    import json
    import subprocess
    from aram_coach import advisor as adv_mod
    sent = []

    def run(cmd, **kw):
        sent.append(json.loads(cmd[cmd.index("--json-schema") + 1]))
        answer = {"items": [{"name": "Thornmail", "reason": "", "sell": "", "buy_now": ""}]}
        lines = [
            {"type": "user", "message": {"content": [{"type": "tool_result", "content":
                "Output does not match required schema: root: must have required property 'items'"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result",
                                                      "content": adv_mod.STRUCTURED_OK}]}},
            {"type": "result", "is_error": False, "usage": {}, "structured_output": answer}]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(x) for x in lines), "")

    monkeypatch.setattr(adv_mod.subprocess, "run", run)
    adv = Advisor(Config(dry_run=False, claude_path="claude"), [], "?")
    a = adv.advise(make_state(), None, [])
    assert sent[-1] == SCHEMAS["items"] and [p.name for p in a.items] == ["Thornmail"]
    assert adv.last_rejected == ["Output does not match required schema: root: must have "
                                 "required property 'items'"]
    adv.advise(make_state(), b"jpeg", [])
    assert sent[-1] == SCHEMAS["augments"]
    adv.advise(make_state(), None, [], plan=True)
    assert sent[-1] == SCHEMAS["augments"]       # the game plan warms the cache for F7


def test_vk():
    assert _vk("F7") == 0x76 and _vk("f12") == 0x7B
    with pytest.raises(ValueError):
        _vk("Q")


def test_check_bindings():
    from aram_coach.hotkeys import check_bindings
    check_bindings({"augments": "F7", "items": "F8", "show/hide": "F9"})
    with pytest.raises(ValueError, match="F8 is set for both"):
        check_bindings({"augments": "F7", "items": "f8", "show/hide": "F8"})


def test_clean_tooltip():
    from aram_coach.champions import clean_tooltip
    raw = "Deals <physicalDamage>{{ damage }} physical damage</physicalDamage> and slows.{{ x }}<br>Next."
    assert clean_tooltip(raw) == "Deals physical damage and slows. Next."


def test_skill_levels_in_summary():
    assert "skill points: Q2 W1 E1 R0" in make_state(3).summary()


# -- augment picks through clicks ---------------------------------------------
import random

from PIL import Image

from aram_coach.augment_tracker import HIDDEN, PICKED, REROLL, AugmentTracker, Card
from aram_coach.capture import Shot

W, H = 1000, 600
CARD_XS = [0.3, 0.5, 0.7]


def _noise(seed, size):
    """Random blocks (like card art or the game world, not pixel noise)."""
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
    assert [c.name for c in t.round.cards] == ["A", "B", "C"]          # left -> right
    assert t.card_at(100 + int(W * 0.31), 50 + H // 2) == 0
    assert t.card_at(100 + int(W * 0.69), 50 + H // 2) == 2
    assert t.card_at(100 + int(W * 0.05), 50 + H // 2) is None          # next to the cards
    assert t.card_at(100 + int(W * 0.5), 50 + int(H * 0.92)) is None    # below the card (reroll/hide)


def test_classify_pick_hide_reroll_and_noise():
    t, shot = make_tracker()
    before = shot.thumb()
    world = thumb(_noise(99, (W, H)))                                   # screen closed: game world
    assert t.classify(before, world, 1) == (PICKED, 1)                  # click on card 2
    assert t.classify(before, world, None) == (HIDDEN, None)            # click on 'hide'
    rerolled = thumb(screen([1, 7, 3]))                                 # middle card is new
    assert t.classify(before, rerolled, None) == (REROLL, 1)            # click on reroll button
    hover = thumb(screen([1, 2, 3], background=(48, 48, 58)))
    assert t.classify(before, hover, 1) == (None, None)
    # Only the clicked card changes (e.g. it animates while the others fade slowly): still a pick.
    assert t.classify(before, thumb(screen([1, 9, 3])), 1) == (PICKED, 1)
    # A next choice screen right after the pick: every card changed. A pick.
    assert t.classify(before, thumb(screen([4, 5, 6])), 2) == (PICKED, 2)
    # Click where a card was, but the screen was hidden at that moment: no pick.
    assert t.classify(world, thumb(_noise(98, (W, H))), 1) == (None, None)
    assert t.record_pick(1) == "B" and t.owned == ["B"] and not t.is_open()


def test_hide_and_reopen():
    t, shot = make_tracker()
    t.hide()
    assert t.is_hidden() and not t.is_open()
    assert not t.expire(t.round.opened_at + 1000)                       # hidden: does not expire
    assert not t.looks_open_again(thumb(_noise(99, (W, H))))
    assert t.looks_open_again(thumb(screen([1, 2, 3])))
    t.reopen()
    assert t.is_open() and t.same_cards(["a", "B", "c"])


def test_long_open_round_is_deferred_not_picked():
    t, _ = make_tracker()
    assert t.expire(t.round.opened_at + 1000)
    assert t.owned == [] and t.is_hidden()


def test_reminder_while_choice_hidden_until_picked():
    t, shot = make_tracker()
    assert t.reminder() is None                                         # open: no reminder
    t.hide()
    assert t.reminder() == "⚠ Level 7 augment not picked yet?"
    t.reopen()
    assert t.reminder() is None
    t.hide()
    t.record_pick(0)
    assert t.reminder() is None                                         # picked: gone
    # F7 pressed at level 12 for the level 11 screen: named after the screen.
    t.open_round(12, [Card("A", 0.3), Card("B", 0.5)], shot)
    t.hide()
    assert t.reminder() == "⚠ Level 11 augment not picked yet?"


def test_card_at_uses_card_edges_from_screenshot():
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=0, top=0)
    t.open_round(7, [Card("A", 0.3, left=0.22, right=0.38), Card("B", 0.5, left=0.42, right=0.58),
                     Card("C", 0.7, left=0.62, right=0.78)], shot, top=0.15, bottom=0.85)
    mid = H // 2
    assert t.card_at(int(W * 0.23), mid) == 0
    assert t.card_at(int(W * 0.40), mid) is None                        # gap between two cards
    assert t.card_at(int(W * 0.57), mid) == 1
    assert t.card_at(int(W * 0.85), mid) is None
    assert not t.showing_cards(thumb(_noise(99, (W, H))))
    assert t.showing_cards(thumb(screen([1, 2, 3])))
    assert t.showing_cards(thumb(screen([1, 2, 8])))                     # one card lit up/changed


def test_reroll_with_same_card_frame():
    """Cards of the same tier: same frame, only the icon in the middle changes."""
    t = AugmentTracker()
    def framed(icon_seeds):
        img = screen([5, 5, 5])                                          # identical 'frames'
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
    assert t.classify(rerolled, rerolled, None) == (REROLL, 1)          # 'before' had already changed


def test_ratings_and_rerolled_marker():
    adv = Advisor(Config(dry_run=True), [], "?")
    a = adv.advise(make_state(), b"jpeg", [], rerolled=[2])             # C is on the right (x=0.8)
    assert {p.name: p.rating for p in a.augments} == {
        "Testaugment A": "good", "Testaugment B": "ok", "Testaugment C": "bad"}
    assert [p.name for p in a.augments if p.rerolled] == ["Testaugment C"]
    assert "the 3rd card from the left" in adv._user_content(make_state(), b"j", [], [2])[1]["text"]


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
    a = adv.advise(make_state(), None, t.owned, chat=ChatShot(b"jpeg", "Prismatic Roll"))
    assert a.gained_augments == ["Testprismatic"] and a.items
    content = adv._user_content(make_state(), None, t.owned, chat=ChatShot(b"j", "Prismatic Roll"))
    assert content[0]["type"] == "image" and "Prismatic Roll" in content[1]["text"]


def test_quest_effect_goes_with_owned_augment():
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=0, top=0)
    quest = "Quest: own Rabadon's Deathcap and Zhonya's Hourglass, get Wooglet's Witchcap"
    t.open_round(3, [Card("Quest: Wooglet's Witchcap", 0.3, effect=quest), Card("B", 0.5)],
                 shot, top=0.15, bottom=0.85)
    t.record_pick(0)
    assert t.owned_for_advice() == [f"Quest: Wooglet's Witchcap ({quest})"]
    text = Advisor(Config(dry_run=True), [], "?")._user_content(make_state(), None, t.owned_for_advice())[0]["text"]
    assert "Zhonya's Hourglass" in text


def test_inventory_slots_and_sell_advice():
    data = mock_live_client.snapshot()
    me = data["allPlayers"][0]
    me["items"] = [mock_live_client.item(n, 3000 + i, i) for i, n in enumerate(
        ["Doran's Blade", "Kraken Slayer", "Berserker's Greaves", "Infinity Edge",
         "Lord Dominik's Regards", "Bloodthirster"])]
    me["items"].append(mock_live_client.item("Poro-Snax", 2052, 6))   # trinket slot: not counted
    state = game_state.parse(data)
    assert state.me.slots_used == 6
    assert "items (6/6 slots - INVENTORY FULL, all finished items)" in state.summary()
    adv = Advisor(Config(dry_run=True), [], "?")
    a = adv.advise(state, None, [])
    assert a.items[1].sell == "Doran's Blade" and not a.items[0].sell
    assert "LATE GAME" in adv._user_content(state, None, ["A", "B", "C", "D"])[0]["text"]
    assert make_state().me.slots_used == 0


def test_items_request_has_no_augments():
    adv = Advisor(Config(dry_run=True), [], "?")
    a = adv.advise(make_state(), None, ["Augment X"])
    assert not a.augments and len(a.items) == 3
    assert "Request: ITEMS" in adv._user_content(make_state(), None, [])[0]["text"]


def test_same_game_after_restart_restores_augments(tmp_path):
    import json
    from aram_coach.app import load_saved_augments
    from aram_coach.game_state import game_key
    data = mock_live_client.snapshot()
    key = game_key(data)
    assert key == game_key(json.loads(json.dumps(data)))
    t = AugmentTracker()
    shot = Shot(screen([1, 2, 3]), left=0, top=0)
    t.open_round(3, [Card("A", 0.3, effect="quest"), Card("B", 0.5)], shot)
    t.record_pick(0)
    path = tmp_path / "current_game.json"
    path.write_text(json.dumps({"game": key, "started": 1000.0, **t.saved()}))
    saved = load_saved_augments(path, key, 1030.0)                       # restart, same game
    t2 = AugmentTracker()
    t2.restore(saved)
    assert t2.owned == ["A"] and t2.owned_for_advice() == ["A (quest)"]
    assert load_saved_augments(path, key, 5000.0) is None               # later game, same players
    other = data | {"allPlayers": data["allPlayers"][:-1]}
    assert load_saved_augments(path, game_key(other), 1030.0) is None   # other players


def test_a_champion_that_transforms_is_not_a_new_game():
    """The API calls Gnar "Mega Gnar" while he is transformed. That once looked like a new game
    every time, and the coach forgot the player's augments and its own advice."""
    import json
    from aram_coach import app as app_mod
    small = mock_live_client.snapshot()
    foe = next(i for i, p in enumerate(small["allPlayers"])
               if p["team"] != small["allPlayers"][0]["team"])
    small["allPlayers"][foe]["championName"] = "Gnar"
    mega = json.loads(json.dumps(small))
    mega["allPlayers"][foe]["championName"] = "Mega Gnar"
    later = json.loads(json.dumps(small))

    a = object.__new__(app_mod.App)
    t0 = float(small["gameData"]["gameTime"])
    frames = []
    for i, frame in enumerate((small, mega, small, mega)):
        frame = json.loads(json.dumps(frame))
        frame["gameData"]["gameTime"] = t0 + 100 + i
        frames.append(frame)
    later["gameData"]["gameTime"] = 0.0                  # next game, same ten players
    started = []

    def start(data, state, key):
        started.append(state.game_time)
        a.in_game, a.game_key = True, key

    a.live = type("L", (), {"all_game_data": lambda self: frames.pop(0)})()
    a.item_kinds, a.game_key, a.in_game = {}, None, False
    a.last_game_time, a.last_seen, a.was_dead = 0.0, 0.0, False
    a.cfg, a.tracker, a.track_lock = Config(dry_run=True), AugmentTracker(), threading.RLock()
    a.gamelog = type("G", (), {"update": lambda self, *args: None,
                               "event": lambda self, *args, **kw: None})()
    a._start_game = start
    a._log_changes = a._show_reminder = a._save_augments = lambda *args: None
    a.post = lambda *args: None
    a.overlay = type("O", (), {"root": type("R", (), {"after": None})()})()

    frames.append(later)
    for _ in range(4):
        a._tick()
        assert "Gnar" in [p.champion for p in a.state.enemies + a.state.allies]   # finds his kit
    assert started == [t0 + 100]
    a._tick()
    assert started == [t0 + 100, 0.0]


def test_late_game_only_with_finished_items():
    from aram_coach.items import is_small, item_kinds
    kinds = item_kinds({"data": {
        "1055": {"name": "Doran's Blade", "gold": {"total": 450}, "tags": []},
        "1036": {"name": "Long Sword", "gold": {"total": 350}, "into": ["3031"], "tags": []},
        "3133": {"name": "Caulfield's Warhammer", "gold": {"total": 1050}, "into": ["6692"], "tags": []},
        "3003": {"name": "Archangel's Staff", "gold": {"total": 2900}, "into": ["3040"], "tags": []},
        "3041": {"name": "Mejai's Soulstealer", "gold": {"total": 1500}, "tags": []},
        "1001": {"name": "Boots", "gold": {"total": 300}, "into": ["3006"], "tags": ["Boots"]},
        "3006": {"name": "Berserker's Greaves", "gold": {"total": 1100}, "into": ["3172"], "tags": ["Boots"]},
        "6672": {"name": "Kraken Slayer", "gold": {"total": 3000}, "tags": []},
    }})
    assert [k for k, small in kinds.items() if small] == ["1055", "1036", "3133", "1001"]
    assert is_small(kinds, {"itemID": 221036, "rawDisplayName": "Item_1036_Name"})  # mode variant
    assert not is_small(kinds, {"itemID": 999999})                                  # unknown

    def build(names_ids):
        data = mock_live_client.snapshot()
        data["allPlayers"][0]["items"] = [mock_live_client.item(n, i, slot)
                                          for slot, (n, i) in enumerate(names_ids)]
        return game_state.parse(data, lambda raw: is_small(kinds, raw))

    adv = Advisor(Config(dry_run=True), [], "?")
    building = build([("Kraken Slayer", 6672), ("Berserker's Greaves", 3006), ("Long Sword", 1036),
                      ("Doran's Blade", 1055), ("Archangel's Staff", 3003), ("Mejai's Soulstealer", 3041)])
    assert building.me.slots_used == 6 and not building.me.build_finished
    assert building.me.small_items == ["Long Sword", "Doran's Blade"]
    text = adv._user_content(building, None, [])[0]["text"]
    assert "STILL BUILDING" in text and "LATE GAME" not in text
    done = build([("Kraken Slayer", 6672), ("Berserker's Greaves", 3006), ("Archangel's Staff", 3003),
                  ("Mejai's Soulstealer", 3041), ("Kraken Slayer", 6672), ("Kraken Slayer", 6672)])
    assert done.me.build_finished
    assert "LATE GAME" in adv._user_content(done, None, [])[0]["text"]
    assert adv.advise(done, None, []).late_game and not adv.advise(building, None, []).late_game


def test_reroll_updates_the_reference():
    t, shot = make_tracker()
    rerolled = thumb(screen([1, 7, 3]))
    t.note_reroll(1, rerolled)
    assert t.round.rerolled == {1} and t.showing_cards(rerolled)
    assert t.classify(rerolled, thumb(_noise(99, (W, H))), 1) == (PICKED, 1)


def test_only_real_aram_items():
    from aram_coach.items import filter_items, item_names
    data = {"data": {
        "3026": {"name": "Guardian Angel", "gold": {"total": 3200, "purchasable": True},
                 "maps": {"12": False}, "tags": []},
        "773026": {"name": "Guardian Angel", "gold": {"total": 2750, "purchasable": True},
                   "maps": {"12": True}, "tags": []},
        "3072": {"name": "Bloodthirster", "gold": {"total": 3400, "purchasable": True},
                 "maps": {"12": True}, "tags": []},
        "126697": {"name": "Hubris", "gold": {"total": 3000, "purchasable": True},
                   "maps": {"12": True}, "tags": []},
    }}
    assert item_names(filter_items(data)) == {"bloodthirster", "hubris"}
    adv = Advisor(Config(dry_run=True), filter_items(data), "?")
    a = adv.advise(make_state(), None, [])
    assert a.items == []        # the fake advice names items that are not in this short list


MAYHEM_LUA = (
    'return {\n'
    '\t["Firebrand"] = {\n'
    '\t\t["description"] = "Basic attacks {{tip|on-hit}} apply a {{as|Burn}} equal to '
    "{{as|{{ap|2/5}}% of the target's '''maximum''' health}} per second.\",\n"
    '\t\t["tier"] = "Gold",\n'
    '\t},\n'
    '\t["Scopier Weapons"] = {\n'
    "\t\t[\"description\"] = \"Gain {{rd|200|100}} '''bonus''' attack range.\",--comment\n"
    '\t\t["tier"] = "Gold",\n'
    '\t\t["notes"] = [=[\n'
    '\t\t* Stacks with {{as|range}}.\n'
    '        ]=]\n'
    '    },\n'
    '}'
)


def test_mayhem_augments_from_wiki_data():
    from aram_coach import wiki
    a = wiki.parse_augments(MAYHEM_LUA)
    assert a["Firebrand"] == ("Gold: Basic attacks on-hit apply a Burn equal to 2/5% of the "
                              "target's maximum health per second.")
    assert a["Scopier Weapons"] == ("Gold: Gain 200 (melee) / 100 (ranged) bonus attack range. "
                                    "Notes: Stacks with range.")
    page = ("* [[File:Pentakill HEAVY mayhem augment.png|40px|link=]]'''DOOM:''' "
            "Your ultimate gains {{as|20 ability haste}}.")
    assert wiki.parse_headliner_augments(page) == {
        "DOOM": "Headliner: Your ultimate gains 20 ability haste."}
    a["Pentakill: DOOM"] = "Gold: Your ultimate gains 20 ability haste."
    a["Big One"] = "Prismatic: " + "word " * 200
    adv = Advisor(Config(dry_run=True), [], "?", augments=a)
    assert "- Firebrand [G]: Basic attacks on-hit apply a Burn" in adv.system   # all, up front
    assert "- Scopier Weapons [G]: Gain 200 (melee) / 100 (ranged) bonus attack range." in adv.system
    assert "Notes:" not in adv.system                                          # compact
    assert len(adv.system.split("- Big One [P]: ")[1].split("\n")[0]) <= 505
    assert adv.book.find("Fire brand") == "Firebrand"                         # reading error
    assert adv.book.find("DOOM") == "Pentakill: DOOM"
    assert adv.book.find("Scopier Weapons (via Transmute: Gold)") == "Scopier Weapons"
    assert adv.book.find("Something Else") is None
    text = adv._user_content(make_state(), None, ["Scopier Weapons"])[0]["text"]
    assert "- Scopier Weapons | exact: Scopier Weapons (Gold: Gain 200" in text
    assert "Notes: Stacks with range." in text                                 # owned: full text


def test_buy_now_only_on_the_first_item():
    adv = Advisor(Config(dry_run=True), [], "?")
    state = make_state()
    state.gold = 1725
    a = adv.advise(state, None, [])
    assert a.items[0].buy_now == "Boots" and all(not p.buy_now for p in a.items[1:])
    from aram_coach.overlay import Overlay
    line = Overlay._item_line(1, a.items[0])
    assert ("  now: Boots", "now") in line


def test_reroll_button_below_each_card():
    """Reroll buttons sit just below each card; the hide button lower in the middle."""
    t, _ = make_tracker()                                               # cards 0.15-0.85 high
    below = 50 + int(H * 0.90)                                          # just below the cards
    assert t.reroll_button_at(100 + int(W * 0.30), below) == 0
    assert t.reroll_button_at(100 + int(W * 0.70), below) == 2
    assert t.reroll_button_at(100 + int(W * 0.30), 50 + H // 2) is None  # on the card itself
    assert t.reroll_button_at(100 + int(W * 0.40), below) is None       # between two buttons
    assert t.reroll_button_at(100 + int(W * 0.50), 50 + int(H * 0.99)) is None  # hide button


def test_quick_rerolls_each_go_to_the_clicked_card():
    """From a real game: three rerolls within a second. Each click is checked on its own,
    and the card is the one whose button was clicked, not the column that changed most."""
    t, shot = make_tracker()
    before = shot.thumb()
    two_new = thumb(screen([7, 8, 3]))             # cards 0 and 1 both new by the time we look
    assert t.classify_reroll(0, before, two_new)
    t.note_reroll(0, two_new)
    # Card 1 changed too (its own click): still seen, although the reference was updated.
    assert t.classify_reroll(1, before, two_new)
    t.note_reroll(1, two_new)
    assert t.round.rerolled == {0, 1}
    assert not t.classify_reroll(1, before, two_new)                    # can't reroll twice
    assert not t.classify_reroll(2, two_new, two_new)                   # card 2 did not change
    # The old way (biggest change wins) would have called this "card 1"; now it is not
    # attributed to a card that was already rerolled.
    assert t.classify(before, two_new, None) == (None, None)
    # A pick right after the rerolls still counts.
    assert t.classify(two_new, thumb(_noise(99, (W, H))), 2) == (PICKED, 2)


def test_reroll_button_click_on_closed_screen_is_not_a_reroll():
    t, shot = make_tracker()
    assert not t.classify_reroll(1, shot.thumb(), thumb(_noise(99, (W, H))))


def test_greyed_reroll_buttons_from_screenshot():
    adv = Advisor(Config(dry_run=True), [], "?")
    assert "reroll_used" in SCHEMAS["augments"]["properties"]["augments"]["items"]["required"]
    assert "greyed out" in adv.system


def test_crit_above_the_cap_is_shown():
    """From a real game: It's Critical + Soul Siphon with three crit items = 150%, while the
    API showed 1.00. The question now says how much is wasted."""
    from aram_coach.items import augment_crit
    assert augment_crit("Grants 50% critical strike chance.") == 0.5
    assert augment_crit("Heal for 12% of damage done by Critical Strikes. Gain 25% Crit chance.") == 0.25
    assert augment_crit("Gain 1% crit chance per 10 AD") == 0.0
    adv = Advisor(Config(dry_run=True), [], "?", augments={
        "It's Critical": "Gold: Grants 50% critical strike chance.",
        "Soul Siphon": "Gold: Heal for 12% of critical strike damage. Gain 25% crit chance."},
        item_crit={"Yun Tal Wildarrows": 0.25, "Infinity Edge": 0.25, "Lord Dominik's Regards": 0.25})
    state = make_state()
    state.me.items = ["Yun Tal Wildarrows", "Berserker's Greaves", "Infinity Edge", "Lord Dominik's Regards"]
    text = adv._user_content(state, None, ["It's Critical", "Soul Siphon (heal on crit)"])[-1]["text"]
    assert "Crit: 150% in total" in text and "50% is WASTED" in text
    state.me.items = ["Infinity Edge"]
    assert "25% below the 100% cap" in adv.crit_text(state, ["It's Critical"])
    assert adv.crit_text(state, []) == ""                               # 25% from items only: noise


def test_crit_the_game_shows_beats_a_lower_own_count():
    """From a real game (Caitlyn): It's Critical was picked but not recognized. Items gave 75%,
    the game showed 1.00, and the question said '25% below the cap' -> Collector advised."""
    adv = Advisor(Config(dry_run=True), [], "?",
                  item_crit={"Immortal Shieldbow": 0.25, "Essence Reaver": 0.25, "Infinity Edge": 0.25})
    state = make_state()
    state.me.items = ["Immortal Shieldbow", "Essence Reaver", "Berserker's Greaves", "Infinity Edge"]
    state.stats["critChance"] = 1.0
    text = adv.crit_text(state, [])
    assert "the game shows 100%" in text and "give only 75%" in text and "below the" not in text
    state.stats["critChance"] = 0.75                                    # matches: the normal text
    assert "25% below the 100% cap" in adv.crit_text(state, [])
    state.stats["critChance"] = 0.3                                     # little crit: no line
    state.me.items = []
    assert adv.crit_text(state, []) == ""


def test_game_plan_on_the_loading_screen():
    adv = Advisor(Config(dry_run=True), [], "?")
    state = make_state(level=1, game_time=0.0)
    text = adv._user_content(state, None, [], plan=True)[-1]["text"]
    assert "Request: GAME PLAN" in text and "loading screen" in text
    a = adv.advise(state, None, [], plan=True)
    assert a.skill_order.startswith("max ") and a.strong_augments
    assert not a.items and not a.augments and adv.last_items is None
    # Other requests never carry a skill order. The game plan uses the augment prompt (so it
    # warms the cache for the first F7).
    assert adv.advise(make_state(), None, []).skill_order == ""
    assert "skill_order" in SCHEMAS["augments"]["properties"]
    assert adv._system_file(state, "augments").read_text("utf-8") == \
        adv._system_file(make_state(), "augments").read_text("utf-8")
    assert "GAME PLAN request" in text and "ITEM requests" not in text


def test_pick_of_a_card_rerolled_after_the_rating_is_unknown():
    t, shot = make_tracker()
    new = thumb(screen([1, 7, 3]))
    t.note_reroll(1, new)
    assert t.record_pick(1) == "unknown" and t.owned == ["unknown"]
    t, shot = make_tracker()
    t.note_reroll(1, thumb(screen([1, 7, 3])))
    assert t.record_pick(0) == "A"                                      # an untouched card: fine


# -- from the Zed game of 13/12: what went wrong there -------------------------------------

def test_transmute_into_two_augments_keeps_both():
    """Transmute: Chaos became Squishy Slappy Grab AND Urf's Champion: two entries, each
    found in the wiki list (before: one name, so neither had its exact text)."""
    t = AugmentTracker()
    t.owned = ["Escape Plan", "Transmute: Chaos"]
    t.replace_last("Transmute: Chaos", ["Squishy Slappy Grab (via Transmute: Chaos)",
                                        "Urf's Champion (via Transmute: Chaos)"])
    assert t.owned == ["Escape Plan", "Squishy Slappy Grab (via Transmute: Chaos)",
                       "Urf's Champion (via Transmute: Chaos)"]
    adv = Advisor(Config(dry_run=True), [], "?", augments={
        "Urf's Champion": "Prismatic: Quest: Score 18 champion takedowns. Reward: The Golden Spatula.",
        "Squishy Slappy Grab": "Prismatic: Slappy hands."})
    text = adv._user_content(make_state(), None, t.owned)[0]["text"]
    assert "Golden Spatula" in text and "Slappy hands" in text
    assert all(s["properties"]["gained_augments"]["type"] == "array" for s in SCHEMAS.values())


def test_probable_pick_is_confirmed_through_the_chat():
    """Forged By The Master: the click on the card changed every column by ~0.32, just below
    CLOSED_MIN, and the pick was missed. Now: a probable pick, confirmed by the chat."""
    from aram_coach.augment_tracker import MAYBE
    t, shot = make_tracker()
    before = shot.thumb()
    dimmed = thumb(Image.blend(screen([1, 2, 3]), _noise(99, (W, H)), 0.45))  # ~0.30 per column
    changes = t.column_changes(before, dimmed)
    assert all(0.25 <= c < 0.35 for c in changes), changes
    assert t.classify(before, dimmed, 2) == (MAYBE, 2)
    assert t.classify(before, before, 2) == (None, None)               # nothing changed
    t.mark_maybe(2)
    # A click next to the cards while the screen closes is no longer taken for a reroll.
    assert t.classify(before, thumb(screen([1, 2, 7])), None) == (None, None)
    # The chat says what was chosen (an ally's line would not name these cards).
    assert t.confirm_from_chat(["Wooglet's Witchcap"]) is None
    assert t.confirm_from_chat(["c"]) == 2


def test_screen_gone_after_a_probable_pick_is_that_pick():
    """Caitlyn game: It's Critical clicked while dead ([0.41, 0.34, 0.25]: probable), the chat
    did not say it, the next clicks found the cards gone, and the choice counted as deferred
    for 8 minutes while the augment worked (the advice saw 75% crit instead of 125%)."""
    from aram_coach.augment_tracker import PROBABLE
    t, shot = make_tracker()
    t.mark_maybe(2)
    gone = thumb(Image.new("RGB", (W, H), (90, 90, 90)))                # grey death screen
    assert t.classify(gone, gone, 0) == (PROBABLE, 2)                    # click where a card was
    assert t.record_probable() == "C (probably)" and t.owned == ["C (probably)"]
    assert t.round is None and t.reminder() is None
    # Without a click: the screen closes all the way (e.g. respawn) -> the same.
    t, shot = make_tracker()
    t.mark_maybe(0)
    assert t.classify(shot.thumb(), thumb(screen([4, 5, 6], (200, 30, 30))), None) == (PROBABLE, 0)
    # ...and a probable pick left alone counts once the screen times out.
    t, _ = make_tracker()
    t.mark_maybe(1)
    assert t.expire(t.round.opened_at + 1000) == "B (probably)"
    # Without a probable pick the cards being gone is a hidden screen, as before.
    t, shot = make_tracker()
    assert t.classify(shot.thumb(), thumb(screen([4, 5, 6], (200, 30, 30))), None) == (HIDDEN, None)


def test_probable_pick_at_an_earlier_look_is_kept(monkeypatch):
    """Varus game: Typhoon clicked, the second look gave a probable pick ([0.14, 0.56, 0.28]),
    the third less (the screen animating). Only the last look counted, so the pick was lost:
    the later clicks found the cards gone and the level 15 augment stayed 'not picked yet'."""
    from aram_coach import app as app_mod
    t, shot = make_tracker()
    a, events, _ = _bare_app(t)
    a.gamelog = type("G", (), {"event": lambda self, event, **kw: events.append(event)})()
    a.post = lambda *args, **kw: None
    a._grab_chat = lambda *args, **kw: None
    a._announce_pick = lambda name: events.append(("announced", name))
    a._after_pick = lambda: None
    dimmed = Image.blend(screen([1, 2, 3]), _noise(99, (W, H)), 0.45)   # ~0.30: probable
    looks = iter([dimmed, screen([1, 2, 3]), screen([1, 2, 3])])
    monkeypatch.setattr(app_mod.capture, "grab_center", lambda monitor=1: Shot(next(looks), 100, 50))
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    a._resolve_click(2, shot.thumb())
    assert t.round is not None and t.round.maybe == 2 and "pick_probable" in events
    # The next click finds the cards gone: that card was picked.
    gone = Image.new("RGB", (W, H), (90, 90, 90))
    monkeypatch.setattr(app_mod.capture, "grab_center", lambda monitor=1: Shot(gone, 100, 50))
    a._resolve_click(2, thumb(gone))
    assert t.owned == ["C (probably)"] and ("announced", "C (probably)") in events


def test_hide_click_right_after_a_probable_pick_keeps_that_pick(monkeypatch):
    """Azir game: ADAPt clicked ([0.29, 0.31, 0.21]: probable), then at once the hide button.
    That click's check saw the screen closed before the first check had marked ADAPt, took it
    for hidden, and the level 11 augment became 'unknown'."""
    from aram_coach import app as app_mod
    t, shot = make_tracker()
    a, events, _ = _bare_app(t)
    a.gamelog = type("G", (), {"event": lambda self, event, **kw: events.append(event)})()
    a.post = lambda *args, **kw: None
    a._grab_chat = lambda *args, **kw: None
    a._announce_pick = lambda name: events.append(("announced", name))
    a._announce_hidden = lambda: events.append("announced hidden")
    a._after_pick = lambda: None
    dimmed = Image.blend(screen([1, 2, 3]), _noise(99, (W, H)), 0.45)   # ~0.30: probable
    closed = screen([4, 5, 6], (200, 30, 30))
    grabs = []

    def grab(monitor=1):
        grabs.append(1)
        if len(grabs) == 1:                       # the card click, first look: probable
            return Shot(dimmed, 100, 50)
        if len(grabs) == 2:                       # the hide click is checked in between
            a._resolve_click(None, shot.thumb(), False)
        return Shot(closed, 100, 50)
    monkeypatch.setattr(app_mod.capture, "grab_center", grab)
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    a._resolve_click(0, shot.thumb())
    assert t.owned == ["A (probably)"] and ("announced", "A (probably)") in events
    assert "announced hidden" not in events


def test_screen_closed_soon_after_a_card_click_is_that_pick():
    """Jhin game: Critical Rhythm clicked, the first look saw only [0.27, 0.13, 0.19] (the pick
    going through slowly), a click on the HUD a second later found the screen closed and took
    it for hidden: the level 7 augment became 'unknown' (escAPADe at level 15 the same)."""
    from aram_coach.augment_tracker import CARD_THEN_CLOSED_S, PROBABLE
    closed = thumb(screen([4, 5, 6], (200, 30, 30)))
    t, shot = make_tracker()
    t.note_card_click(1, shot.thumb())
    assert t.classify(shot.thumb(), closed, None) == (PROBABLE, 1)
    assert t.record_probable() == "B (probably)" and t.round is None and t.reminder() is None
    # The next click finds the cards already gone: still that card.
    t, shot = make_tracker()
    t.note_card_click(2, shot.thumb())
    assert t.classify(closed, closed, 0) == (PROBABLE, 2)
    # Too long after the card click, or a reroll in between (the screen stayed open): hidden.
    t, shot = make_tracker()
    t.note_card_click(1, shot.thumb(), now=t.round.opened_at - CARD_THEN_CLOSED_S - 1)
    assert t.classify(shot.thumb(), closed, None) == (HIDDEN, None)
    t, shot = make_tracker()
    t.note_card_click(1, shot.thumb())
    t.note_reroll(0, thumb(screen([7, 2, 3])))
    assert t.classify(shot.thumb(), closed, None) == (HIDDEN, None)
    # A click where a card was while the screen was gone picks nothing.
    t, shot = make_tracker()
    t.note_card_click(1, closed)
    assert t.round.card_click is None


def test_slow_pick_then_hud_click_keeps_that_pick(monkeypatch):
    """The Jhin case through the click checks: the card click's first look is inconclusive,
    the HUD click's check sees the screen closed."""
    from aram_coach import app as app_mod
    t, shot = make_tracker()
    a, events, _ = _bare_app(t)
    a.gamelog = type("G", (), {"event": lambda self, event, **kw: events.append(event)})()
    a.post = lambda *args, **kw: None
    a._grab_chat = lambda *args, **kw: None
    a._announce_pick = lambda name: events.append(("announced", name))
    a._announce_hidden = lambda: events.append("announced hidden")
    a._after_pick = lambda: None
    slow =Image.blend(screen([1, 2, 3]), _noise(99, (W, H)), 0.15)    # little change yet
    closed = screen([4, 5, 6], (200, 30, 30))
    grabs = []

    def grab(monitor=1):
        grabs.append(1)
        if len(grabs) == 1:
            return Shot(slow, 100, 50)
        if len(grabs) == 2:                       # the HUD click is checked in between
            a._resolve_click(None, shot.thumb(), False)
        return Shot(closed, 100, 50)
    monkeypatch.setattr(app_mod.capture, "grab_center", grab)
    monkeypatch.setattr(app_mod.time, "sleep", lambda s: None)
    idx = a._card_clicked(100 + int(W * 0.5), 50 + H // 2, shot.thumb())
    assert idx == 1
    a._resolve_click(idx, shot.thumb())
    assert t.owned == ["B (probably)"] and ("announced", "B (probably)") in events
    assert "announced hidden" not in events


def test_other_card_screen_is_not_the_hidden_one_reopened():
    """Jhin game: the hidden level 7 screen 'reopened' when the level 11 screen came
    ([0.09, 0.12, 0.13]), and later when Stat Anvil shards came ([0.13, 0.15, 0.16]): the
    Omnivamp Shard click was noted as the augment Don't Change the Channel."""
    t, shot = make_tracker()
    t.hide()
    other = thumb(Image.blend(screen([1, 2, 3]), screen([4, 5, 6]), 0.33))  # same frames, other cards
    changes = t.column_changes(t.round.reference, other)
    assert all(0.06 < c <= 0.25 for c in changes), changes                # like the real ones
    assert not t.looks_open_again(other)
    assert t.looks_open_again(thumb(screen([1, 2, 3])))                  # the same picture


def test_new_screen_after_a_probable_pick_notes_that_card():
    t, _ = make_tracker()
    t.mark_maybe(1)
    assert t.close_unresolved() == "B (probably)" and t.owned == ["B (probably)"]
    t, _ = make_tracker()
    assert t.close_unresolved() == "unknown"
    adv = Advisor(Config(dry_run=True), [], "?", augments={"Forged By The Master": "Gold: 45% more."})
    assert "45% more" in adv._user_content(make_state(), None, ["Forged By The Master (probably)"])[0]["text"]


def test_chat_confirmation_request():
    adv = Advisor(Config(dry_run=True), [], "?")
    chat = ChatShot(b"j", "Forged By The Master", random=False)
    text = adv._user_content(make_state(), None, [], chat=chat)[-1]["text"]
    assert "probably picked 'Forged By The Master'" in text and "Ezreal" in text
    assert adv.advise(make_state(), None, [], chat=chat).gained_augments == ["Forged By The Master"]
    assert adv.advise(make_state(), None, []).gained_augments == []    # no chat: nothing


def test_stat_anvils_are_not_augments():
    assert "stat_anvils" in SCHEMAS["augments"]["properties"]
    adv = Advisor(Config(dry_run=True), [], "?")
    assert "Stat Anvil" in adv.system
    a = adv.advise(make_state(), None, [])
    assert not a.stat_anvils


def test_item_advice_remembers_purchases_and_its_previous_advice():
    """Death's Dance advised and bought, three minutes later: 'sell Death's Dance'. Now the
    question says what was bought recently and what was advised last time."""
    adv = Advisor(Config(dry_run=True), [], "?")
    state = make_state(game_time=900.0)
    state.me.items = ["Death's Dance", "Eclipse"]
    adv.advise(state, None, [])
    later = make_state(game_time=1080.0)
    later.me.items = ["Death's Dance", "Eclipse"]
    text = adv._user_content(later, None, [], bought={"Death's Dance": 1000.0, "Eclipse": 300.0})[-1]["text"]
    assert "Bought recently: Death's Dance (1:20 ago)" in text and "Eclipse (" not in text
    assert "Your previous item advice (3:00 ago): Mercury's Treads" in text
    # Not for augment ratings, and gone in the next game.
    assert "Bought recently" not in adv._user_content(later, b"j", [], bought={"Death's Dance": 1000.0})[-1]["text"]
    adv.reset()
    assert "previous item advice" not in adv._user_content(later, None, [])[-1]["text"]
    assert "Never tell the player to sell an item listed as bought recently" in adv.system


def test_lifesteal_and_omnivamp_as_percentages():
    """The API gives life steal as a fraction (0.125): rounded to a whole number it read 0."""
    state = make_state()
    state.stats.update(lifeSteal=0.125, omnivamp=0.08)
    text = state.summary()
    assert "lifesteal 12%" in text and "omnivamp 8%" in text


def test_components_carry_their_recipe():
    raw = {"data": {
        "1": {"name": "Death's Dance", "gold": {"total": 3300, "purchasable": True}, "maps": {"12": True},
              "from": ["2", "3"]},
        "2": {"name": "Steel Sigil", "gold": {"total": 1100, "purchasable": True}, "maps": {"12": True},
              "from": ["4", "3", "4"], "into": ["1"]},
        "3": {"name": "Long Sword", "gold": {"total": 350, "purchasable": True}, "maps": {"12": True},
              "into": ["1", "2"]},
        "4": {"name": "Cloth Armor", "gold": {"total": 300, "purchasable": True}, "maps": {"12": True},
              "into": ["2"]},
    }}
    lines = filter_items(raw)
    assert "[component] Steel Sigil (1100) | from Cloth Armor + Long Sword + Cloth Armor" in lines
    system = Advisor(Config(dry_run=True), lines, "?").system
    assert "Steel Sigil (1100) = Cloth Armor + Long Sword + Cloth Armor" in system
    assert "Components (price = recipe): Cloth Armor (300), Long Sword (350), Steel Sigil" in system


UPGRADE_LINES = [
    "Death's Dance (3300) | from Steel Sigil + Pickaxe + Caulfield's Warhammer",
    "The Collector (3000) | from Pickaxe + Serrated Dirk + Cloak of Agility",
    "Trinity Force (3333) | from Sheen + Phage + Hearthbound Axe",
    "Lich Bane (2900) | from Sheen + Aether Wisp + Blasting Wand",
    "Eclipse (2900) | from Caulfield's Warhammer + Pickaxe + Long Sword",
    "[component] Sheen (900)",
    "[component] Pickaxe (875)",
]


def test_upgrade_augment_targets():
    from aram_coach.items import Recipes
    r = Recipes(UPGRADE_LINES)
    assert r.upgrade_target("Upgrade Death's Dance") == ["Death's Dance"]
    assert r.upgrade_target("Upgrade Collector") == ["The Collector"]
    assert r.upgrade_target("Upgrade Sheen") == ["Lich Bane", "Trinity Force"]
    assert r.upgrade_target("Upgrade Immolate") == [] and r.upgrade_target("Escape Plan") == []


def test_item_question_puts_the_upgraded_item_first():
    """Upgrade Death's Dance picked, but the advice kept Sundered Sky before Death's Dance."""
    adv = Advisor(Config(dry_run=True), UPGRADE_LINES, "?")
    state = make_state(game_time=400.0)
    state.me.items = ["Eclipse"]
    text = adv._user_content(state, None, ["Upgrade Death's Dance"])[-1]["text"]
    assert "Augment Upgrade Death's Dance upgrades Death's Dance, but the player doesn't own it yet" in text
    assert "doesn't own it yet" not in adv._user_content(state, b"j", ["Upgrade Death's Dance"])[-1]["text"]
    state.me.items = ["Eclipse", "Death's Dance"]
    assert "doesn't own it yet" not in adv._user_content(state, None, ["Upgrade Death's Dance"])[-1]["text"]
    state.me.items = ["Lich Bane"]
    assert "doesn't own it yet" not in adv._user_content(state, None, ["Upgrade Sheen"])[-1]["text"]
    assert "Never sell boots whose defense this game needs" in adv.system


def _bare_app(tracker):
    """An App without game, overlay or network: just what request() needs."""
    import queue as _queue
    import threading as _threading
    from aram_coach import app as app_mod
    a = object.__new__(app_mod.App)
    a.cfg, a.ui, a.state = Config(dry_run=True), _queue.Queue(), make_state()
    a.tracker, a.track_lock = tracker, _threading.RLock()
    a.checks_done = _threading.Condition(a.track_lock)
    a.checks, a.armed, a.queued = 0, False, None
    a.running_auto, a.side_busy = False, False
    a.call_lock = _threading.Lock()
    a.last_item_advice, a.last_item_key, a.held_plan = None, None, None
    a.overlay = type("O", (), {"show_advice": None, "set_status": None})()
    events = []
    a.gamelog = type("G", (), {"event": lambda self, name, **kw: events.append(name)})()
    submitted = []
    a.worker = type("W", (), {"submit": lambda self, *args: submitted.append(args)})()
    return a, events, submitted


def test_f7_on_the_unchanged_rated_screen_reuses_the_advice(monkeypatch):
    """F7 pressed again while Claude was still busy: the queued request asked again for the
    same cards (8 s, same answer). Now it shows the advice it already has."""
    from aram_coach import app as app_mod
    t, shot = make_tracker()
    t.round.advice = "the advice"
    a, events, submitted = _bare_app(t)
    current = {"img": screen([1, 2, 3])}
    monkeypatch.setattr(app_mod.capture, "grab_center", lambda monitor=1: Shot(current["img"], 100, 50))
    a.request(app_mod.AUGMENTS)
    assert events[-1] == "advice_reused" and not submitted
    assert a.ui.get_nowait()[1] == ("the advice",)
    # A card looks different (a reroll the coach didn't see): ask Claude.
    current["img"] = screen([1, 9, 3])
    a.request(app_mod.AUGMENTS)
    assert events[-1] == "hotkey" and len(submitted) == 1
    a.call_lock.release()
    # A reroll seen since the rating: ask Claude, even if the image matches.
    current["img"] = screen([1, 2, 3])
    t.round.changed.add(1)
    a.request(app_mod.AUGMENTS)
    assert len(submitted) == 2


POOL = {
    "Goliath": "Silver: Gain 35% size and 15% health.",
    "Tank Engine": "Silver: Gain health on takedown.",
    "Fortified": "Silver: Gain 20 armor.",
    "Mystic Guard": "Silver: Gain 20 magic resist.",
    "Blunt Force": "Gold: Gain 20% attack damage.",
    "Twin Fire": "Gold: Ability damage fires a missile.",
    "Urf's Champion": "Prismatic: Quest: score 18 takedowns.",
    "Omni Soul": "Prismatic: Gain 3 random Dragon Souls.",
}


def test_augment_pool_per_tier():
    """Rate the cards against what a reroll or a later screen can bring, not only against
    each other."""
    adv = Advisor(Config(dry_run=True), [], "?", augments=POOL)
    assert "no shortlist for this game yet" in adv.pool_text([])
    adv.set_strong(["Goliath", "Tank Engin", "Blunt Force", "Urf's Champion", "Not An Augment", "Goliath"])
    assert adv.strong == ["Goliath", "Tank Engine", "Blunt Force", "Urf's Champion"]
    text = adv.pool_text(["Urf's Champion"])
    assert "- Silver: 2 of 4 (50%): Goliath, Tank Engine" in text
    assert "- Gold: 1 of 2 (50%): Blunt Force" in text
    assert "- Prismatic: none of 1" in text                          # owned: can't come again
    assert "weigh every card against the POOL" in adv.system
    assert "strong_augments" in SCHEMAS["augments"]["properties"]


def test_tap_dancer_and_big_shot_cant_be_combined():
    """Tim, 20 December: no Tap Dancer with Big Shot any more."""
    from aram_coach.advisor import AugmentPick
    pool = {"Tap Dancer": "Prismatic: Attacks grant movement speed.",
            "Big Shot": "Prismatic: Attack speed into crit damage.",
            "Omni Soul": "Prismatic: Gain 3 random Dragon Souls."}
    adv = Advisor(Config(dry_run=True), [], "?", augments=pool)
    assert "never count on both): Big Shot + Tap Dancer" in adv.system
    adv.set_strong(["Big Shot", "Omni Soul"])
    assert "- Prismatic: 1 of 1 (100%): Omni Soul" in adv.pool_text(["Tap Dancer"])
    text = adv._user_content(make_state(), b"jpeg", ["Tap Dancer"])[-1]["text"]
    assert "Big Shot (has Tap Dancer)" in text
    assert "(has " not in adv._user_content(make_state(), b"jpeg", ["Omni Soul"])[-1]["text"]
    advice = Advice(cards_visible=True, augments=[
        AugmentPick(name="Big Shot", reason="AD and crit damage", x=0.25, rating="good"),
        AugmentPick(name="Omni Soul", reason="", x=0.5, rating="ok")])
    from aram_coach.advisor import _block_exclusive
    _block_exclusive(advice, ["Tap Dancer"])
    assert [(p.name, p.rating, p.reason) for p in advice.augments] == [
        ("Omni Soul", "ok", ""), ("Big Shot", "bad", "not with your Tap Dancer")]


def test_pool_asked_once_per_game():
    adv = Advisor(Config(dry_run=True), [], "?", augments=POOL)
    state = make_state()
    first = adv._user_content(state, b"j", [])[-1]["text"]
    assert "Also fill strong_augments" in first
    adv.advise(state, b"j", [])                                       # first F7 fills the pool
    assert adv.strong
    later = adv._user_content(state, b"j", [])[-1]["text"]
    assert "Also fill strong_augments" not in later and "Augment pool (" in later
    assert "Augment pool" not in adv._user_content(state, None, [])[-1]["text"]   # not for items
    adv.reset()
    assert adv.strong == []
    plan = adv._user_content(make_state(level=1, game_time=0.0), None, [], plan=True)[-1]["text"]
    assert "fill strong_augments" in plan
    adv.advise(make_state(level=1, game_time=0.0), None, [], plan=True)  # or the game plan does
    assert adv.strong


def test_pick_while_the_picked_card_lingers():
    """TF level 15: the picked (left) card stayed during the animation, change 0.21, while
    the other cards were gone (0.84-0.89). That's a pick, not 'nothing'."""
    t, shot = make_tracker()
    after = screen([1, 2, 3])
    closed = _noise(77, (W, H))
    after.paste(closed.crop((int(W * 0.4), 0, W, H)), (int(W * 0.4), 0))  # B and C gone, A stays
    assert t.classify(shot.thumb(), thumb(after), 0) == (PICKED, 0)


def test_card_keeps_its_rating_after_a_reroll_next_to_it():
    """Echo Cast 'good', reroll the others, Overloaded shows up: Echo Cast became 'ok'."""
    adv = Advisor(Config(dry_run=True), [], "?")
    earlier = {"Testaugment B": ("good", "keeps Q poke going"), "Gone Card": ("bad", "x")}
    text = adv._user_content(make_state(), b"j", [], earlier=earlier)[-1]["text"]
    assert "Rated before on this same screen" in text and "Testaugment B = good (keeps Q poke going)" in text
    a = adv.advise(make_state(), b"j", [], earlier=earlier)              # fake answer: B = ok
    b = next(p for p in a.augments if p.name == "Testaugment B")
    assert (b.rating, b.reason) == ("good", "keeps Q poke going")
    assert [p.rating for p in a.augments] == ["good", "good", "bad"]    # best first again
    assert "Rated before" not in adv._user_content(make_state(), b"j", [])[-1]["text"]


def test_items_bought_while_claude_thinks_make_the_advice_stale():
    """Kai'Sa game: Nashor's Tooth bought while Claude thought. The advice said "finish now:
    Nashor's Tooth" and F8 showed it again three times."""
    from aram_coach import app as app_mod
    t, _ = make_tracker()
    a, events, submitted = _bare_app(t)
    asked = make_state(dead=True)
    asked.me.items = ["Guinsoo's Rageblade", "Blasting Wand"]
    advice = Advisor(Config(dry_run=True), [], "?").advise(asked, None, [])
    first = advice.items[0].name
    a.state = make_state(dead=True)
    a.state.me.items = ["Guinsoo's Rageblade", first]
    shown = a._after_shopping(asked, advice)
    assert first not in [p.name for p in shown.items] and len(advice.items) == 3
    # Claude is only asked on a key: nothing asked again by itself.
    assert events[-1] == "bought_while_thinking" and a.queued is None and not submitted
    # The advice belongs to the items Claude was asked about: F8 now asks again.
    a.last_item_key, a.last_item_advice = a._item_key(asked), advice
    a.request(app_mod.ITEMS)
    assert "advice_reused" not in events and len(submitted) == 1
    # Only moved to another slot: the same items, the advice still holds.
    a.call_lock.release()
    a.last_item_key = a._item_key(a.state)
    a.state.me.items = list(reversed(a.state.me.items))
    a.request(app_mod.ITEMS)
    assert events[-1] == "advice_reused" and len(submitted) == 1
    # Nothing changed while thinking: the advice stays as it is.
    assert a._after_shopping(a.state, advice) is advice


def test_reasons_that_name_an_ally_are_noticed():
    """Vayne game: "shreds Mundo, Poppy, Wukong" with Dr. Mundo on her own team."""
    from aram_coach.advisor import allies_named
    state = make_state()
    assert "ALLIES (your team)" in state.summary()
    advice = Advisor(Config(dry_run=True), [], "?").advise(state, None, [])
    assert allies_named(advice, state) == []
    advice.items[0].reason = "shreds Garen and Zed"
    assert allies_named(advice, state) == [f"{advice.items[0].name}: shreds Garen and Zed"]


def test_empower_pick_fills_no_augment_slot():
    """Syndra game: right after Erosion at level 3 an extra screen HEAVY / POWER / THRASH
    (Empower Q / W / E), and at level 18 one more, hidden without a recognized pick: the
    reminder said "Level 15 augment not picked yet?"."""
    t = AugmentTracker()
    _, shot = make_tracker()
    t.open_round(3, [Card("Erosion", 0.3), Card("Blue Barrier", 0.5)], shot)
    t.record_pick(0)
    t.open_round(3, [Card("HEAVY", 0.3), Card("POWER", 0.5), Card("THRASH", 0.7)], shot,
                 empower=True)
    t.record_pick(0)
    assert t.owned == ["Erosion", "HEAVY"]
    # Level 18: an Empower screen hidden without a pick says so, not "level 15 augment".
    t.open_round(18, [Card("POWER", 0.3), Card("THRASH", 0.5), Card("DOOM", 0.7)], shot,
                 empower=True)
    t.hide()
    assert t.reminder() == "⚠ Empower (POWER/THRASH/DOOM) not picked yet?"
    assert "empower" in SCHEMAS["augments"]["properties"]
    a = Advisor(Config(dry_run=True), [], "?").advise(make_state(), None, [])
    assert not a.empower


def test_f7_does_not_wait_for_the_game_plan():
    """Cho'Gath game: the coach found the game late, and F7 at level 3 waited for the game
    plan (13 s)."""
    from aram_coach import app as app_mod
    t, _ = make_tracker()
    t.round = None
    a, events, submitted = _bare_app(t)
    a.advisor = Advisor(Config(dry_run=True), [], "?")
    a.advisor.strong = ["Goliath"]               # the pool is known (asked once per game)
    a.pending_chat, a.bought = None, {}
    a.call_lock.acquire()
    a.running_auto = True                        # the game plan is on its way
    a.request(app_mod.AUGMENTS)
    assert submitted[-1][2:] == (app_mod.AUGMENTS, False, False) and a.side_busy
    a.request(app_mod.AUGMENTS)                  # F7 again (after a reroll): after that one
    assert a.queued == app_mod.AUGMENTS and len(submitted) == 1
    a.queued = None
    # The game plan arrives while the augment rating is on its way: it doesn't replace the
    # ratings on the overlay, it waits under F8.
    a._advise_now(make_state(), app_mod.PLAN, auto=True, locked=True)
    shown = [item for item in list(a.ui.queue) if item[1] and isinstance(item[1][0], Advice)]
    assert not shown and a.held_plan.skill_order and not a.call_lock.locked()
    assert not a.running_auto and a.side_busy
    # F8: the skill order right away, and the items below it when they come.
    a.side_busy = False
    plan = a.held_plan
    a.request(app_mod.ITEMS)
    assert submitted[-1][2] == app_mod.ITEMS
    a._advise_now(make_state(), app_mod.ITEMS)
    shown = [item[1][0] for item in list(a.ui.queue) if item[1] and isinstance(item[1][0], Advice)]
    assert shown[0] is plan and shown[-1].skill_order == plan.skill_order and shown[-1].items
    assert a.held_plan is None
    del submitted[1:]
    # Not automatic (F8 pressed): F7 waits as before.
    a.side_busy = False
    a.call_lock.acquire()
    a.request(app_mod.AUGMENTS)
    assert a.queued == app_mod.AUGMENTS and len(submitted) == 1


def test_click_far_below_the_cards_is_no_reroll():
    """Senna game: Light 'Em Up! clicked, then a click at the bottom of the screen (skill
    level-up). The card still animating counted as a reroll of it, so the pick a bit later
    was noted as "unknown"."""
    t, shot = make_tracker()
    r = t.round
    below = r.shot_top + int((r.bottom + 0.05) * r.shot_height)
    x = r.shot_left + int(0.3 * r.shot_width)
    assert t.near_reroll_buttons(x, below)
    assert not t.near_reroll_buttons(x, r.shot_top + r.shot_height + 20)   # outside the shot
    before, after = thumb(screen([1, 2, 3])), thumb(screen([7, 2, 3]))
    assert t.classify(before, after, None)[0] == REROLL
    assert t.classify(before, after, None, may_reroll=False) == (None, None)


def test_reminder_names_the_level_only_near_an_augment_level():
    t, shot = make_tracker()
    t.round.level = 21
    t.hide()
    assert t.reminder() == "⚠ Augment not picked yet?"
    t.round.level = 16
    assert t.reminder() == "⚠ Level 15 augment not picked yet?"


def test_f8_right_after_a_pick_waits_for_the_click_check():
    """Ezreal game: F8 half a second after clicking Recursion asked with 'none yet', because
    the click was still being checked."""
    from aram_coach import app as app_mod
    t, _ = make_tracker()
    a, events, _ = _bare_app(t)
    a.advisor = Advisor(Config(dry_run=True), [], "?")
    a.pending_chat, a.bought = None, {}
    asked = []
    real = a.advisor.advise
    a.advisor.advise = lambda state, jpeg, owned, *args, **kw: (asked.append(list(owned)),
                                                                 real(state, jpeg, owned, *args, **kw))[1]
    a.checks = 1                                  # the click on the card is still being checked

    def pick():
        time.sleep(0.2)
        with a.checks_done:
            t.record_pick(1)
            a.checks -= 1
            a.checks_done.notify_all()
    threading.Thread(target=pick, daemon=True).start()
    a.call_lock.acquire()
    a._advise_now(make_state(), app_mod.ITEMS)
    assert asked == [["B"]]


def test_rating_that_arrives_after_the_pick_is_not_followed(monkeypatch):
    """Senna game: F7 twice, then Big Shot picked. The second rating arrived after the pick,
    followed the closed screen again and noted a click on the map as Symphony of War."""
    import threading as _threading
    from aram_coach import app as app_mod
    t = AugmentTracker()
    a, events, submitted = _bare_app(t)
    a.cfg.save_screenshots = False
    a.checks_done = _threading.Condition(a.track_lock)
    a.advisor = Advisor(Config(dry_run=True), [], "?")
    a.advisor.strong = ["Goliath"]
    a.pending_chat, a.bought, a.pending_clicks = None, {}, []

    def grab(monitor=1):  # the first rating's round sees your pick right after this shot
        t.owned.append("Big Shot")
        t.picked_at = time.monotonic() + 0.001
        return Shot(screen([1, 2, 3]), 100, 50)
    monkeypatch.setattr(app_mod.capture, "grab_center", grab)
    a.call_lock.acquire()
    a._advise_now(make_state(level=11), app_mod.AUGMENTS)
    assert "rated_after_pick" in events and t.round is None and not a.armed
    assert t.owned == ["Big Shot"]


# -- leaner context: each request gets only what it needs --------------------------
LEAN_ITEMS = ["Infinity Edge (3450): 65 Attack Damage, 25% Critical Strike Chance. Perfection: more crit damage"
              " | from B. F. Sword + Pickaxe",
              "Moonstone Renewer (2200): 25 Ability Power, 125% Base Mana Regen, 8% Heal and Shield Power."
              " Starlit Grace: heals allies",
              "Randuin's Omen (2700): 350 Health, 75 Armor. Humility: less crit damage taken",
              "Plated Steelcaps (1200): 25 Armor. Plating: less damage from attacks | from Boots + Cloth Armor",
              "Mejai's Soulstealer (1500): Glory: stacks on takedowns",
              "[component] B. F. Sword (1300)"]


class _Champs:
    def kit(self, name):
        return "Ezreal: Q Mystic Shot (+ 130% AD) (+ 15% AP) on-hit | W (+ 100% bonus AD) (+ 80% AP)"

    def brief(self, name):
        return f"{name} (short)"


def test_items_prompt_has_no_augment_list_and_augment_prompt_no_items():
    adv = Advisor(Config(dry_run=True), LEAN_ITEMS, "?", augments={"Firebrand": "Gold: Burn on-hit."})
    aug, items = adv.system_text("augments"), adv.system_text("items")
    assert "- Firebrand [G]" in aug and "Infinity Edge" not in aug and "ITEM requests" not in aug
    assert "Firebrand" not in items and "Infinity Edge" in items and "AUGMENT requests" not in items
    assert "greyed out" in aug and "Never sell boots whose defense this game needs" in items


def test_game_plan_runs_on_the_augment_prompt_without_items():
    adv = Advisor(Config(dry_run=True), LEAN_ITEMS, "?", augments={"Firebrand": "Gold: Burn on-hit."})
    text = adv._user_content(make_state(level=1, game_time=0.0), None, [], plan=True)[-1]["text"]
    assert "skill_order" in text and "Request: GAME PLAN" in text
    assert "Infinity Edge" not in text and "ITEM requests" not in text
    assert "skill_order" not in adv.system_text("augments")


def test_every_item_keeps_its_stats():
    """Tank augments on Ekko or Varus: tank items must be judged like any other item."""
    adv = Advisor(Config(dry_run=True), LEAN_ITEMS, "?", champions=_Champs())
    items = adv.system_text("items")
    assert "Infinity Edge (3450): 65 Attack Damage" in items and "Humility" in items
    assert "rarely right" not in items


def test_spare_item_fills_in_for_one_that_does_not_exist(monkeypatch):
    """Opportunity isn't sold on ARAM: left out, and there are still 3 items to show."""
    adv = Advisor(Config(), LEAN_ITEMS, "?")
    names = ["Infinity Edge", "Opportunity", "Randuin's Omen", "Mejai's Soulstealer"]
    asked = []

    def answer(state, content, mode, effort=None):
        asked.append(effort)
        return Advice(cards_visible=False, augments=[],
                      items=[{"name": n, "reason": ""} for n in names])
    monkeypatch.setattr(adv, "_call_claude_code", answer)
    a = adv.advise(make_state(), None, [], effort="medium")
    assert [p.name for p in a.items] == ["Infinity Edge", "Randuin's Omen", "Mejai's Soulstealer"]
    names[1] = "Plated Steelcaps"                # all four exist: the spare isn't shown
    assert [p.name for p in adv.advise(make_state(), None, []).items] == names[:3]
    assert asked == ["medium", None]


def test_claude_thinks_longer_when_you_have_the_time():
    from aram_coach import app as app_mod
    t, _ = make_tracker()
    t.round = None
    a, _, _ = _bare_app(t)
    a.cfg = Config()
    alive, dead = make_state(level=9), make_state(level=9, dead=True)
    dead.me.respawn_timer = 25.0
    assert a._effort(alive, app_mod.ITEMS) == a._effort(alive, app_mod.AUGMENTS) == "low"
    assert a._effort(dead, app_mod.ITEMS) == a._effort(dead, app_mod.AUGMENTS) == "medium"
    dead.me.respawn_timer = 12.0                 # back in the game soon
    assert a._effort(dead, app_mod.ITEMS) == "low"
    first = make_state(level=3)                  # the first augment choice; items stay fast
    t.owned = []
    assert a._effort(first, app_mod.AUGMENTS) == "medium"
    assert a._effort(first, app_mod.ITEMS) == a._effort(first, app_mod.PLAN) == "low"
    t.owned = ["Goliath"]
    assert a._effort(first, app_mod.AUGMENTS) == "low"
    dead.me.respawn_timer = 25.0
    a.cfg = Config(effort="high")                # never less than your own setting
    assert a._effort(dead, app_mod.ITEMS) == "high"


def test_only_your_own_champion_gets_the_full_kit():
    adv = Advisor(Config(dry_run=True), [], "?", champions=_Champs())
    kits = adv.kits_text(make_state())
    assert "YOUR CHAMPION\nEzreal: Q Mystic Shot (+ 130% AD)" in kits
    assert "Zed (short)" in kits and "Zed:" not in kits


def test_short_kit_format():
    from aram_coach.champions import format_brief
    champ = {"name": "Zed", "tags": ["Assassin"], "partype": "Energy",
             "passive": {"name": "Contempt for the Weak", "description": "Attacks deal <b>bonus</b> magic damage."},
             "spells": [{"name": "Razor Shuriken", "description": "x " * 200 + "and silences."}]}
    text = format_brief(champ, "dmg dealt 105%")
    assert text.startswith("Zed (Assassin), resource: Energy. ARAM balance: dmg dealt 105%")
    assert "P Contempt for the Weak: Attacks deal bonus magic damage." in text
    assert text.endswith("and silences.")   # never cut short: CC often comes last
