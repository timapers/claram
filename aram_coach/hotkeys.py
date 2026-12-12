"""Globale sneltoetsen via de Windows-API (werkt ook als de game focus heeft)."""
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
    raise ValueError(f"Onbekende sneltoets: {name} (gebruik F1-F24)")


def start_hotkeys(bindings: dict[str, Callable[[], None]]) -> bool:
    """Registreert sneltoetsen in een achtergrondthread. False als dat niet kan (niet-Windows)."""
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
                print(f"[hotkeys] {key} is al in gebruik door een ander programma")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
            if msg.message == WM_HOTKEY and msg.wParam in callbacks:
                callbacks[msg.wParam]()

    threading.Thread(target=loop, daemon=True, name="hotkeys").start()
    return True


def start_mouse_watch(on_down: Callable[[int, int], None], on_up: Callable[[int, int], None],
                      active: Callable[[], bool]) -> bool:
    """Volgt de linkermuisknop (alleen positie + indrukken/loslaten), enkel als active() waar is.

    Leest geen game-geheugen en stuurt niets door: het kijkt alleen naar je eigen muis,
    om te weten welke augmentkaart je aanklikte.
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
