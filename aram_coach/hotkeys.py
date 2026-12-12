"""Global hotkeys through the Windows API (also work while the game has focus)."""
from __future__ import annotations

import logging
import sys
import threading
from typing import Callable

log = logging.getLogger("aram_coach")

VK_F1 = 0x70
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312


def _vk(name: str) -> int:
    name = name.strip().upper()
    if name.startswith("F") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return VK_F1 + int(name[1:]) - 1
    raise ValueError(f"Unknown hotkey: {name} (use F1-F24)")


def check_bindings(keys: dict[str, str]) -> None:
    """Raises ValueError for an unknown key or one key used for two actions."""
    seen: dict[int, str] = {}
    for action, key in keys.items():
        vk = _vk(key)
        if vk in seen:
            raise ValueError(f"{key.upper()} is set for both {seen[vk]} and {action} in config.json")
        seen[vk] = action


DEBOUNCE_S = 0.4  # one press can arrive through both methods: act on it only once


def start_hotkeys(bindings: dict[str, Callable[[], None]],
                  report: Callable[[list[str]], None] = lambda taken: None) -> bool:
    """Listens for the hotkeys in background threads. False if that's not possible (not Windows).

    Two methods at once, whichever sees a press first wins:
    - a registered Windows hotkey (RegisterHotKey);
    - reading the keyboard state directly, every 20 ms (GetAsyncKeyState), like OBS does.
      A game can take the keys before Windows turns them into a hotkey, while the keyboard
      state still shows them pressed.
    Keys another program already registered are only read the second way; report() gets
    their names so the overlay can say so.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    import time
    from ctypes import wintypes

    keys = {_vk(key): (key.upper(), fn) for key, fn in bindings.items()}
    last_fired: dict[int, float] = {}
    fire_lock = threading.Lock()

    def fire(vk: int, how: str) -> None:
        key, fn = keys[vk]
        with fire_lock:
            now = time.monotonic()
            if now - last_fired.get(vk, -DEBOUNCE_S) < DEBOUNCE_S:
                return
            last_fired[vk] = now
        log.info("%s pressed (%s, active window: %s)", key, how, _foreground_title())
        try:
            fn()
        except Exception:
            log.exception("Error handling %s", key)

    def poll() -> None:
        user32 = ctypes.windll.user32
        down = {vk: False for vk in keys}
        while True:
            for vk in keys:
                now = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                if now and not down[vk]:
                    fire(vk, "keyboard state")
                down[vk] = now
            time.sleep(0.02)

    def registered() -> None:
        user32 = ctypes.windll.user32
        ids: dict[int, int] = {}
        taken = []
        for i, vk in enumerate(keys, start=1):
            if user32.RegisterHotKey(None, i, MOD_NOREPEAT, vk):
                ids[i] = vk
            else:
                taken.append(keys[vk][0])
        if taken:
            log.warning("%s already used by another program: only reading the keyboard state "
                        "for those keys", ", ".join(taken))
            report(taken)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam in ids:
                fire(ids[msg.wParam], "hotkey")

    threading.Thread(target=registered, daemon=True, name="hotkeys").start()
    threading.Thread(target=poll, daemon=True, name="hotkeys-poll").start()
    return True


def _foreground_title() -> str:
    """Title of the window that has focus (for the log: is it League?)."""
    import ctypes
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value or "?"


def start_mouse_watch(on_down: Callable[[int, int], None], on_up: Callable[[int, int], None],
                      active: Callable[[], bool]) -> bool:
    """Follows the left mouse button (position + press/release only), only while active() is true.

    Reads no game memory and sends nothing: it only looks at your own mouse, to know which
    augment card you clicked.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    import time
    from ctypes import wintypes

    VK_LBUTTON = 0x01

    def loop() -> None:
        user32 = ctypes.windll.user32
        pt = wintypes.POINT()
        was_down = False
        while True:
            if not active():
                was_down = False
                time.sleep(0.1)
                continue
            down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
            if down != was_down:
                user32.GetCursorPos(ctypes.byref(pt))
                (on_down if down else on_up)(pt.x, pt.y)
                was_down = down
            time.sleep(0.015)

    threading.Thread(target=loop, daemon=True, name="mouse").start()
    return True
