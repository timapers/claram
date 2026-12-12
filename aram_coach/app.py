"""Main program: reads the game, asks for advice when you press a hotkey, shows it in the overlay.

The coach never asks Claude on its own: F7 rates the augment cards on screen, F8 gives the next
items. Everything else (reading the game, following your augment clicks) runs locally.
"""
from __future__ import annotations

import json
import logging
import queue
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import capture, game_state
from .advisor import Advice, Advisor, AdviceError
from .augment_tracker import HIDDEN, PICKED, REROLL, AugmentTracker, Card
from .champions import Champions
from .config import ROOT, Config, load_config
from .gamelog import GameLog
from .hotkeys import check_bindings, start_hotkeys, start_mouse_watch
from .items import is_small, load_aram_items, load_item_kinds
from .live_client import LiveClient
from .overlay import Overlay, make_dpi_aware

LOG_DIR = ROOT / "logs"
SAVE_PATH = LOG_DIR / "current_game.json"   # your augments, kept across a restart of the coach
GAME_GONE_AFTER_S = 5.0
AUGMENTS, ITEMS = "augments", "items"
log = logging.getLogger("aram_coach")


def load_saved_augments(path, key: list[str], started: float) -> dict | None:
    """Augments saved earlier in this same game (the coach was restarted mid-game).

    Same game = same players and champions, and it started at the same moment (with some
    margin for pauses and lag).
    """
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("game") == key and abs(float(saved.get("started")) - started) < 300:
            return saved
    except (OSError, ValueError, TypeError):
        pass
    return None


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ui: queue.Queue = queue.Queue()
        self.live = LiveClient(cfg.live_client_url)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.call_lock = threading.Lock()
        self.state: game_state.GameState | None = None
        self.in_game = False
        self.last_seen = 0.0
        self.last_game_time = 0.0
        self.was_dead = False
        self.game_key: list[str] | None = None
        self.game_folder: str | None = None
        self.logged: game_state.Player | None = None  # last state written to the game log
        self.gamelog = GameLog(LOG_DIR)
        self.saved_owned: dict | None = None

        # Follow clicks to know which augment you really picked (local, no Claude).
        self.tracker = AugmentTracker()
        self.track_lock = threading.RLock()
        self.armed = False                 # screenshot taken, advice still on its way
        self.click_before = None           # image at the moment you pressed the mouse button
        self.pending_click = None          # click while waiting for advice: (x, y, image)
        self.resolving = False
        self.last_reopen_check = 0.0
        self.pending_chat: tuple[bytes, str] | None = None  # chat after a random augment

        # Reuse item advice as long as your items, augments and the enemies' items don't change.
        self.last_item_key: tuple | None = None
        self.last_item_advice: Advice | None = None

        patch, items = load_aram_items()
        self.item_kinds = load_item_kinds(patch)
        log.info("Data Dragon patch %s, %d ARAM items", patch, len(items))
        self.champions = Champions(patch)
        self.advisor = Advisor(cfg, items, patch, self.champions)

        make_dpi_aware()
        self.overlay = Overlay(cfg)
        self.overlay.set_status("waiting for game")

    # -- UI thread ---------------------------------------------------------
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
            self.cfg.hotkey_augments: lambda: self.request(AUGMENTS),
            self.cfg.hotkey_items: lambda: self.request(ITEMS),
            self.cfg.hotkey_toggle: lambda: self.post(self.overlay.toggle),
        })
        if keys_ok:
            log.info("Hotkeys: %s = rate augments, %s = items, %s = show/hide",
                     self.cfg.hotkey_augments, self.cfg.hotkey_items, self.cfg.hotkey_toggle)
        if start_mouse_watch(self._mouse_down, self._mouse_up, active=self._tracking_active):
            log.info("Augment picks are followed through your clicks")
        threading.Thread(target=self._poll_loop, daemon=True, name="poll").start()
        self.overlay.root.after(100, self._drain_ui)
        self.overlay.root.mainloop()

    # -- reading the game ----------------------------------------------------
    def _poll_loop(self) -> None:
        while True:
            try:
                self._tick()
            except Exception:
                log.exception("Error while reading the game")
            time.sleep(self.cfg.poll_interval_s)

    def _tick(self) -> None:
        now = time.monotonic()
        data = self.live.all_game_data()
        state = game_state.parse(data, self._is_small) if data else None
        if state is None:
            if self.in_game and now - self.last_seen > GAME_GONE_AFTER_S:
                self._end_game()
            return
        key = game_state.game_key(data)
        same_game = key == self.game_key and state.game_time + 5 >= self.last_game_time
        if not same_game:
            self._start_game(data, state, key)
        elif not self.in_game:
            self._resume_game(data, state)  # the API was gone for a moment: same game, keep everything
        self.state = state
        self.last_seen = now
        self.last_game_time = state.game_time
        self.gamelog.update(data, state.game_time)
        self._log_changes(state)

        with self.track_lock:
            if self.tracker.expire(now):
                log.info("Augment choice open for a while without a pick: treated as deferred")
                self.gamelog.event("choice_deferred", reason="open for a long time without a pick")
        if self.was_dead and not state.me.is_dead:
            self.post(self.overlay.root.after, int(self.cfg.collapse_after_respawn_s * 1000),
                      self._collapse_if_alive)
        self.was_dead = state.me.is_dead
        self._save_augments(state)

    def _log_changes(self, state: game_state.GameState) -> None:
        """Level-ups, items and deaths in the game log (to check afterwards, e.g. whether an
        augment screen was missed)."""
        prev, me = self.logged, state.me
        if prev is None or me.level != prev.level:
            self.gamelog.event("level", level=me.level)
        if prev is None or me.items != prev.items:
            self.gamelog.event("items", items=me.items, small=me.small_items,
                               slots=me.slots_used, finished_build=me.build_finished)
        if prev is not None and me.is_dead and not prev.is_dead:
            self.gamelog.event("death", kda=me.kda)
        self.logged = me

    def _is_small(self, raw_item: dict) -> bool:
        return is_small(self.item_kinds, raw_item)

    def _item_key(self, state: game_state.GameState) -> tuple:
        """Item advice depends on your items, your augments and the enemies' items."""
        return (tuple(state.me.items), tuple(self.tracker.owned),
                tuple(tuple(sorted(p.items)) for p in state.enemies))

    def _collapse_if_alive(self) -> None:
        state = self.state
        if (state is not None and not state.me.is_dead and not self.call_lock.locked()
                and not self.tracker.is_open()):
            self.overlay.collapse()

    def _save_augments(self, state: game_state.GameState, force: bool = False) -> None:
        with self.track_lock:
            saved = self.tracker.saved()
        if saved == self.saved_owned and not force:
            return
        if saved != self.saved_owned:
            self.gamelog.event("augments_now", owned=saved["owned"])
        self.saved_owned = saved
        try:
            LOG_DIR.mkdir(exist_ok=True)
            SAVE_PATH.write_text(json.dumps({"game": self.game_key, "folder": self.game_folder,
                                             "started": time.time() - state.game_time,
                                             **saved}), encoding="utf-8")
        except OSError:
            log.exception("Could not save your augments")

    def _resume_game(self, data: dict, state: game_state.GameState) -> None:
        self.in_game = True
        log.info("Game found again: %s as %s (augments kept: %s)", state.game_mode,
                 state.me.champion, self.tracker.owned_text())
        self.gamelog.start(data, state.me.champion, self.game_folder, state.game_time)
        self.gamelog.event("game_found_again", augments=self.tracker.owned)
        self.post(self.overlay.set_title, state.me.champion)
        self.post(self.overlay.set_status, "ready", "ok")

    def _start_game(self, data: dict, state: game_state.GameState, key: list[str]) -> None:
        if self.in_game:
            self.gamelog.event("game_end", reason="another game started")
            self.gamelog.end()
        self.in_game = True
        self.game_key = key
        self.logged = None
        self.last_game_time = state.game_time
        self.was_dead = False
        self.advisor.reset()
        self.last_item_key, self.last_item_advice = None, None
        with self.track_lock:
            self.tracker.reset()
            saved = load_saved_augments(SAVE_PATH, key, time.time() - state.game_time)
            if saved:
                self.tracker.restore(saved)
            self.saved_owned = self.tracker.saved()
            self.armed = False
            self.pending_click = None
            self.pending_chat = None
        self.game_folder = self.gamelog.start(data, state.me.champion,
                                              saved.get("folder") if saved else None,
                                              state.game_time)
        self._save_augments(state, force=True)
        self.gamelog.event("game_start" if not saved else "coach_restarted",
                           champion=state.me.champion, mode=state.game_mode,
                           allies=[p.champion for p in state.allies],
                           enemies=[p.champion for p in state.enemies],
                           augments=self.tracker.owned, model=self.cfg.claude_model,
                           effort=self.cfg.effort)
        log.info("Game started: %s as %s", state.game_mode, state.me.champion)
        self.post(self.overlay.clear)
        self.post(self.overlay.set_title, state.me.champion)
        if saved and self.tracker.owned:
            log.info("Same game as before the restart: augments restored (%s)", self.tracker.owned_text())
            n = len(self.tracker.owned)
            self.post(self.overlay.set_status, f"ready · {n} augment{'s' if n > 1 else ''} restored", "ok")
        else:
            self.post(self.overlay.set_status, "ready", "ok")
        champs = [state.me.champion, *[p.champion for p in state.allies + state.enemies]]
        threading.Thread(target=self.champions.prefetch, args=(champs,), daemon=True).start()
        # The raw data is in the game log (start.json): see whether Riot ever adds augments.
        fields = game_state.find_augment_fields(data)
        if fields:
            log.info("Augment fields found in the API: %s", fields[:10])

    def _end_game(self) -> None:
        state = self.state
        self.in_game = False
        self.state = None
        log.info("Game over")
        if state is not None:
            me = state.me
            self.gamelog.event("game_end", kda=me.kda, level=me.level, items=me.items,
                               augments=self.tracker.owned)
        self.gamelog.end()
        self.post(self.overlay.clear)
        self.post(self.overlay.set_title, None)
        self.post(self.overlay.set_status, "waiting for game")

    # -- advice (only on a hotkey) --------------------------------------------
    def request(self, kind: str) -> None:
        state = self.state
        if state is None:
            self.post(self.overlay.set_status, "no game found", "error")
            return
        self.gamelog.event("hotkey", request=kind)
        if kind == ITEMS and self.last_item_advice and self._item_key(state) == self.last_item_key:
            log.info("Items unchanged since the last advice: showing it again")
            self.gamelog.event("advice_reused", request=kind)
            self.post(self.overlay.show_advice, self.last_item_advice)
            self.post(self.overlay.set_status, "unchanged", "ok")
            return
        if not self.call_lock.acquire(blocking=False):
            log.info("Still busy with the previous request")
            self.gamelog.event("still_busy", request=kind)
            self.post(self.overlay.set_status, "still thinking…", "busy")
            return
        self.post(self.overlay.set_status, "thinking…", "busy")
        self.worker.submit(self._advise, state, kind)

    def _advise(self, state, kind: str) -> None:
        started = time.monotonic()
        shot, screenshot = None, ""
        try:
            jpeg = None
            if kind == AUGMENTS:
                shot = capture.grab_center(self.cfg.monitor)
                with self.track_lock:
                    self.armed, self.pending_click = True, None
                jpeg = shot.jpeg()
                screenshot = self.gamelog.image("shot", jpeg) if self.cfg.save_screenshots else ""
            with self.track_lock:
                r = self.tracker.round
                rerolled = sorted(r.rerolled) if r is not None and jpeg else []
                chat, self.pending_chat = self.pending_chat, None
            # Fresh state right before the request (items/gold may have changed).
            advice: Advice = self.advisor.advise(self.state or state, jpeg,
                                                 self.tracker.owned_for_advice(), rerolled, chat)
        except AdviceError as e:
            log.warning("Advice failed: %s", e)
            self.gamelog.event("advice_failed", request=kind, error=str(e),
                               question=self.advisor.last_request)
            self._advice_failed(str(e))
            return
        except Exception:
            log.exception("Unexpected error while asking for advice")
            self.gamelog.event("advice_failed", request=kind, error="unexpected error, see log")
            self._advice_failed("error, see log")
            return
        finally:
            self.call_lock.release()

        took = time.monotonic() - started
        u = self.advisor.last_usage
        log.info("Advice (%s) in %.1fs: cards=%s augments=%s items=%s | tokens in=%s cache=%s out=%s",
                 kind, took, advice.cards_visible,
                 [(p.name, round(p.x, 2), p.rating) + (("random",) if p.random_augment else ())
                  for p in advice.augments],
                 [(p.name, "sell " + p.sell) if p.sell else p.name for p in advice.items],
                 u.get("input_tokens"), u.get("cache_read_input_tokens"), u.get("output_tokens"))
        self.gamelog.event("advice", request=kind, seconds=round(took, 1), screenshot=screenshot,
                           rerolled=rerolled, with_chat=bool(chat),
                           question=self.advisor.last_request, answer=self.advisor.last_answer,
                           tokens=u)
        gained = self._apply_gained(chat[1], advice.gained_augment.strip()) if chat else ""
        prefix = f"✓ {gained} · " if gained else ""

        if kind == ITEMS:
            self.last_item_key = self._item_key(self.state or state)
            self.last_item_advice = advice
            self.post(self.overlay.show_advice, advice)
            self.post(self.overlay.set_status, f"{prefix}{took:.0f}s", "ok")
            return

        if not advice.cards_visible or not advice.augments:
            with self.track_lock:
                self.armed = False
            self.post(self.overlay.set_status, f"{prefix}no augment cards on screen", "error")
            return
        names = [p.name for p in advice.augments]
        # Rating the same screen again (after a reroll, or the hidden screen you reopened)
        # is not a new choice screen.
        same_screen = self.tracker.is_open() or (self.tracker.is_hidden() and self.tracker.same_cards(names))
        outcome = self._open_round(state.me.level, advice, shot, same_screen)
        if outcome in (PICKED, HIDDEN):
            if outcome == PICKED:
                threading.Thread(target=self._after_pick, daemon=True).start()
            return  # you already chose while Claude was thinking
        self.post(self.overlay.show_advice, advice)
        if outcome == REROLL:
            self.post(self.overlay.set_status,
                      f"card rerolled · {self.cfg.hotkey_augments} to rate again", "busy")
        else:
            self.post(self.overlay.set_status, f"{prefix}{took:.0f}s", "ok")

    def _advice_failed(self, message: str) -> None:
        with self.track_lock:
            self.armed = False
        self.post(self.overlay.set_status, message, "error")

    # -- following your augment pick -----------------------------------------
    def _open_round(self, level: int, advice: Advice, shot: capture.Shot,
                    same_screen: bool) -> str | None:
        """Start following this choice screen. Also checks whether you already picked,
        rerolled or hid it while Claude was thinking."""
        cards = [Card(p.name, p.x, p.random_augment, p.effect, p.left, p.right)
                 for p in advice.augments]
        with self.track_lock:
            self.armed = False
            r = self.tracker.round
            if r is not None and not same_screen:
                # Previous screen (open or hidden) without a recognized pick: note it as unknown.
                self.tracker.record_unknown_pick()
                log.info("Previous augment pick not recognized, noted as unknown")
                self.gamelog.event("pick_unknown", reason="new choice screen, previous pick not seen")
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
            log.info("Check after thinking: change per card %s -> %s",
                     self.tracker.last_changes, result or "screen unchanged")
            self.gamelog.event("choice_screen", cards=[
                {"name": c.name, "x": c.x, "left": c.left, "right": c.right}
                for c in self.tracker.round.cards],
                top=self.tracker.round.top, bottom=self.tracker.round.bottom,
                click_while_thinking=list(click[:2]) if click else None, card_clicked=idx,
                changes=self.tracker.last_changes, result=result)
        if result == PICKED and not self._still_gone():
            result, card = None, None
        with self.track_lock:
            if not self.tracker.is_open():
                return None
            if result == PICKED:
                self._announce_pick(self.tracker.record_pick(card))
            elif result == HIDDEN:
                self._announce_hidden()
            elif result == REROLL:
                self.tracker.round.rerolled.add(card)
        return result

    def _tracking_active(self) -> bool:
        return self.armed or self.tracker.round is not None

    def _mouse_down(self, x: int, y: int) -> None:
        self.click_before = None
        hidden = self.tracker.is_hidden()
        if hidden and (self.resolving or time.monotonic() - self.last_reopen_check < 1.0):
            return  # don't grab an image on every click while the choice is hidden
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
                    # The cards were already open again when you clicked (reopening not seen):
                    # this click is a pick, a reroll or hiding it again.
                    self.tracker.reopen()
                    log.info("Click on reopened augment choice %s", self.tracker.last_changes)
                    self.gamelog.event("choice_reopened", changes=self.tracker.last_changes)
                    self.resolving = True
                    target, args = self._resolve_click, (self._card_clicked(x, y), before)
                else:
                    self.resolving = True
                    target, args = self._check_reopened, ()
            elif self.tracker.is_open():
                self.resolving = True
                target, args = self._resolve_click, (self._card_clicked(x, y), before)
            else:
                return
        threading.Thread(target=target, args=args, daemon=True).start()

    def _card_clicked(self, x: int, y: int) -> int | None:
        idx = self.tracker.card_at(x, y)
        self.gamelog.event("click", x=x, y=y, card=idx,
                           name=self.tracker.round.cards[idx].name if idx is not None else None)
        log.info("Click at %d,%d: %s", x, y,
                 f"inside card {idx + 1} ({self.tracker.round.cards[idx].name})" if idx is not None
                 else "not on a card")
        return idx

    def _resolve_click(self, idx: int | None, before) -> None:
        try:
            result, card = None, None
            for delay in (0.8, 0.9, 1.2):  # animations (e.g. a card flipping): look up to 3 times
                time.sleep(delay)
                after = capture.grab_center(self.cfg.monitor).thumb()
                with self.track_lock:
                    if not self.tracker.is_open():
                        return
                    result, card = self.tracker.classify(before, after, idx)
                    log.info("Click %s: change per card %s -> %s",
                             f"on card {idx + 1}" if idx is not None else "next to the cards",
                             self.tracker.last_changes, result or "nothing")
                    self.gamelog.event("click_result", card=idx, after_s=delay,
                                       changes=self.tracker.last_changes, result=result)
                if result:
                    break
            if result == PICKED and not self._still_gone():
                result = None
            if result == PICKED:
                with self.track_lock:
                    name = self.tracker.record_pick(card)
                self._announce_pick(name)
                self._after_pick()
            elif result == HIDDEN:
                with self.track_lock:
                    self._announce_hidden()
            elif result == REROLL:
                with self.track_lock:
                    if self.tracker.round is not None:
                        self.tracker.round.rerolled.add(card)
                log.info("Card %d rerolled", card + 1)
                self.gamelog.event("reroll", card=card)
                self.post(self.overlay.set_status,
                          f"card {card + 1} rerolled · {self.cfg.hotkey_augments} to rate again", "busy")
        except Exception:
            log.exception("Error while recognizing your click")
        finally:
            self.resolving = False

    def _still_gone(self) -> bool:
        """A pick only counts if the cards stay gone (not a passing animation or effect)."""
        time.sleep(1.0)
        now = capture.grab_center(self.cfg.monitor).thumb()
        with self.track_lock:
            gone = self.tracker.cards_gone(now)
            log.info("Pick check 1s later: change per card %s -> %s", self.tracker.last_changes,
                     "cards gone, pick confirmed" if gone else "cards still there, no pick")
            self.gamelog.event("pick_check", changes=self.tracker.last_changes, confirmed=gone)
        return gone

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
                        log.info("Deferred augment choice reopened %s", self.tracker.last_changes)
                        self.gamelog.event("choice_reopened", changes=self.tracker.last_changes)
                        if advice is not None:
                            self.post(self.overlay.show_advice, advice)
                        self.post(self.overlay.set_status, "choice open again", "ok")
                        return
        except Exception:
            log.exception("Error while checking the choice screen")
        finally:
            self.resolving = False

    def _after_pick(self) -> None:
        """After a random augment (e.g. a roll into a random Prismatic) the game reports in the
        chat what you got: grab the chat now and send it along with your next request."""
        with self.track_lock:
            random_pick = self.tracker.last_pick_random and bool(self.tracker.owned)
            self.tracker.last_pick_random = False
            card = self.tracker.owned[-1] if random_pick else ""
        if not random_pick:
            return
        time.sleep(1.5)
        try:
            jpeg = capture.grab_chat(self.cfg.monitor)
            name = self.gamelog.image("chat", jpeg) if self.cfg.save_screenshots else ""
            with self.track_lock:
                self.pending_chat = (jpeg, card)
            log.info("Random augment picked (%s): chat saved for the next request", card)
            self.gamelog.event("chat_saved", card=card, screenshot=name)
        except Exception:
            log.exception("Chat screenshot failed")

    def _apply_gained(self, card: str, gained: str) -> str:
        """Replace the random augment with what the chat reports. Returns that name."""
        if not gained or gained.lower() == card.lower():
            log.info("Could not find in the chat which augment %s gave", card)
            return ""
        with self.track_lock:
            self.tracker.replace_last(card, f"{gained} (via {card})")
        log.info("Got %s via %s (all: %s)", gained, card, self.tracker.owned_text())
        self.gamelog.event("random_augment_result", card=card, gained=gained)
        return gained

    def _announce_pick(self, name: str | None) -> None:
        log.info("Augment picked: %s (all: %s)", name or "unknown", self.tracker.owned_text())
        self.gamelog.event("pick", name=name, augments=self.tracker.owned)
        self.post(self.overlay.set_status,
                  f"✓ {name or 'picked'} · {self.cfg.hotkey_items} for items", "ok")

    def _announce_hidden(self) -> None:
        self.tracker.hide()
        log.info("Augment choice deferred (screen hidden)")
        self.gamelog.event("choice_deferred", reason="screen hidden")
        self.post(self.overlay.set_status, "choice deferred", "muted")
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
        # The game gets priority over the coach (CPU time).
        import ctypes
        BELOW_NORMAL_PRIORITY_CLASS = 0x4000
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(),
                                                BELOW_NORMAL_PRIORITY_CLASS)
    cfg = load_config()
    check_bindings({"augments": cfg.hotkey_augments, "items": cfg.hotkey_items,
                    "show/hide": cfg.hotkey_toggle})
    if cfg.dry_run:
        log.info("DRY RUN: no Claude calls, fake advice")
    App(cfg).run()
