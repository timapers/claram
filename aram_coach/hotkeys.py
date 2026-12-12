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


def start_hotkeys(bindings: dict[str, Callable[[], None]],
                  report: Callable[[list[str]], None] = lambda taken: None) -> bool:
    """Registers hotkeys in a background thread. False if that's not possible (not Windows).

    A key another program already registered (another overlay, or an old copy of this coach
    still running) can't be registered here. Those keys are read directly from the keyboard
    instead, so they still work; report() gets their names so the overlay can say so.
    """
    if sys.platform != "win32":
        return False
    import ctypes
    import time
    from ctypes import wintypes

    def fire(key: str, fn: Callable[[], None]) -> None:
        log.info("%s pressed", key.upper())
        try:
            fn()
        except Exception:
            log.exception("Error handling %s", key.upper())

    def poll(keys: dict[int, tuple[str, Callable[[], None]]]) -> None:
        user32 = ctypes.windll.user32
        down = {vk: False for vk in keys}
        while True:
            for vk, (key, fn) in keys.items():
                now = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                if now and not down[vk]:
                    fire(key, fn)
                down[vk] = now
            time.sleep(0.03)

    def loop() -> None:
        user32 = ctypes.windll.user32
        callbacks: dict[int, tuple[str, Callable[[], None]]] = {}
        fallback: dict[int, tuple[str, Callable[[], None]]] = {}
        for i, (key, fn) in enumerate(bindings.items(), start=1):
            if user32.RegisterHotKey(None, i, MOD_NOREPEAT, _vk(key)):
                callbacks[i] = (key, fn)
            else:
                fallback[_vk(key)] = (key, fn)
        if fallback:
            taken = [key.upper() for key, _ in fallback.values()]
            log.warning("%s already used by another program (an old copy of the coach still "
                        "running?): reading those keys directly instead", ", ".join(taken))
            threading.Thread(target=poll, args=(fallback,), daemon=True, name="hotkeys-poll").start()
            report(taken)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam in callbacks:
                fire(*callbacks[msg.wParam])

    threading.Thread(target=loop, daemon=True, name="hotkeys").start()
    return True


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
