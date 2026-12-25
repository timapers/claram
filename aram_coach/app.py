"""Main program: reads the game, asks for advice when you press a hotkey, shows it in the overlay.

F7 rates the augment cards on screen, F8 gives the next items. On its own the coach only asks
Claude once per game: the game plan on the loading screen.
Everything else (reading the game, following your augment clicks) runs locally.
"""
from __future__ import annotations

import json
import logging
import queue
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from . import capture, game_state, wiki
from .advisor import Advice, Advisor, AdviceError, ChatShot, allies_named
from .augment_tracker import HIDDEN, MAYBE, PICKED, PROBABLE, REROLL, AugmentTracker, Card
from .champions import Champions
from .config import ROOT, Config, load_config
from .gamelog import GameLog
from .hotkeys import check_bindings, start_hotkeys, start_mouse_watch
from .items import is_small, load_aram_items, load_item_crit, load_item_kinds
from .live_client import LiveClient
from .overlay import Overlay, make_dpi_aware

LOG_DIR = ROOT / "logs"
SAVE_PATH = LOG_DIR / "current_game.json"   # your augments, kept across a restart of the coach
GAME_GONE_AFTER_S = 5.0
AUGMENTS, ITEMS, PLAN = "augments", "items", "plan"
PLAN_BEFORE_S = 60.0   # game plan only when the coach sees the game this early (loading screen)
LONG_DEATH_S = 20.0    # dead for at least this long: Claude may think longer
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
CHECKS_WAIT_S = 1.5    # F7 waits this long at most for click checks still running (a reroll)
# F7 again on the screen Claude just rated: every card column changed less than this -> show
# that advice again (a reroll changes a card by 0.07 or more, an untouched card gives 0.00).
SAME_SCREEN_MAX = 0.03
log = logging.getLogger("aram_coach")


