"""Hoofdprogramma: leest de game, vraagt advies, toont het in de overlay."""
from __future__ import annotations

import json
import logging
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import capture, game_state, triggers
from .advisor import Advice, Advisor, AdviceError
from .augment_tracker import HIDDEN, PICKED, REROLL, AugmentTracker, Card
from .champions import Champions
from .config import ROOT, Config, load_config
from .hotkeys import start_hotkeys, start_mouse_watch
from .items import load_aram_items
from .live_client import LiveClient
from .overlay import Overlay, make_dpi_aware

LOG_DIR = ROOT / "logs"
GAME_GONE_AFTER_S = 5.0
log = logging.getLogger("aram_coach")


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ui: queue.Queue = queue.Queue()
        self.live = LiveClient(cfg.live_client_url)
        self.triggers = triggers.TriggerState(cfg.augment_levels)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.call_lock = threading.Lock()
        self.state: game_state.GameState | None = None
        self.in_game = False
        self.last_seen = 0.0
        self.last_game_time = 0.0

        # Klikken volgen om te weten welke augment je echt koos.
        self.tracker = AugmentTracker()
        self.track_lock = threading.RLock()
        self.armed = False                 # screenshot genomen, advies nog onderweg
        self.click_before = None           # beeld op het moment dat je de muisknop indrukte
        self.pending_click = None          # klik tijdens het wachten op advies: (x, y, beeld)
        self.resolving = False
        self.last_reopen_check = 0.0
        self.respawned_at = -1e9
        self.pending_chat: tuple[bytes, str] | None = None  # chat na een willekeurige augment

        # Itemadvies hergebruiken zolang jouw items en die van de vijanden niet veranderen.
        self.last_item_key: tuple | None = None
        self.last_item_advice: Advice | None = None

        patch, items = load_aram_items()
        log.info("Data Dragon patch %s, %d ARAM-items", patch, len(items))
        self.champions = Champions(patch)
        self.advisor = Advisor(cfg, items, patch, self.champions)

        make_dpi_aware()
        self.overlay = Overlay(cfg)
        self.overlay.set_status("wacht op game")

    # -- UI-thread -------------------------------------------------------
    def post(self, fn, *args) -> None:
        self.ui.put((fn, args))

    def _drain_ui(self) -> None:
        try:
            while True:
                fn, args = self.ui.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.overlay.root.after(100, self._drain_ui)

    def run(self) -> None:
        keys_ok = start_hotkeys({
            self.cfg.hotkey_analyze: lambda: self.request_advice(manual=True),
            self.cfg.hotkey_toggle: lambda: self.post(self.overlay.toggle),
        })
        if keys_ok:
            log.info("Sneltoetsen: %s = analyseer nu, %s = toon/verberg",
                     self.cfg.hotkey_analyze, self.cfg.hotkey_toggle)
        if start_mouse_watch(self._mouse_down, self._mouse_up,
                             active=self._tracking_active):
            log.info("Augmentkeuzes worden gevolgd via je klikken")
        threading.Thread(target=self._poll_loop, daemon=True, name="poll").start()
        self.overlay.root.after(100, self._drain_ui)
        self.overlay.root.mainloop()

    # -- game uitlezen -----------------------------------------------------
    def _poll_loop(self) -> None:
        while True:
            try:
                self._tick()
            except Exception:
                log.exception("Fout tijdens het uitlezen van de game")
            time.sleep(self.cfg.poll_interval_s)

    def _tick(self) -> None:
        now = time.monotonic()
        data = self.live.all_game_data()
        state = game_state.parse(data) if data else None
        if state is None:
            if self.in_game and now - self.last_seen > GAME_GONE_AFTER_S:
                self._end_game()
            return
        if not self.in_game or state.game_time + 5 < self.last_game_time:
            self._start_game(data, state)
        self.state = state
        self.last_seen = now
        self.last_game_time = state.game_time

        with self.track_lock:
            if self.tracker.expire(now):
                log.info("Augmentkeuze gemist (geen klik herkend), genoteerd als onbekend")
        for event in self.triggers.update(state, now):
            if event == triggers.AUGMENT:
                self.request_advice(auto_augment=True)
            elif event == triggers.ITEMS:
                if self.last_item_advice and self._item_key(state) == self.last_item_key:
                    log.info("Items onveranderd sinds vorig advies: geen nieuwe vraag")
                    self.post(self.overlay.show_advice, self.last_item_advice)
                else:
                    self.request_advice(with_screenshot=False)
            elif event == triggers.RESPAWNED:
                self.respawned_at = now
                self.post(self.overlay.root.after, int(self.cfg.collapse_after_respawn_s * 1000),
                          self._collapse_if_alive)

    def _item_key(self, state: game_state.GameState) -> tuple:
        """Itemadvies hangt af van jouw items, je augments en de items van de vijanden."""
        return (tuple(state.me.items), tuple(self.tracker.owned),
                tuple(tuple(sorted(p.items)) for p in state.enemies))

    def _collapse_if_alive(self) -> None:
        state = self.state
        if (state is not None and not state.me.is_dead and not self.call_lock.locked()
                and not self.tracker.is_open()):
            self.overlay.collapse()

    def _start_game(self, data: dict, state: game_state.GameState) -> None:
        self.in_game = True
        self.triggers.reset()
        self.advisor.reset()
        self.last_item_key, self.last_item_advice = None, None
        with self.track_lock:
            self.tracker.reset()
            self.armed = False
            self.pending_click = None
        log.info("Game gestart: %s als %s", state.game_mode, state.me.champion)
        self.post(self.overlay.clear)
        self.post(self.overlay.set_title, state.me.champion)
        self.post(self.overlay.set_status, "klaar", "ok")
        champs = [state.me.champion, *[p.champion for p in state.allies + state.enemies]]
        threading.Thread(target=self.champions.prefetch, args=(champs,), daemon=True).start()
        # Ruwe data bewaren: handig om te zien of Riot ooit augments in de API zet.
        LOG_DIR.mkdir(exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        (LOG_DIR / f"game-{stamp}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
        fields = game_state.find_augment_fields(data)
        if fields:
            log.info("Augment-velden in de API gevonden: %s", fields[:10])

    def _end_game(self) -> None:
        self.in_game = False
        self.state = None
        log.info("Game voorbij")
        self.post(self.overlay.clear)
        self.post(self.overlay.set_title, None)
        self.post(self.overlay.set_status, "wacht op game")

    # -- advies ------------------------------------------------------------
    def request_advice(self, auto_augment: bool = False, manual: bool = False,
                       with_screenshot: bool = True, wait_s: float = 0.0) -> None:
        state = self.state
        if state is None:
            self.post(self.overlay.set_status, "geen game gevonden", "error")
            return
        got = self.call_lock.acquire(timeout=wait_s) if wait_s else self.call_lock.acquire(blocking=False)
        if not got:
            return  # er loopt al een vraag
        self.post(self.overlay.set_status, "denkt na…", "busy")
        self.worker.submit(self._advise, state, auto_augment, manual, with_screenshot)

    def _advise(self, state, auto_augment: bool, manual: bool, with_screenshot: bool) -> None:
        started = time.monotonic()
        shot = None
        try:
            if with_screenshot:
                if auto_augment:
                    time.sleep(self.cfg.screenshot_delay_s)
                shot = capture.grab_center(self.cfg.monitor)
                with self.track_lock:
                    self.armed, self.pending_click = True, None
                jpeg = shot.jpeg()
                if self.cfg.save_screenshots:
                    LOG_DIR.mkdir(exist_ok=True)
                    (LOG_DIR / f"shot-{time.strftime('%H%M%S')}.jpg").write_bytes(jpeg)
            else:
                jpeg = None
            # Verse state net voor de vraag (items/goud kunnen veranderd zijn).
            with self.track_lock:
                r = self.tracker.round
                rerolled = sorted(r.rerolled) if r is not None and jpeg else []
                chat, self.pending_chat = self.pending_chat, None
            advice: Advice = self.advisor.advise(self.state or state, jpeg, self.tracker.owned_for_advice(),
                                                 rerolled, chat)
        except AdviceError as e:
            log.warning("Advies mislukt: %s", e)
            self._advice_failed(auto_augment, str(e))
            return
        except Exception:
            log.exception("Onverwachte fout bij advies")
            self._advice_failed(auto_augment, "fout, zie log")
            return
        finally:
            self.call_lock.release()

        took = time.monotonic() - started
        u = self.advisor.last_usage
        log.info("Advies in %.1fs: kaarten=%s augments=%s items=%s | tokens in=%s cache=%s uit=%s",
                 took, advice.cards_visible,
                 [(p.name, round(p.x, 2), p.rating) + (("willekeurig",) if p.random_augment else ())
                  for p in advice.augments],
                 [p.name for p in advice.items], u.get("input_tokens"),
                 u.get("cache_read_input_tokens"), u.get("output_tokens"))
        gained = self._apply_gained(chat[1], advice.gained_augment.strip()) if chat else ""
        if advice.items:
            self.last_item_key = self._item_key(self.state or state)
            self.last_item_advice = advice.model_copy(
                update={"augments": [], "cards_visible": False})
        names = [p.name for p in advice.augments]
        # Een heranalyse van hetzelfde scherm (reroll, F7, of het verborgen scherm dat je
        # terug opende) telt niet als nieuw keuzescherm.
        same_screen = self.tracker.is_open() or (self.tracker.is_hidden() and self.tracker.same_cards(names))
        if auto_augment or (manual and advice.cards_visible and not same_screen):
            self.triggers.on_augment_result(state.me.level, advice.cards_visible, time.monotonic())
        if shot is not None and advice.cards_visible and advice.augments:
            outcome = self._open_round(state.me.level, advice, shot, same_screen)
            if outcome in (PICKED, HIDDEN):
                threading.Thread(target=self._after_choice, daemon=True).start()
                return
            if outcome == REROLL:
                self.request_advice(manual=True, wait_s=5)
                return
        else:
            with self.track_lock:
                self.armed = False
        if auto_augment and not advice.cards_visible:
            # Nog geen kaarten in beeld: stil opnieuw proberen, het oude advies laten staan.
            self.post(self.overlay.set_status, "klaar", "ok")
            return
        self.post(self.overlay.show_advice, advice)
        self.post(self.overlay.set_status, f"✓ {gained} · {took:.0f}s" if gained else f"{took:.0f}s", "ok")

    def _advice_failed(self, auto_augment: bool, message: str) -> None:
        with self.track_lock:
            self.armed = False
        if auto_augment:
            self.triggers.on_call_failed(time.monotonic())
        self.post(self.overlay.set_status, message, "error")

    # -- augmentkeuze volgen -------------------------------------------------
    def _open_round(self, level: int, advice: Advice, shot: capture.Shot,
                    same_screen: bool) -> str | None:
        """Start het volgen van dit keuzescherm. Kijkt ook of je al koos/rerolde/verborg
        terwijl Claude nadacht."""
        cards = [Card(p.name, p.x, p.random_augment, p.effect) for p in advice.augments]
        with self.track_lock:
            self.armed = False
            r = self.tracker.round
            if r is not None and not same_screen:
                # Vorig scherm (open of verborgen) zonder herkende keuze: als onbekend noteren.
                self.tracker.record_unknown_pick()
                log.info("Vorige augmentkeuze niet herkend, genoteerd als onbekend")
            rerolled = set(r.rerolled) if r is not None and same_screen else set()
            if r is not None and same_screen:
                level = r.level
            self.tracker.open_round(level, cards, shot, advice.cards_top, advice.cards_bottom, advice)
            if self.tracker.round is not None:
                self.tracker.round.rerolled = rerolled
            click, self.pending_click = self.pending_click, None
        now = capture.grab_center(self.cfg.monitor).thumb()
        with self.track_lock:
            if not self.tracker.is_open():
                return None
            idx = self.tracker.card_at(click[0], click[1]) if click else None
            result, card = self.tracker.classify(None, now, idx)
            log.info("Controle na het denken: verandering per kaart %s -> %s",
                     self.tracker.last_changes, result or "scherm ongewijzigd")
            if result == PICKED:
                self._announce_pick(self.tracker.record_pick(card))
            elif result == HIDDEN:
                self._announce_hidden()
            elif result == REROLL:
                self.tracker.round.rerolled.add(card)
                log.info("Reroll tijdens het denken: opnieuw analyseren")
        return result

    def _tracking_active(self) -> bool:
        return self.armed or self.tracker.round is not None

    def _mouse_down(self, x: int, y: int) -> None:
        self.click_before = None
        hidden = self.tracker.is_hidden()
        if hidden and (self.resolving or time.monotonic() - self.last_reopen_check < 1.0):
            return  # niet bij elke klik een beeld nemen terwijl de keuze verborgen is
        if self.armed or self.tracker.is_open() or hidden:
            try:
                self.click_before = capture.grab_center(self.cfg.monitor).thumb()
            except Exception:
                pass

    def _mouse_up(self, x: int, y: int) -> None:
        before, self.click_before = self.click_before, None
        with self.track_lock:
            if self.armed and not self.tracker.is_open():
                self.pending_click = (x, y, before)
                return
            if self.resolving:
                return
            if self.tracker.is_hidden():
                if before is None:
                    return
                self.last_reopen_check = time.monotonic()
                if self.tracker.looks_open_again(before):
                    # De kaarten stonden al terug open toen je klikte (heropenen niet gezien):
                    # deze klik is dus een keuze, reroll of opnieuw verbergen.
                    self.tracker.reopen()
                    log.info("Klik op terug geopende augmentkeuze %s", self.tracker.last_changes)
                    self.resolving = True
                    target, args = self._resolve_click, (self.tracker.card_at(x, y), before)
                else:
                    self.resolving = True
                    target, args = self._check_reopened, ()
            elif self.tracker.is_open():
                self.resolving = True
                target, args = self._resolve_click, (self.tracker.card_at(x, y), before)
            else:
                return
        threading.Thread(target=target, args=args, daemon=True).start()

    def _resolve_click(self, idx: int | None, before) -> None:
        try:
            result, card = None, None
            for delay in (0.8, 0.9, 1.2):  # animaties (bv. kaart die omdraait): tot 3x kijken
                time.sleep(delay)
                after = capture.grab_center(self.cfg.monitor).thumb()
                with self.track_lock:
                    if not self.tracker.is_open():
                        return
                    result, card = self.tracker.classify(before, after, idx)
                    log.info("Klik %s: verandering per kaart %s -> %s",
                             f"op kaart {idx + 1}" if idx is not None else "naast de kaarten",
                             self.tracker.last_changes, result or "niets")
                if result:
                    break
            if result == PICKED:
                with self.track_lock:
                    name = self.tracker.record_pick(card)
                self._announce_pick(name)
                self._after_choice()
            elif result == HIDDEN:
                with self.track_lock:
                    self._announce_hidden()
                self._after_choice()
            elif result == REROLL:
                with self.track_lock:
                    if self.tracker.round is not None:
                        self.tracker.round.rerolled.add(card)
                log.info("Reroll van kaart %d: opnieuw analyseren", card + 1)
                self.request_advice(manual=True, wait_s=10)
        except Exception:
            log.exception("Fout bij het herkennen van je klik")
        finally:
            self.resolving = False

    def _check_reopened(self) -> None:
        try:
            for delay in (0.8, 0.9):
                time.sleep(delay)
                now = capture.grab_center(self.cfg.monitor).thumb()
                with self.track_lock:
                    if not self.tracker.is_hidden():
                        return
                    if self.tracker.looks_open_again(now):
                        self.tracker.reopen()
                        advice = self.tracker.round.advice
                        log.info("Uitgestelde augmentkeuze terug geopend %s", self.tracker.last_changes)
                        if advice is not None:
                            self.post(self.overlay.show_advice, advice)
                        self.post(self.overlay.set_status, "keuze terug open", "ok")
                        return
        except Exception:
            log.exception("Fout bij het controleren van het keuzescherm")
        finally:
            self.resolving = False

    def _after_choice(self) -> None:
        """Na een keuze (of uitstel): eerst een eventueel volgend keuzescherm, anders itemadvies
        dat al rekening houdt met de augment die je net koos."""
        st = self.state
        if st is None:
            return
        with self.track_lock:
            random_pick = self.tracker.last_pick_random and bool(self.tracker.owned)
            self.tracker.last_pick_random = False
            card = self.tracker.owned[-1] if random_pick else ""
        if random_pick:
            # De game meldt in de chat welke augment je kreeg: die lezen we mee met de volgende vraag.
            time.sleep(1.5)
            try:
                jpeg = capture.grab_chat(self.cfg.monitor)
                if self.cfg.save_screenshots:
                    LOG_DIR.mkdir(exist_ok=True)
                    (LOG_DIR / f"chat-{time.strftime('%H%M%S')}.jpg").write_bytes(jpeg)
                with self.track_lock:
                    self.pending_chat = (jpeg, card)
                log.info("Willekeurige augment gekozen (%s): chat wordt gelezen", card)
                self.post(self.overlay.set_status, "chat lezen…", "busy")
            except Exception:
                log.exception("Chat-screenshot mislukt")
        due = len([lv for lv in self.cfg.augment_levels if lv <= st.me.level])
        if not self.tracker.is_hidden() and len(self.tracker.owned) < due:
            time.sleep(1.0)
            log.info("Nog een keuzescherm verwacht: opnieuw kijken")
            self.request_advice(manual=True, wait_s=10)
            return
        if self.last_item_advice and self._item_key(st) == self.last_item_key:
            self.post(self.overlay.show_advice, self.last_item_advice)
            return
        log.info("Itemadvies vragen met je augments: %s", self.tracker.owned_text())
        self.request_advice(with_screenshot=False, wait_s=10)

    def _apply_gained(self, card: str, gained: str) -> str:
        """Vervang de willekeurige augment door wat de chat meldt. Geeft die naam terug."""
        if not gained or gained.lower() == card.lower():
            log.info("Niet in de chat gevonden welke augment %s gaf", card)
            return ""
        with self.track_lock:
            self.tracker.replace_last(card, f"{gained} (via {card})")
        log.info("Via %s gekregen: %s (alle: %s)", card, gained, self.tracker.owned_text())
        return gained

    def _announce_pick(self, name: str | None) -> None:
        log.info("Augment gekozen: %s (alle: %s)", name or "onbekend", self.tracker.owned_text())
        self.post(self.overlay.set_status, f"✓ {name}" if name else "✓ gekozen", "ok")

    def _announce_hidden(self) -> None:
        self.tracker.hide()
        log.info("Augmentkeuze uitgesteld (scherm verborgen)")
        self.post(self.overlay.set_status, "keuze uitgesteld", "muted")
        self.post(self.overlay.collapse)


def main() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(),
                  logging.FileHandler(LOG_DIR / "aram_coach.log", encoding="utf-8")],
    )
    if sys.platform == "win32":
        # De game krijgt voorrang op de coach (CPU-tijd).
        import ctypes
        BELOW_NORMAL_PRIORITY_CLASS = 0x4000
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(),
                                                BELOW_NORMAL_PRIORITY_CLASS)
    cfg = load_config()
    if cfg.dry_run:
        log.info("DRY RUN: geen Claude-calls, nep-advies")
    App(cfg).run()
