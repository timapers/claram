"""Beslist wanneer er advies gevraagd wordt.

Mayhem toont het augmentscherm bij de start (level 3) en op level 7, 11 en 15,
maar je kan alleen kiezen als je winkel open is: bij de start of als je dood bent.
De API zegt niet of het scherm open staat, dus we nemen dan een screenshot en
laten Claude bevestigen of er kaarten zichtbaar zijn.
"""
from __future__ import annotations

from .game_state import GameState

START_WINDOW_S = 60.0     # aan het begin sta je in de fontein
RETRY_DELAY_S = 2.5       # scherm nog niet zichtbaar? even later opnieuw
NEXT_SCREEN_DELAY_S = 5.0 # meerdere schermen na elkaar (na je keuze)
MAX_MISSES = 2            # daarna geven we die drempel op (sneltoets blijft werken)

AUGMENT = "augment"
ITEMS = "items"
RESPAWNED = "respawned"


class TriggerState:
    def __init__(self, augment_levels: list[int]):
        self.levels = sorted(augment_levels)
        self.reset()

    def reset(self) -> None:
        self.handled: set[int] = set()
        self.busy = False
        self.misses = 0
        self.next_allowed = 0.0
        self.was_dead = False

    def pending(self, level: int) -> list[int]:
        return [lv for lv in self.levels if lv <= level and lv not in self.handled]

    def update(self, state: GameState, now: float) -> list[str]:
        events: list[str] = []
        dead = state.me.is_dead
        shop_open = dead or state.game_time < START_WINDOW_S
        pending = self.pending(state.me.level)

        if pending and shop_open and not self.busy and now >= self.next_allowed:
            self.busy = True
            events.append(AUGMENT)
        elif dead and not self.was_dead and not pending and not self.busy:
            events.append(ITEMS)

        if self.was_dead and not dead:
            events.append(RESPAWNED)
        self.was_dead = dead
        return events

    def on_augment_result(self, level: int, cards_visible: bool, now: float) -> None:
        self.busy = False
        pending = self.pending(level)
        if cards_visible:
            if pending:
                self.handled.add(pending[0])
            self.misses = 0
            self.next_allowed = now + NEXT_SCREEN_DELAY_S
            return
        self.misses += 1
        self.next_allowed = now + RETRY_DELAY_S
        if self.misses >= MAX_MISSES and pending:
            self.handled.add(pending[0])
            self.misses = 0

    def on_call_failed(self, now: float) -> None:
        self.busy = False
        self.next_allowed = now + RETRY_DELAY_S
