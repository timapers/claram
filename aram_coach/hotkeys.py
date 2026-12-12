"""Global hotkeys through the Windows API (also work while the game has focus)."""
from __future__ import annotations

import sys
import threading
from typing import Callable

VK_F1 = 0x70
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312


def _vk(name: str) -> int:
    name = name.strip().upper()
    if name.startswith("F") and name[1:].isdigit() and 1 <= int(name[1:]) <= 24:
        return VK_F1 + int(name[1:]) - 1
    raise ValueError(f"Unknown hotkey: {name} (use F1-F24)")


def start_hotkeys(bindings: dict[str, Callable[[], None]]) -> bool:
    """Registers hotkeys in a background thread. False if that's not possible (not Windows)."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    def loop() -> None:
        user32 = ctypes.windll.user32
        callbacks: dict[int, Callable[[], None]] = {}
        for i, (key, fn) in enumerate(bindings.items(), start=1):
            if user32.RegisterHotKey(None, i, MOD_NOREPEAT, _vk(key)):
                callbacks[i] = fn
            else:
                print(f"[hotkeys] {key} is already used by another program")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam in callbacks:
                callbacks[msg.wParam]()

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
