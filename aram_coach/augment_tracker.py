"""Keeps track of which augments you really pick, based on where you click.

Per choice screen:
1. Claude reads the cards and gives the position of each card in the screenshot (centre and
   left/right edge, 0-1) and the top/bottom of the cards.
2. On a click we compare the screen just before and shortly after the click (locally, small
   grayscale images, no Claude call):
   - click inside a card that was on screen at that moment, and that card changed
     (the choice screen closes, or a next one appears) -> you picked that card;
   - click on the reroll button under a card, and that card's column changed -> that card
     was rerolled (the button you clicked decides which card, not which column changed most:
     after a few quick rerolls several columns have changed at once);
   - every card column changed + click next to them -> you hid the screen (choice deferred);
   - one column changed (and only that one), click elsewhere -> that card was rerolled;
   - (almost) nothing changed                       -> the click did nothing.
   - click inside a card, and every column changed a lot but just not enough to be sure
     (a pick animation measured 0.32 in a real game) -> that card was PROBABLY picked: the
     chat ("<you> has chosen X") is sent with the next request to confirm it.
   - the screen found closed (by any click's check) within a few seconds of a click inside a
     card, without a reroll or another card click in between -> that card was PROBABLY
     picked: a pick can take seconds to close the screen (e.g. while dead).
   Every click is checked on its own: quick clicks right after each other are not skipped.
3. While the screen is hidden we check on your next clicks whether it is open again
   (the very same picture: another card screen in the same frames is not it). Then the
   advice is shown again.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from PIL import Image

from .capture import Shot, changed_fraction

PICKED = "picked"
HIDDEN = "hidden"
REROLL = "reroll"
MAYBE = "maybe"
PROBABLE = "probable"  # the screen is gone after a probable pick: that card was picked

# Thresholds (fraction of changed pixels per card column). Every click is logged with the
# measured values, so these can be tuned after real games.
CLOSED_MIN = 0.35        # every column changed at least this much -> screen closed
# A reroll changes only the icon and text on the same frame: measured 0.07-0.17 in real
# games, while a card that stayed gives 0.00.
REROLL_BUTTON_MIN = 0.04  # after a click on that card's reroll button: clear evidence
REROLL_MIN = 0.12        # fallback, click elsewhere: stricter (no hover glow taken for a reroll)
OTHERS_MAX = 0.10        # the other columns stayed (almost) the same...
OTHERS_RATIO = 3.0       # ...or changed at least 3x less than the rerolled card
REOPEN_MAX = 0.25        # cards (most of them) on screen at a click
# The hidden screen open again: the same picture, so (almost) unchanged. In real games the
# screen that really came back measured [0.0, 0.0, 0.0]; another card screen (the next level's,
# Stat Anvil shards, rerolled cards in the same frames) 0.09-0.24, and was taken for it.
REOPEN_SAME_MAX = 0.06   # the median column; the one under the mouse may light up (REOPEN_MAX)
# A click inside a card, then the screen closed within this time without a reroll or another
# card click in between: that card was picked. From real games: every 'hidden' within 1-6 s of
# a card click was a pick going through slowly ([0.27, 0.13, 0.19] at the first look), none
# came from the hide button, and those augments were lost (Jhin: Critical Rhythm, escAPADe).
CARD_THEN_CLOSED_S = 8.0
# Click inside a card: the clicked card and most others changed at least this much, but less
# than CLOSED_MIN -> probably picked (measured [0.32, 0.32, 0.24] on a real, missed pick).
MAYBE_MIN = 0.25
# The reroll buttons sit just below each card; the big hide button lower, in the middle.
# Band below the cards that counts as a reroll button, as a share of the card height.
REROLL_BAND = 0.17
ROUND_TIMEOUT_S = 150.0  # open screen without a recognized pick: treated as deferred
AUGMENT_LEVELS = (3, 7, 11, 15)  # the levels an augment choice screen comes at


@dataclass
class Card:
    name: str
    x: float              # centre of the card, fraction of the crop (0 = left)
    random: bool = False  # grants a random other augment (result shows in the chat)
    effect: str = ""      # card text in short (e.g. which items a quest asks for)
    left: float = -1.0    # edges of the card (fraction of the crop); -1 = unknown
    right: float = -1.0

    def has_edges(self) -> bool:
        return 0.0 <= self.left < self.x < self.right <= 1.0


@dataclass
class Round:
    level: int
    cards: list[Card]
    top: float            # top of the cards (fraction of the crop)
    bottom: float         # bottom of the cards
    shot_left: int
    shot_top: int
    shot_width: int
    shot_height: int
    reference: Image.Image
    advice: object = None
    hidden: bool = False
    rerolled: set[int] = field(default_factory=set)   # positions (from the left) already rerolled
    changed: set[int] = field(default_factory=set)    # rerolled after Claude read the cards
    opened_at: float = field(default_factory=time.monotonic)
    maybe: int | None = None  # card probably picked (to confirm through the chat)
    empower: bool = False     # extra screen of ability Empower cards: no augment slot
    card_click: int | None = None  # last card clicked while the cards were on screen
    card_click_at: float = 0.0

    def half_width(self) -> float:
        xs = sorted(c.x for c in self.cards)
        gaps = [b - a for a, b in zip(xs, xs[1:]) if b - a > 0.02]
        return 0.3 * (min(gaps) if gaps else 0.3)

    def band(self) -> tuple[float, float]:
        """Vertical band inside the cards to compare (margin against inaccuracy)."""
        h = self.bottom - self.top
        return self.top + 0.15 * h, self.bottom - 0.15 * h

    def names(self) -> set[str]:
        return {c.name.lower() for c in self.cards}


class AugmentTracker:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.owned: list[str] = []     # what you really picked (or "unknown")
        self.effects: dict[str, str] = {}  # name -> card text in short
        self.round: Round | None = None
        self.last_changes: list[float] = []
        self.last_pick_random = False  # the last pick grants a random augment
        self.picked_at = 0.0           # time.monotonic() of the last noted pick

    def saved(self) -> dict:
        """What you picked, to keep across a restart of the coach."""
        return {"owned": list(self.owned), "effects": dict(self.effects)}

    def restore(self, saved: dict) -> None:
        self.owned = [str(n) for n in saved.get("owned") or []]
        self.effects = {str(k): str(v) for k, v in (saved.get("effects") or {}).items()}

    # -- rounds --------------------------------------------------------------
    def open_round(self, level: int, cards: list[Card], shot: Shot, top: float = 0.2,
                   bottom: float = 0.8, advice: object = None, empower: bool = False) -> None:
        if not cards:
            return
        top, bottom = max(0.0, min(top, bottom)), min(1.0, max(top, bottom))
        if bottom - top < 0.1:  # nonsense values: safe default
            top, bottom = 0.2, 0.8
        self.round = Round(level, sorted(cards, key=lambda c: c.x), top, bottom, shot.left,
                           shot.top, shot.width, shot.height, shot.thumb(), advice,
                           empower=empower)

    def is_open(self) -> bool:
        return self.round is not None and not self.round.hidden

    def is_hidden(self) -> bool:
        return self.round is not None and self.round.hidden

    def reminder(self) -> str | None:
        """Text for the overlay while a choice screen is hidden (or open for a long time)
        without a recognized pick, so you don't forget it. Gone once you pick, the screen is
        open again or a next choice screen is rated."""
        r = self.round
        if r is None or not r.hidden:
            return None
        if r.empower:
            return "⚠ Empower (" + "/".join(c.name for c in r.cards) + ") not picked yet?"
        # F7 is often pressed a level later than the screen came: name the screen's level.
        screen = max((lv for lv in AUGMENT_LEVELS if lv <= r.level), default=0)
        if r.level - screen > 2:  # e.g. a screen at level 21 is not the level 15 one
            screen = 0
        return f"⚠ Level {screen} augment not picked yet?" if screen else "⚠ Augment not picked yet?"

    def same_cards(self, names: list[str]) -> bool:
        return self.round is not None and self.round.names() == {n.lower() for n in names}

    def expire(self, now: float | None = None) -> bool | str:
        """An open screen without a recognized click for a long time: treat it as deferred
        (True), or, after a probable pick, as that pick (its name).

        Without a probable pick it never counts as a pick: you may simply not have chosen
        yet. If you did pick, the next choice screen (other cards) notes this one as "unknown".
        """
        r = self.round
        if r and not r.hidden and (now or time.monotonic()) - r.opened_at > ROUND_TIMEOUT_S:
            if r.maybe is not None:
                return self.record_probable()
            r.hidden = True
            return True
        return False

    def record_pick(self, index: int) -> str:
        """Notes the picked card. A card rerolled after Claude read it is a different card
        than the name we have: noted as 'unknown' instead of a wrong augment."""
        assert self.round is not None
        if index in self.round.changed:
            self.record_unknown_pick()
            return "unknown"
        card = self.round.cards[index]
        self._note(card.name, card)
        self.last_pick_random = card.random
        self.round = None
        return card.name

    def replace_last(self, old: str, new: str | list[str]) -> None:
        """A random augment became X (or X and Y, e.g. Transmute: Chaos): replace the card
        name with what you really got, one entry per augment."""
        new = [new] if isinstance(new, str) else list(new)
        for i in range(len(self.owned) - 1, -1, -1):
            if self.owned[i] == old:
                self.owned[i:i + 1] = new
                return

    def _note(self, name: str, card: Card | None = None) -> None:
        self.owned.append(name)
        self.picked_at = time.monotonic()
        if card is not None and card.effect:
            self.effects[name] = card.effect

    def record_unknown_pick(self) -> None:
        self._note("unknown")
        self.round = None

    def close_unresolved(self) -> str:
        """A new choice screen while the previous one had no recognized pick. A card that was
        probably picked is noted with '(probably)' (its exact text is still found by name);
        otherwise 'unknown'."""
        r = self.round
        if r is not None and r.maybe is not None and r.maybe not in r.changed:
            card = r.cards[r.maybe]
            name = f"{card.name} (probably)"
            self._note(name, card)
            self.round = None
            return name
        self.record_unknown_pick()
        return "unknown"

    def record_probable(self) -> str:
        """The screen closed after the probable pick: note that card as '(probably)' (its
        exact text is still found by name; the chat may not say it)."""
        r = self.round
        assert r is not None and r.maybe is not None
        if r.maybe in r.changed:  # rerolled after Claude read it: name unknown
            self.record_unknown_pick()
            return "unknown"
        card = r.cards[r.maybe]
        name = f"{card.name} (probably)"
        self._note(name, card)
        self.last_pick_random = card.random
        self.round = None
        return name

    def mark_maybe(self, index: int) -> None:
        if self.round is not None:
            self.round.maybe = index

    def note_card_click(self, index: int, before: Image.Image | None,
                        now: float | None = None) -> None:
        """A click inside a card. Remembered if the cards were on screen at that moment: should
        the screen turn out closed shortly after, that click was the pick."""
        r = self.round
        if r is None or r.hidden:
            return
        if before is not None and not self.showing_cards(before):
            return  # the screen was already gone: this click picks nothing
        r.card_click, r.card_click_at = index, (now or time.monotonic())

    def _pick_candidate(self, now: float | None = None) -> int | None:
        """The card that was (probably) picked if the screen is found closed now: the probable
        pick, else a card clicked just before."""
        r = self.round
        if r is None:
            return None
        if r.maybe is not None:
            return r.maybe
        if r.card_click is not None and (now or time.monotonic()) - r.card_click_at <= CARD_THEN_CLOSED_S:
            r.maybe = r.card_click  # record_probable() notes this card
            return r.card_click
        return None

    def confirm_from_chat(self, names: list[str]) -> int | None:
        """The chat lists what the player has chosen: if that is a card of the screen with a
        probable pick, record that card as picked. Returns its index, or None."""
        r = self.round
        if r is None or r.maybe is None:
            return None
        said = {_norm(n) for n in names}
        for i, c in enumerate(r.cards):
            if _norm(c.name) in said:
                return i
        return None

    def hide(self) -> None:
        if self.round:
            self.round.hidden = True

    def reopen(self) -> None:
        if self.round:
            self.round.hidden = False
            self.round.opened_at = time.monotonic()

    # -- clicks --------------------------------------------------------------
    def card_box(self, i: int) -> tuple[float, float]:
        """Left and right edge of card i: as read from the screenshot, else estimated."""
        r = self.round
        assert r is not None
        c = r.cards[i]
        if c.has_edges():
            return c.left, c.right
        hw = r.half_width() * 1.45  # cards are ~85% of the spacing
        return c.x - hw, c.x + hw

    def card_at(self, x: int, y: int) -> int | None:
        """Index of the card you clicked, or None (next to it, reroll button, hide button...).

        Only a click inside the card itself counts: the area the screenshot showed it in.
        """
        r = self.round
        if r is None:
            return None
        fy = (y - r.shot_top) / r.shot_height
        if not (r.top <= fy <= r.bottom):
            return None
        fx = (x - r.shot_left) / r.shot_width
        for i in range(len(r.cards)):
            left, right = self.card_box(i)
            if left <= fx <= right:
                return i
        return None

    def near_reroll_buttons(self, x: int, y: int) -> bool:
        """A click just around the reroll buttons (below the cards): one that may have missed
        a button. A click elsewhere (e.g. the skill level-up arrows at the bottom of the
        screen, from a real game) never rerolls a card."""
        r = self.round
        if r is None:
            return False
        fx = (x - r.shot_left) / r.shot_width
        fy = (y - r.shot_top) / r.shot_height
        height = r.bottom - r.top
        return (0.0 <= fx <= 1.0 and fy <= 1.0
                and r.bottom - 0.05 * height <= fy <= r.bottom + 2 * REROLL_BAND * height)

    def reroll_button_at(self, x: int, y: int) -> int | None:
        """Index of the card whose reroll button you clicked (just below that card), or None."""
        r = self.round
        if r is None:
            return None
        fy = (y - r.shot_top) / r.shot_height
        if not (r.bottom < fy <= r.bottom + REROLL_BAND * (r.bottom - r.top)):
            return None
        fx = (x - r.shot_left) / r.shot_width
        for i in range(len(r.cards)):
            left, right = self.card_box(i)
            if left <= fx <= right:
                return i
        return None

    def _column(self, i: int) -> tuple[float, float]:
        """Horizontal measuring zone of card i: its middle (margin for inaccuracy)."""
        c = self.round.cards[i]
        left, right = self.card_box(i)
        hw = min(c.x - left, right - c.x) * 0.7
        return c.x - hw, c.x + hw

    def column_changes(self, before: Image.Image, after: Image.Image) -> list[float]:
        """Changed share per card, measured in the middle of each card (margin for inaccuracy)."""
        r = self.round
        assert r is not None
        y0, y1 = r.band()
        return [changed_fraction(before, after, *self._column(i), y0, y1) for i in range(len(r.cards))]

    def showing_cards(self, img: Image.Image) -> bool:
        """True if (most of) the cards of this screen are visible in img. Most, not all: the
        card under your mouse lights up."""
        assert self.round is not None
        changes = sorted(self.column_changes(self.round.reference, img))
        return changes[len(changes) // 2] <= REOPEN_MAX

    def note_reroll(self, card: int, now: Image.Image) -> None:
        """A card was rerolled: remember it, and that this card now looks like this.

        Only that card's column is copied into the reference: another card may have been
        rerolled at the same moment and must still look 'changed' to its own check.
        """
        r = self.round
        if r is None:
            return
        r.rerolled.add(card)
        r.changed.add(card)
        r.card_click = None  # the screen stayed open: an earlier card click picked nothing
        ref = r.reference.copy()
        if now.size != ref.size:
            now = now.resize(ref.size)
        left, right = self.card_box(card)
        w = ref.width
        box = (max(0, int(w * left)), 0, min(w, int(w * right) + 1), ref.height)
        ref.paste(now.crop(box), box[:2])
        r.reference = ref

    def classify_reroll(self, card: int, before: Image.Image | None, after: Image.Image) -> bool:
        """After a click on the reroll button of this card: did this card change?

        Compared with the image from just before the click and with the reference (the game
        may already have reacted when the button went down). Only this card counts, so other
        cards rerolled right before or after don't matter.
        """
        r = self.round
        if r is None or card in r.rerolled:
            return False
        y0, y1 = r.band()
        x0, x1 = self._column(card)
        bases = ([before] if before is not None else []) + [r.reference]
        changes = [changed_fraction(b, after, x0, x1, y0, y1) for b in bases]
        all_cols = self.column_changes(r.reference, after)
        self.last_changes = [round(c, 2) for c in changes] + [[round(c, 2) for c in all_cols]]
        if min(all_cols) >= CLOSED_MIN:
            return False  # the whole screen changed (closed): not a reroll
        return max(changes) >= REROLL_BUTTON_MIN

    def classify(self, before: Image.Image | None, after: Image.Image,
                 clicked: int | None, may_reroll: bool = True) -> tuple[str | None, int | None]:
        """(PICKED, card) / (HIDDEN, None) / (REROLL, card) / (None, None).

        Compares with the image from just before the click first, and if that gives nothing,
        with the image Claude read the cards from (in case the game already reacted when the
        mouse button went down). may_reroll: the click was near the reroll buttons (else a
        single card that changed is not a reroll: e.g. the card you just clicked animating).
        """
        r = self.round
        if r is None:
            return None, None
        if before is not None and not self.showing_cards(before) and self._pick_candidate() is not None:
            # From a real game: the pick went through ([0.41, 0.34, 0.25] while dead), the
            # chat did not say so, and the screen counted as deferred for 8 minutes while the
            # augment was working. Gone without a click that hid it: the probable card it is.
            changes = self.column_changes(r.reference, before)
            self.last_changes = [round(c, 2) for c in changes] + ["gone after the probable pick"]
            return PROBABLE, r.maybe
        if clicked is not None:
            # A click inside a card picks it, if the cards were on screen when you clicked.
            seen = before is None or self.showing_cards(before)
            changes = self.column_changes(before if before is not None else r.reference, after)
            self.last_changes = [round(c, 2) for c in changes] + ([] if seen else ["not on screen"])
            if seen and changes[clicked] >= CLOSED_MIN:
                return PICKED, clicked
            # The picked card lingers during the pick animation, so its own column can change
            # little (0.21 on a real pick) while the rest of the screen closed.
            if seen and sorted(changes)[len(changes) // 2] >= CLOSED_MIN:
                return PICKED, clicked
            if seen and changes[clicked] >= MAYBE_MIN and sorted(changes)[len(changes) // 2] >= MAYBE_MIN:
                return MAYBE, clicked
            return None, None
        log = []
        for base in ([before] if before is not None else []) + [r.reference]:
            changes = self.column_changes(base, after)
            log.append([round(c, 2) for c in changes])
            result = self._judge(changes)
            if result[0] == REROLL and not may_reroll:
                result = None, None
            if result[0]:
                self.last_changes = log
                return result
        self.last_changes = log
        return None, None

    def _judge(self, changes: list[float]) -> tuple[str | None, int | None]:
        """For a click next to the cards (not on a reroll button): the screen hidden, or, as
        a fallback when the button was missed, a card rerolled. The fallback only counts one
        card that changed while the others clearly did not, and never a card that was
        already rerolled."""
        if min(changes) >= CLOSED_MIN:
            card = self._pick_candidate()
            if card is not None:
                return PROBABLE, card  # closing after the probable pick or a card click
            return HIDDEN, None
        j = max(range(len(changes)), key=lambda i: changes[i])
        others = max((c for i, c in enumerate(changes) if i != j), default=0.0)
        already = self.round is not None and j in self.round.rerolled
        if self.round is not None and self.round.maybe is not None:
            return None, None  # probably picked: the screen is closing, not rerolling
        if changes[j] >= REROLL_MIN and not already and (
                others <= OTHERS_MAX or others * OTHERS_RATIO <= changes[j]):
            return REROLL, j
        return None, None

    def looks_open_again(self, now: Image.Image) -> bool:
        r = self.round
        if r is None:
            return False
        changes = self.column_changes(r.reference, now)
        self.last_changes = [round(c, 2) for c in changes]
        return max(changes) <= REOPEN_MAX and sorted(changes)[len(changes) // 2] <= REOPEN_SAME_MAX

    def owned_text(self) -> str:
        return ", ".join(self.owned) if self.owned else "none yet"

    def owned_for_advice(self) -> list[str]:
        """Your augments with their effect, so the item advice can plan e.g. quest items."""
        return [f"{n} ({self.effects[n]})" if self.effects.get(n) else n for n in self.owned]


def _norm(name: str) -> str:
    return "".join(ch for ch in name.lower() if ch.isalnum())
