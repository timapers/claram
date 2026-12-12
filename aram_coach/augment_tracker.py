"""Houdt bij welke augments je echt kiest, op basis van waar je klikt.

Werkwijze per keuzescherm:
1. Claude leest de kaarten en geeft per kaart de horizontale positie (x, 0-1) en de
   bovenkant/onderkant van de kaarten.
2. Bij een klik vergelijken we het scherm vóór en kort ná de klik (lokaal, kleine
   grijswaardenbeelden, geen Claude-call):
   - alle kaartkolommen veranderd + klik óp een kaart -> je koos die kaart;
   - alle kaartkolommen veranderd + klik ernaast      -> je verborg het scherm (keuze uitgesteld);
   - één kolom veranderd                               -> reroll van die kaart;
   - (bijna) niets veranderd                           -> klik telde niet.
3. Is het scherm verborgen, dan kijken we bij je volgende klikken of het weer open staat
   (dezelfde kaarten als voordien). Dan tonen we het advies opnieuw.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from PIL import Image

from .capture import Shot, changed_fraction

PICKED = "picked"
HIDDEN = "hidden"
REROLL = "reroll"

# Drempels (fractie veranderde pixels per kaartkolom). Elke klik wordt gelogd met de
# gemeten waarden, zodat we deze na echte games kunnen bijstellen.
CLOSED_MIN = 0.35        # elke kolom minstens zoveel veranderd -> scherm dicht
REROLL_MIN = 0.12        # de veranderde kolom bij een reroll (zelfde kader: enkel icoon/tekst wijzigt)
OTHERS_MAX = 0.10        # de andere kolommen bleven (bijna) gelijk...
OTHERS_RATIO = 3.0       # ...of minstens 3x minder veranderd dan de gererollde kaart
REOPEN_MAX = 0.25        # alle kolommen lijken weer op het origineel -> scherm terug open
ROUND_TIMEOUT_S = 150.0  # open scherm zonder herkende keuze


@dataclass
class Card:
    name: str
    x: float              # midden van de kaart, fractie van de uitsnede (0 = links)
    random: bool = False  # geeft een willekeurige andere augment (resultaat in de chat)
    effect: str = ""      # kaarttekst in het kort (bv. welke items een quest vraagt)


@dataclass
class Round:
    level: int
    cards: list[Card]
    top: float            # bovenkant van de kaarten (fractie van de uitsnede)
    bottom: float         # onderkant van de kaarten
    shot_left: int
    shot_top: int
    shot_width: int
    shot_height: int
    reference: Image.Image
    advice: object = None
    hidden: bool = False
    rerolled: set[int] = field(default_factory=set)   # posities (van links) die al gererold zijn
    opened_at: float = field(default_factory=time.monotonic)

    def half_width(self) -> float:
        xs = sorted(c.x for c in self.cards)
        gaps = [b - a for a, b in zip(xs, xs[1:]) if b - a > 0.02]
        return 0.3 * (min(gaps) if gaps else 0.3)

    def band(self) -> tuple[float, float]:
        """Verticale band binnen de kaarten om te vergelijken (marge tegen onnauwkeurigheid)."""
        h = self.bottom - self.top
        return self.top + 0.15 * h, self.bottom - 0.15 * h

    def names(self) -> set[str]:
        return {c.name.lower() for c in self.cards}


class AugmentTracker:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.owned: list[str] = []     # wat je echt koos (of "onbekend")
        self.effects: dict[str, str] = {}  # naam -> kaarttekst in het kort
        self.round: Round | None = None
        self.last_changes: list[float] = []
        self.last_pick_random = False  # laatste keuze gaf een willekeurige augment

    # -- rondes --------------------------------------------------------------
    def open_round(self, level: int, cards: list[Card], shot: Shot, top: float = 0.2,
                   bottom: float = 0.8, advice: object = None) -> None:
        if not cards:
            return
        top, bottom = max(0.0, min(top, bottom)), min(1.0, max(top, bottom))
        if bottom - top < 0.1:  # onzinnige waarden: veilige standaard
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
        """Sluit een open scherm waarvan we de keuze gemist hebben (verborgen schermen blijven)."""
        r = self.round
        if r and not r.hidden and (now or time.monotonic()) - r.opened_at > ROUND_TIMEOUT_S:
            self.owned.append("onbekend")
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
        """Een willekeurige augment werd X: vervang de kaartnaam door wat je echt kreeg."""
        for i in range(len(self.owned) - 1, -1, -1):
            if self.owned[i] == old:
                self.owned[i] = new
                return

    def record_unknown_pick(self) -> None:
        self.owned.append("onbekend")
        self.round = None

    def hide(self) -> None:
        if self.round:
            self.round.hidden = True

    def reopen(self) -> None:
        if self.round:
            self.round.hidden = False
            self.round.opened_at = time.monotonic()

    # -- klikken -------------------------------------------------------------
    def card_at(self, x: int, y: int) -> int | None:
        """Index van de kaart waar je op klikte, of None (ernaast, reroll-knop, verberg-knop...)."""
        r = self.round
        if r is None:
            return None
        fy = (y - r.shot_top) / r.shot_height
        if not (r.top <= fy <= r.bottom):
            return None
        fx = (x - r.shot_left) / r.shot_width
        best = min(range(len(r.cards)), key=lambda i: abs(r.cards[i].x - fx))
        # klikzone iets breder dan de vergelijkingskolom (kaarten zijn ~85% van de tussenafstand)
        return best if abs(r.cards[best].x - fx) <= r.half_width() * 1.45 else None

    def column_changes(self, before: Image.Image, after: Image.Image) -> list[float]:
        r = self.round
        assert r is not None
        hw = r.half_width()
        y0, y1 = r.band()
        return [changed_fraction(before, after, c.x - hw, c.x + hw, y0, y1) for c in r.cards]

    def classify(self, before: Image.Image | None, after: Image.Image,
                 clicked: int | None) -> tuple[str | None, int | None]:
        """(PICKED, kaart) / (HIDDEN, None) / (REROLL, kaart) / (None, None).

        Vergelijkt eerst met het beeld van vlak vóór de klik, en als dat niets oplevert met
        het beeld waarop Claude de kaarten las (voor als de game al reageerde bij het
        indrukken van de muisknop).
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
        return ", ".join(self.owned) if self.owned else "nog geen"

    def owned_for_advice(self) -> list[str]:
        """Je augments met hun effect erbij, zodat het itemadvies bv. quest-items inplant."""
        return [f"{n} ({self.effects[n]})" if self.effects.get(n) else n for n in self.owned]
