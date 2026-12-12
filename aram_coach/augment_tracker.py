"""Keeps track of which augments you really pick, based on where you click.

Per choice screen:
1. Claude reads the cards and gives the horizontal position of each card (x, 0-1) and the
   top/bottom of the cards.
2. On a click we compare the screen just before and shortly after the click (locally, small
   grayscale images, no Claude call):
   - every card column changed + click on a card    -> you picked that card;
   - every card column changed + click next to them -> you hid the screen (choice deferred);
   - one column changed                             -> that card was rerolled;
   - (almost) nothing changed                       -> the click did nothing.
3. While the screen is hidden we check on your next clicks whether it is open again
   (the same cards as before). Then the advice is shown again.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from PIL import Image

from .capture import Shot, changed_fraction

PICKED = "picked"
HIDDEN = "hidden"
REROLL = "reroll"

# Thresholds (fraction of changed pixels per card column). Every click is logged with the
# measured values, so these can be tuned after real games.
CLOSED_MIN = 0.35        # every column changed at least this much -> screen closed
REROLL_MIN = 0.12        # the changed column on a reroll (same frame: only icon/text change)
OTHERS_MAX = 0.10        # the other columns stayed (almost) the same...
OTHERS_RATIO = 3.0       # ...or changed at least 3x less than the rerolled card
REOPEN_MAX = 0.25        # every column looks like the original again -> screen open again
ROUND_TIMEOUT_S = 150.0  # open screen without a recognized pick


@dataclass
class Card:
    name: str
    x: float              # centre of the card, fraction of the crop (0 = left)
    random: bool = False  # grants a random other augment (result shows in the chat)
    effect: str = ""      # card text in short (e.g. which items a quest asks for)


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
    opened_at: float = field(default_factory=time.monotonic)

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

    # -- rounds --------------------------------------------------------------
    def open_round(self, level: int, cards: list[Card], shot: Shot, top: float = 0.2,
                   bottom: float = 0.8, advice: object = None) -> None:
        if not cards:
            return
        top, bottom = max(0.0, min(top, bottom)), min(1.0, max(top, bottom))
        if bottom - top < 0.1:  # nonsense values: safe default
            top, bottom = 0.2, 0.8
        self.round = Round(level, sorted(cards, key=lambda c: c.x), top, bottom, shot.left,
                           shot.top, shot.width, shot.height, shot.thumb(), advice)

    def is_open(self) -> bool:
        return self.round is not None and not self.round.hidden

    def is_hidden(self) -> bool:
        return self.round is not None and self.round.hidden

    def same_cards(self, names: list[str]) -> bool:
        return self.round is not None and self.round.names() == {n.lower() for n in names}

    def expire(self, now: float | None = None) -> bool:
        """Close an open screen whose pick we missed (hidden screens stay)."""
        r = self.round
        if r and not r.hidden and (now or time.monotonic()) - r.opened_at > ROUND_TIMEOUT_S:
            self.owned.append("unknown")
            self.round = None
            return True
        return False

    def record_pick(self, index: int) -> str:
        assert self.round is not None
        card = self.round.cards[index]
        self.owned.append(card.name)
        if card.effect:
            self.effects[card.name] = card.effect
        self.last_pick_random = card.random
        self.round = None
        return card.name

    def replace_last(self, old: str, new: str) -> None:
        """A random augment became X: replace the card name with what you really got."""
        for i in range(len(self.owned) - 1, -1, -1):
            if self.owned[i] == old:
                self.owned[i] = new
                return

    def record_unknown_pick(self) -> None:
        self.owned.append("unknown")
        self.round = None

    def hide(self) -> None:
        if self.round:
            self.round.hidden = True

    def reopen(self) -> None:
        if self.round:
            self.round.hidden = False
            self.round.opened_at = time.monotonic()

    # -- clicks --------------------------------------------------------------
    def card_at(self, x: int, y: int) -> int | None:
        """Index of the card you clicked, or None (next to it, reroll button, hide button...)."""
        r = self.round
        if r is None:
            return None
        fy = (y - r.shot_top) / r.shot_height
        if not (r.top <= fy <= r.bottom):
            return None
        fx = (x - r.shot_left) / r.shot_width
        best = min(range(len(r.cards)), key=lambda i: abs(r.cards[i].x - fx))
        # click zone a bit wider than the comparison column (cards are ~85% of the spacing)
        return best if abs(r.cards[best].x - fx) <= r.half_width() * 1.45 else None

    def column_changes(self, before: Image.Image, after: Image.Image) -> list[float]:
        r = self.round
        assert r is not None
        hw = r.half_width()
        y0, y1 = r.band()
        return [changed_fraction(before, after, c.x - hw, c.x + hw, y0, y1) for c in r.cards]

    def classify(self, before: Image.Image | None, after: Image.Image,
                 clicked: int | None) -> tuple[str | None, int | None]:
        """(PICKED, card) / (HIDDEN, None) / (REROLL, card) / (None, None).

        Compares with the image from just before the click first, and if that gives nothing,
        with the image Claude read the cards from (in case the game already reacted when the
        mouse button went down).
        """
        r = self.round
        if r is None:
            return None, None
        log = []
        for base in ([before] if before is not None else []) + [r.reference]:
            changes = self.column_changes(base, after)
            log.append([round(c, 2) for c in changes])
            result = self._judge(changes, clicked)
            if result[0]:
                self.last_changes = log
                return result
        self.last_changes = log
        return None, None

    @staticmethod
    def _judge(changes: list[float], clicked: int | None) -> tuple[str | None, int | None]:
        if min(changes) >= CLOSED_MIN:
            return (PICKED, clicked) if clicked is not None else (HIDDEN, None)
        j = max(range(len(changes)), key=lambda i: changes[i])
        others = max((c for i, c in enumerate(changes) if i != j), default=0.0)
        if changes[j] >= REROLL_MIN and (others <= OTHERS_MAX or others * OTHERS_RATIO <= changes[j]):
            return REROLL, j
        return None, None

    def looks_open_again(self, now: Image.Image) -> bool:
        r = self.round
        if r is None:
            return False
        changes = self.column_changes(r.reference, now)
        self.last_changes = [round(c, 2) for c in changes]
        return max(changes) <= REOPEN_MAX

    def owned_text(self) -> str:
        return ", ".join(self.owned) if self.owned else "none yet"

    def owned_for_advice(self) -> list[str]:
        """Your augments with their effect, so the item advice can plan e.g. quest items."""
        return [f"{n} ({self.effects[n]})" if self.effects.get(n) else n for n in self.owned]