def load_saved_augments(path, key: list[str], started: float) -> dict | None:
    """Augments saved earlier in this same game (the coach was restarted mid-game).

    Same game = same players, and it started at the same moment (with some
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
        # Two: F7 may run next to the game plan (the only request without a hotkey).
        self.worker = ThreadPoolExecutor(max_workers=2)
        self.call_lock = threading.Lock()
        self.running_auto = False          # the request holding call_lock is the game plan
        self.side_busy = False             # an F7 runs next to the game plan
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
        self.pending_clicks: list = []     # clicks while waiting for advice: (x, y, image)
        self.checking_reopen = False       # checking whether a hidden choice screen is open again
        self.last_reopen_check = 0.0
        self.pending_chat: ChatShot | None = None  # chat after a random or probable pick
        self.queued: str | None = None     # hotkey pressed while busy: run it right after
        self.checks = 0                    # click checks still running
        self.checks_done = threading.Condition(self.track_lock)
        self.bought: dict[str, float] = {}  # finished item -> game time it was bought
        self.reminder_text: str | None = None  # 'augment not picked yet' line on the overlay

        # Reuse item advice as long as your items, augments and the enemies' items don't change.
        self.last_item_key: tuple | None = None
        self.last_item_advice: Advice | None = None
        self.held_plan: Advice | None = None  # game plan that came during an augment choice

        patch, items = load_aram_items()
        self.item_kinds = load_item_kinds(patch)
        log.info("Data Dragon patch %s, %d ARAM items", patch, len(items))
        self.champions = Champions(patch)
        augments = wiki.mayhem_augments(patch)
        log.info("%d augments with exact values from the LoL wiki", len(augments))
        limits = wiki.item_limits(patch)
        log.info("%d item limit groups (one item per group, e.g. Fatality)", len(limits))
        self.advisor = Advisor(cfg, items, patch, self.champions, augments, load_item_crit(patch),
                               limits)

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
            expired = self.tracker.expire(now)
            if isinstance(expired, str):
                log.info("Probable pick never confirmed nor undone: noted as %s", expired)
                self.gamelog.event("pick", name=expired, augments=self.tracker.owned, via="timeout")
            elif expired:
                log.info("Augment choice open for a while without a pick: treated as deferred")
                self.gamelog.event("choice_deferred", reason="open for a long time without a pick")
            reminder = self.tracker.reminder()
        self._show_reminder(reminder)
        if self.was_dead and not state.me.is_dead:
            self.post(self.overlay.root.after, int(self.cfg.collapse_after_respawn_s * 1000),
                      self._collapse_if_alive)
        self.was_dead = state.me.is_dead
        self._save_augments(state)

    def _show_reminder(self, text: str | None) -> None:
        """Keep the 'augment not picked yet' line on the overlay in step with the tracker
        (checked every second; only redrawn when it changes)."""
        if text == self.reminder_text:
            return
        self.reminder_text = text
        if self.in_game:
            self.gamelog.event("reminder", text=text or "")
        self.post(self.overlay.set_reminder, text)

    def _log_changes(self, state: game_state.GameState) -> None:
        """Level-ups, items and deaths in the game log (to check afterwards, e.g. whether an
        augment screen was missed)."""
        prev, me = self.logged, state.me
        if prev is None or me.level != prev.level:
            self.gamelog.event("level", level=me.level)
        if prev is None or me.items != prev.items:
            self.gamelog.event("items", items=me.items, small=me.small_items,
                               slots=me.slots_used, finished_build=me.build_finished)
            if prev is not None:  # what you just bought (against advice that flips)
                for name in set(me.items) - set(prev.items) - set(me.small_items):
                    self.bought[name] = state.game_time
        if prev is not None and me.is_dead and not prev.is_dead:
            self.gamelog.event("death", kda=me.kda)
        self.logged = me

    def _is_small(self, raw_item: dict) -> bool:
        return is_small(self.item_kinds, raw_item)

    def _item_key(self, state: game_state.GameState) -> tuple:
        """Item advice depends on your items, your augments and the enemies' items (not on
        the slots they are in: moving an item in the inventory changes nothing)."""
        return (tuple(sorted(state.me.items)), tuple(self.tracker.owned),
                tuple(tuple(sorted(p.items)) for p in state.enemies))

    def _collapse_if_alive(self) -> None:
        state = self.state
        if (state is not None and not state.me.is_dead and not self.call_lock.locked()
                and not self.tracker.is_open()):
            self.overlay.collapse()

    def _save_augments(self, state: game_state.GameState, force: bool = False) -> None:
        with self.track_lock:
            saved = {**self.tracker.saved(), "strong": list(self.advisor.strong)}
        if saved == self.saved_owned and not force:
            return
        if saved["owned"] != (self.saved_owned or {}).get("owned"):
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
        self.state = state  # already now: the game plan below must not see the previous game
        self.logged = None
        self.last_game_time = state.game_time
        self.was_dead = False
        self.advisor.reset()
        self.last_item_key, self.last_item_advice = None, None
        self.held_plan = None
        self.bought = {}
        self.queued = None
        with self.track_lock:
            self.tracker.reset()
            saved = load_saved_augments(SAVE_PATH, key, time.time() - state.game_time)
            if saved:
                self.tracker.restore(saved)
                self.advisor.set_strong(saved.get("strong") or [])
            self.saved_owned = {**self.tracker.saved(), "strong": list(self.advisor.strong)}
            self.armed = False
            self.pending_clicks = []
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
        if self.cfg.game_plan and not saved and state.game_time < PLAN_BEFORE_S:
            self._start_plan(state)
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
        self._show_reminder(None)
        self.post(self.overlay.clear)
        self.post(self.overlay.set_title, None)
        self.post(self.overlay.set_status, "waiting for game")

    # -- game plan (once, on the loading screen) --------------------------------
    def _start_plan(self, state: game_state.GameState) -> None:
        """Skill order and strong augments while the game loads. The same fixed instructions,
        augment list and kits go along as with F7, so Claude caches them now and the first
        augment rating at level 3 doesn't have to wait for that."""
        if not self.call_lock.acquire(blocking=False):
            return
        self.running_auto = True
        log.info("Loading screen: asking for the game plan")
        self.gamelog.event("hotkey", request=PLAN, automatic=True)
        self.post(self.overlay.set_status, "game plan…", "busy")
        self.worker.submit(self._advise, state, PLAN, True)

    # -- advice (only on a hotkey) --------------------------------------------
    def request(self, kind: str) -> None:
        state = self.state
        if state is None:
            self.post(self.overlay.set_status, "no game found", "error")
            return
        self.gamelog.event("hotkey", request=kind)
        if kind == ITEMS and self.held_plan:
            # The skill order that waited: shown now, the items follow below it.
            self.post(self.overlay.show_advice, self.held_plan)
        if kind == ITEMS and self.last_item_advice and self._item_key(state) == self.last_item_key:
            log.info("Items unchanged since the last advice: showing it again")
            self.gamelog.event("advice_reused", request=kind)
            self.post(self.overlay.show_advice, self.last_item_advice)
            self.post(self.overlay.set_status, "unchanged", "ok")
            return
        if kind == AUGMENTS and not self.call_lock.locked():
            same = self._same_cards_as_rated()
            if same is not None:
                log.info("Augment cards unchanged since the last rating: showing it again")
                self.gamelog.event("advice_reused", request=kind)
                self.post(self.overlay.show_advice, same)
                self.post(self.overlay.set_status, "unchanged", "ok")
                return
        if self.side_busy or not self.call_lock.acquire(blocking=False):
            if kind == AUGMENTS and self.running_auto and not self.side_busy:
                # The game plan must not hold up an augment choice.
                self.side_busy = True
                log.info("F7 while the game plan is on its way: asking next to it")
                self.gamelog.event("next_to_automatic", request=kind)
                self.post(self.overlay.set_status, "thinking…", "busy")
                self.worker.submit(self._advise, state, kind, False, False)
                return
            # Not dropped: e.g. F7 again right after a reroll must rate the new card.
            self.queued = kind
            log.info("Still busy with the previous request: %s queued", kind)
            self.gamelog.event("still_busy", request=kind, queued=True)
            self.post(self.overlay.set_status, "still thinking… (queued)", "busy")
            return
        self.post(self.overlay.set_status, "thinking…", "busy")
        self.worker.submit(self._advise, state, kind)

    def _effort(self, state: game_state.GameState, kind: str) -> str:
        """How long Claude may think: longer when you have the time (the first augment choice,
        or dead for a while), else the normal, fast setting. Never less than that setting."""
        with self.track_lock:
            first = kind == AUGMENTS and not self.tracker.owned and state.me.level < 7
        waiting = kind != PLAN and state.me.is_dead and state.me.respawn_timer >= LONG_DEATH_S
        normal, longer = self.cfg.effort, self.cfg.effort_dead
        if not (first or waiting) or normal not in EFFORTS or longer not in EFFORTS:
            return normal
        return max(normal, longer, key=EFFORTS.index)

    def _after_shopping(self, asked: game_state.GameState, advice: Advice) -> Advice:
        """You shop while Claude thinks (the logs: Nashor's bought, then "finish now: Nashor's"
        shown and shown again on F8). Leave out what you bought meanwhile; F8 asks again for
        the items as they are now (Claude is only asked when you press a key)."""
        now = self.state
        if now is None:
            return advice
        bought = Counter(now.me.items) - Counter(asked.me.items)
        if Counter(now.me.items) == Counter(asked.me.items):
            return advice
        log.info("Items changed while Claude thought (bought %s): advice is stale", list(bought))
        self.gamelog.event("bought_while_thinking", bought=list(bought), items=now.me.items)
        if not bought:
            return advice
        keep = [p for p in advice.items if p.sell or p.name not in bought]
        return advice.model_copy(update={"items": keep})

    def _same_cards_as_rated(self) -> Advice | None:
        """The advice of the open choice screen if nothing changed since Claude read it: no
        reroll seen, no click still being checked, and the cards look exactly the same.
        None otherwise (then F7 asks Claude again)."""
        with self.track_lock:
            r = self.tracker.round
            if (not self.tracker.is_open() or r is None or r.advice is None or r.changed
                    or self.checks or self.armed):
                return None
            reference = r.reference
        try:
            now = capture.grab_center(self.cfg.monitor).thumb()
        except Exception:
            return None
        with self.track_lock:
            if self.tracker.round is not r or r.changed:
                return None
            changes = self.tracker.column_changes(reference, now)
        log.info("F7 on a rated screen: change per card %s", [round(c, 2) for c in changes])
        return r.advice if max(changes) < SAME_SCREEN_MAX else None

    def _run_queued(self) -> None:
        kind, self.queued = self.queued, None
        if kind and self.state is not None:
            log.info("Running the queued %s request", kind)
            self.request(kind)

    def _wait_for_checks(self) -> None:
        """A reroll (or pick) clicked just before F7 or F8 is still being checked: wait for it,
        so the screenshot shows the new card and the question knows the reroll or the pick."""
        with self.checks_done:
            self.checks_done.wait_for(lambda: self.checks == 0, timeout=CHECKS_WAIT_S)

    def _advise(self, state, kind: str, auto: bool = False, locked: bool = True) -> None:
        """auto: the game plan (asked without a hotkey). locked: holds call_lock; an F7 next
        to the game plan doesn't."""
        try:
            self._advise_now(state, kind, auto, locked)
        finally:
            if self.queued:
                threading.Thread(target=self._run_queued, daemon=True).start()

    def _advise_now(self, state, kind: str, auto: bool = False, locked: bool = True) -> None:
        started = time.monotonic()
        strong_before = list(self.advisor.strong)
        shot, screenshot, shot_at = None, "", 0.0
        try:
            jpeg = None
            # Also for F8: Ezreal game, F8 half a second after clicking Recursion asked
            # with "none yet", as the click was still being checked.
            self._wait_for_checks()
            if kind == AUGMENTS:
                shot_at = time.monotonic()
                shot = capture.grab_center(self.cfg.monitor)
                with self.track_lock:
                    self.armed, self.pending_clicks = True, []
                jpeg = shot.jpeg()
                screenshot = self.gamelog.image("shot", jpeg) if self.cfg.save_screenshots else ""
            with self.track_lock:
                # Only an open screen is surely the one on the screenshot: a hidden one may be
                # another screen (e.g. Stat Anvils) and its rerolls don't apply.
                r = self.tracker.round
                rerolled = sorted(r.rerolled) if self.tracker.is_open() and jpeg else []
                # Rating this screen again (after a reroll): the cards still there keep theirs.
                earlier = ({p.name: (p.rating, p.reason) for p in r.advice.augments}
                           if self.tracker.is_open() and jpeg and r.advice is not None else {})
                chat, self.pending_chat = self.pending_chat, None
            # Fresh state right before the request (items/gold may have changed).
            asked = self.state or state
            effort = self._effort(asked, kind)
            advice: Advice = self.advisor.advise(asked, jpeg,
                                                 self.tracker.owned_for_advice(), rerolled, chat,
                                                 plan=kind == PLAN, bought=dict(self.bought),
                                                 earlier=earlier, effort=effort)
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
            if locked:
                self.running_auto = False
                self.call_lock.release()
            else:
                self.side_busy = False

        took = time.monotonic() - started
        u = self.advisor.last_usage
        log.info("Advice (%s, %s) in %.1fs: cards=%s augments=%s items=%s | tokens in=%s cache=%s out=%s",
                 kind, effort, took, advice.cards_visible,
                 [(p.name, round(p.x, 2), p.rating) + (("random",) if p.random_augment else ())
                  for p in advice.augments],
                 [(p.name, "sell " + p.sell) if p.sell else p.name for p in advice.items],
                 u.get("input_tokens"), u.get("cache_read_input_tokens"), u.get("output_tokens"))
        self.gamelog.event("advice", request=kind, seconds=round(took, 1), effort=effort,
                           screenshot=screenshot,
                           rerolled=rerolled, with_chat=bool(chat),
                           question=self.advisor.last_request, answer=self.advisor.last_answer,
                           tokens=u,
                           **({"rejected": self.advisor.last_rejected}
                              if self.advisor.last_rejected else {}))
        named = allies_named(advice, asked)
        if named:
            log.warning("Advice names an ally in its reasons: %s", named)
            self.gamelog.event("ally_named", reasons=named)
        if self.advisor.strong != strong_before:
            # Asked once per game: what a reroll or a later screen can bring.
            self.gamelog.event("augment_pool", strong=self.advisor.strong)
            self._save_augments(self.state or state, force=True)
        gained = self._apply_chat(chat, advice.gained_augments) if chat else ""
        prefix = f"✓ {gained} · " if gained else ""

        if kind == PLAN:
            with self.track_lock:
                rating = self.side_busy or self.armed or self.tracker.is_open()
            if auto and rating:
                # The augment ratings stay on screen: the skill order comes with the next F8.
                self.held_plan = advice
                log.info("Game plan ready, kept for F8 (augment choice on screen)")
                if not self.side_busy:
                    self.post(self.overlay.set_status, f"plan ready · {self.cfg.hotkey_items}", "ok")
                return
            self.post(self.overlay.show_advice, advice)
            self.post(self.overlay.set_status, f"game plan · {took:.0f}s", "ok")
            return

        if kind == ITEMS:
            if self.held_plan:
                advice.skill_order, self.held_plan = self.held_plan.skill_order, None
            # F8 shows this advice again as long as your items haven't changed: the items
            # Claude was asked about, not those of now (bought while it thought = stale advice).
            self.last_item_key = self._item_key(asked)
            self.last_item_advice = advice
            self.post(self.overlay.show_advice, self._after_shopping(asked, advice))
            self.post(self.overlay.set_status, f"{prefix}{took:.0f}s", "ok")
            return

        if not advice.cards_visible or not advice.augments:
            with self.track_lock:
                self.armed = False
            self.post(self.overlay.set_status, f"{prefix}no augment cards on screen", "error")
            return
        if advice.stat_anvils:
            # Not an augment screen: rate it, but leave the augment choice (if any) alone.
            with self.track_lock:
                self.armed, self.pending_clicks = False, []
            log.info("Stat Anvil cards: rated, not followed as an augment choice")
            self.gamelog.event("stat_anvils", cards=[p.name for p in advice.augments])
            self.post(self.overlay.show_advice, advice)
            self.post(self.overlay.set_status, f"{prefix}stat anvil · {took:.0f}s", "ok")
            return
        with self.track_lock:
            gone = self.tracker.round is None and self.tracker.picked_at > shot_at
            if gone:
                self.armed, self.pending_clicks = False, []
        if gone:
            # From a real game: F7 twice, then Big Shot picked; the second rating came after
            # the pick, followed the closed screen again and took a click on the map for a
            # pick of Symphony of War. This screenshot is of a screen you already picked from.
            log.info("Rating of a screen picked from while Claude thought: not followed again")
            self.gamelog.event("rated_after_pick", cards=[p.name for p in advice.augments])
            self.post(self.overlay.set_status, f"✓ {self.tracker.owned[-1]} (already picked)", "ok")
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
                # Previous screen (open or hidden) without a recognized pick: the card that was
                # probably picked, else unknown.
                name = self.tracker.close_unresolved()
                log.info("Previous augment pick not recognized, noted as %s", name)
                self.gamelog.event("pick_unknown", reason="new choice screen, previous pick not seen",
                                   noted_as=name)
            rerolled = set(r.rerolled) if r is not None and same_screen else set()
            if r is not None and same_screen:
                level = r.level
            self.tracker.open_round(level, cards, shot, advice.cards_top, advice.cards_bottom, advice,
                                    empower=advice.empower)
            if self.tracker.round is not None:
                # What the screenshot shows (greyed-out reroll buttons) plus what we saw happen.
                by_x = sorted(advice.augments, key=lambda p: p.x)
                seen_used = {i for i, p in enumerate(by_x) if p.reroll_used}
                self.tracker.round.rerolled = rerolled | seen_used
            clicks, self.pending_clicks = self.pending_clicks, []
        now = capture.grab_center(self.cfg.monitor).thumb()
        result, card, checked = None, None, []
        with self.track_lock:
            if not self.tracker.is_open():
                return None
            # Every click made while Claude was thinking, in order (e.g. two quick rerolls).
            for x, y, _ in clicks:
                button = self.tracker.reroll_button_at(x, y)
                idx = None if button is not None else self.tracker.card_at(x, y)
                if button is not None:
                    if self.tracker.classify_reroll(button, None, now):
                        self.tracker.note_reroll(button, now)
                        result, card = REROLL, button
                    checked.append({"click": [x, y], "reroll_button": button,
                                    "changes": self.tracker.last_changes,
                                    "rerolled": button in self.tracker.round.rerolled})
                    continue
                res, c = self.tracker.classify(None, now, idx,
                                               self.tracker.near_reroll_buttons(x, y))
                checked.append({"click": [x, y], "card": idx, "changes": self.tracker.last_changes,
                                "result": res})
                if res == MAYBE:
                    self.tracker.mark_maybe(c)
                    result, card = MAYBE, c
                    continue
                if res in (PICKED, HIDDEN, PROBABLE):
                    result, card = res, c
                    break
                if res == REROLL:
                    self.tracker.note_reroll(c, now)
                    result, card = res, c
            if not clicks:
                result, card = self.tracker.classify(None, now, None)
                checked.append({"click": None, "changes": self.tracker.last_changes, "result": result})
            log.info("Check after thinking: %s -> %s", checked, result or "screen unchanged")
            self.gamelog.event("choice_screen", cards=[
                {"name": c.name, "x": c.x, "left": c.left, "right": c.right}
                for c in self.tracker.round.cards],
                top=self.tracker.round.top, bottom=self.tracker.round.bottom,
                clicks_while_thinking=checked, result=result,
                rerolled=sorted(self.tracker.round.rerolled), empower=advice.empower)
            if result == PICKED:
                self._announce_pick(self.tracker.record_pick(card))
            elif result == PROBABLE:
                self._announce_pick(self.tracker.record_probable())
                result = PICKED
            elif result == HIDDEN:
                self._announce_hidden()
            elif result == REROLL and not clicks:
                self.tracker.note_reroll(card, now)
            maybe_name = self.tracker.round.cards[card].name if result == MAYBE else ""
        if maybe_name:
            log.info("Card %d (%s) probably picked while thinking: confirming through the chat",
                     card + 1, maybe_name)
            self.gamelog.event("pick_probable", card=card, name=maybe_name)
            threading.Thread(target=self._grab_chat, args=(maybe_name, False), daemon=True).start()
        return result

    def _tracking_active(self) -> bool:
        return self.armed or self.tracker.round is not None

    def _mouse_down(self, x: int, y: int) -> None:
        self.click_before = None
        hidden = self.tracker.is_hidden()
        if hidden and (self.checking_reopen or time.monotonic() - self.last_reopen_check < 1.0):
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
                self.pending_clicks.append((x, y, before))  # all of them, checked after thinking
                return
            if self.tracker.is_hidden():
                if before is None or self.checking_reopen:
                    return
                self.last_reopen_check = time.monotonic()
                if self.tracker.looks_open_again(before):
                    # The cards were already open again when you clicked (reopening not seen):
                    # this click is a pick, a reroll or hiding it again.
                    self.tracker.reopen()
                    log.info("Click on reopened augment choice %s", self.tracker.last_changes)
                    self.gamelog.event("choice_reopened", changes=self.tracker.last_changes)
                    target, args = self._click_target(x, y, before)
                else:
                    self.checking_reopen = True
                    target, args = self._check_reopened, ()
            elif self.tracker.is_open():
                # Every click gets its own check, also while an earlier one is still being
                # checked (quick rerolls right after each other, or a pick right after a reroll).
                target, args = self._click_target(x, y, before)
            else:
                return
            self.checks += 1
        threading.Thread(target=self._counted, args=(target, args), daemon=True).start()

    def _counted(self, target, args) -> None:
        """Runs a click check; F7 waits until no check is running anymore."""
        try:
            target(*args)
        finally:
            with self.checks_done:
                self.checks -= 1
                self.checks_done.notify_all()

    def _click_target(self, x: int, y: int, before):
        """The check for this click: a reroll button, or a card / somewhere else."""
        button = self.tracker.reroll_button_at(x, y)
        if button is not None:
            self.gamelog.event("click", x=x, y=y, card=None, reroll_button=button,
                               name=self.tracker.round.cards[button].name)
            log.info("Click at %d,%d: reroll button of card %d", x, y, button + 1)
            return self._resolve_reroll, (button, before)
        return self._resolve_click, (self._card_clicked(x, y, before), before,
                                     self.tracker.near_reroll_buttons(x, y))

    def _card_clicked(self, x: int, y: int, before=None) -> int | None:
        idx = self.tracker.card_at(x, y)
        if idx is not None:
            self.tracker.note_card_click(idx, before)
        self.gamelog.event("click", x=x, y=y, card=idx,
                           name=self.tracker.round.cards[idx].name if idx is not None else None)
        log.info("Click at %d,%d: %s", x, y,
                 f"inside card {idx + 1} ({self.tracker.round.cards[idx].name})" if idx is not None
                 else "not on a card")
        return idx

    def _resolve_reroll(self, card: int, before) -> None:
        """A click on the reroll button of this card: check whether that card changed."""
        try:
            for delay in (0.6, 0.6, 0.9):  # the new card flips in: look up to 3 times
                time.sleep(delay)
                after = capture.grab_center(self.cfg.monitor).thumb()
                with self.track_lock:
                    if not self.tracker.is_open() or card in self.tracker.round.rerolled:
                        return
                    ok = self.tracker.classify_reroll(card, before, after)
                    self.gamelog.event("click_result", reroll_button=card, after_s=delay,
                                       changes=self.tracker.last_changes,
                                       result=REROLL if ok else None)
                    if ok:
                        self.tracker.note_reroll(card, after)
                        n = len(self.tracker.round.rerolled)
                if ok:
                    log.info("Card %d rerolled", card + 1)
                    self.gamelog.event("reroll", card=card)
                    self.post(self.overlay.set_status,
                              f"{n} rerolled · {self.cfg.hotkey_augments} to rate again", "busy")
                    return
        except Exception:
            log.exception("Error while recognizing your reroll")

    def _resolve_click(self, idx: int | None, before, may_reroll: bool = True) -> None:
        try:
            result, card, name, maybe, maybe_round = None, None, None, None, None
            for delay in (0.8, 0.9, 1.2):  # animations (e.g. a card flipping): look up to 3 times
                time.sleep(delay)
                after = capture.grab_center(self.cfg.monitor).thumb()
                with self.track_lock:
                    # Another click (checked at the same time) may have closed the screen.
                    if not self.tracker.is_open():
                        return
                    result, card = self.tracker.classify(before, after, idx, may_reroll)
                    log.info("Click %s: change per card %s -> %s",
                             f"on card {idx + 1}" if idx is not None else "next to the cards",
                             self.tracker.last_changes, result or "nothing")
                    self.gamelog.event("click_result", card=idx, after_s=delay,
                                       changes=self.tracker.last_changes, result=result)
                    # Act on the result while still holding the lock: no other click in between.
                    if result == MAYBE:  # keep looking: it may still close all the way
                        # Marked right away, not after the last look: Azir game, ADAPt clicked
                        # and then the hide button; that click's check saw the screen close
                        # first and took it for hidden, so the pick became 'unknown'.
                        self.tracker.mark_maybe(card)
                        maybe, maybe_round, result = card, self.tracker.round, None
                    elif result == PICKED:
                        name = self.tracker.record_pick(card)
                    elif result == PROBABLE:
                        name, result = self.tracker.record_probable(), PICKED
                    elif result == HIDDEN:
                        self._announce_hidden()
                    elif result == REROLL:
                        self.tracker.note_reroll(card, after)
                if result:
                    break
            if not result and maybe is not None:
                # A probable pick at any look counts, not only at the last one: Varus game,
                # Typhoon gave [0.14, 0.56, 0.28] at the second look and less at the third
                # (the screen animating), and the pick was lost for the rest of the game.
                with self.track_lock:
                    r = self.tracker.round
                    if r is maybe_round and self.tracker.is_open() and r.maybe == maybe:
                        name = r.cards[maybe].name
            if result == PICKED:
                self._announce_pick(name)
                self._after_pick()
            elif maybe is not None and name:
                log.info("Card %d (%s) probably picked: confirming through the chat", maybe + 1, name)
                self.gamelog.event("pick_probable", card=maybe, name=name)
                self.post(self.overlay.set_status, f"✓? {name} · {self.cfg.hotkey_items} for items", "ok")
                self._grab_chat(name, random=False)
            elif result == REROLL:
                log.info("Card %d rerolled", card + 1)
                self.gamelog.event("reroll", card=card)
                self.post(self.overlay.set_status,
                          f"card {card + 1} rerolled · {self.cfg.hotkey_augments} to rate again", "busy")
        except Exception:
            log.exception("Error while recognizing your click")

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
            self.checking_reopen = False

    def _after_pick(self) -> None:
        """After a random augment (e.g. a roll into a random Prismatic) the game reports in the
        chat what you got: grab the chat now and send it along with your next request."""
        with self.track_lock:
            random_pick = self.tracker.last_pick_random and bool(self.tracker.owned)
            self.tracker.last_pick_random = False
            card = self.tracker.owned[-1] if random_pick else ""
        if random_pick:
            self._grab_chat(card, random=True)

    def _grab_chat(self, card: str, random: bool) -> None:
        """The chat says what you got ("transformed into X") or chose ("has chosen X"):
        grab it now and send it along with your next request."""
        time.sleep(1.5)
        try:
            jpeg = capture.grab_chat(self.cfg.monitor)
            name = self.gamelog.image("chat", jpeg) if self.cfg.save_screenshots else ""
            with self.track_lock:
                self.pending_chat = ChatShot(jpeg, card, random)
            log.info("%s (%s): chat saved for the next request",
                     "Random augment picked" if random else "Probable pick", card)
            self.gamelog.event("chat_saved", card=card, random=random, screenshot=name)
        except Exception:
            log.exception("Chat screenshot failed")

    def _apply_chat(self, chat: ChatShot, names: list[str]) -> str:
        """What the chat says: confirms a probable pick, and/or replaces a random augment by
        what it became (one entry per augment). Returns what to show, or empty."""
        with self.track_lock:
            if not chat.random:
                idx = self.tracker.confirm_from_chat(names)
                if idx is None:
                    log.info("Chat does not confirm the probable pick of %s", chat.card)
                    self.gamelog.event("pick_not_confirmed", card=chat.card, chat=names)
                    return ""
                card = self.tracker.round.cards[idx]
                picked = self.tracker.record_pick(idx)
                self.tracker.last_pick_random = False
                self.gamelog.event("pick", name=picked, augments=self.tracker.owned, via="chat")
                log.info("Chat confirms the pick: %s (all: %s)", picked, self.tracker.owned_text())
                if not card.random or picked == "unknown":
                    return picked
                chat = ChatShot(chat.jpeg, picked, True)
            gained = [n for n in names if n.lower() != chat.card.lower()]
            if not gained:
                log.info("Could not find in the chat which augment %s gave", chat.card)
                return ""
            self.tracker.replace_last(chat.card, [f"{n} (via {chat.card})" for n in gained])
        log.info("Got %s via %s (all: %s)", gained, chat.card, self.tracker.owned_text())
        self.gamelog.event("random_augment_result", card=chat.card, gained=gained)
        return " + ".join(gained)

    def _announce_pick(self, name: str | None) -> None:
        log.info("Augment picked: %s (all: %s)", name or "unknown", self.tracker.owned_text())
        self.gamelog.event("pick", name=name, augments=self.tracker.owned)
        if name == "unknown":  # a card rerolled after the rating: we don't know its name
            self.post(self.overlay.set_status,
                      f"picked a rerolled card · {self.cfg.hotkey_augments} after rerolling", "muted")
            return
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
