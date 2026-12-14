"""Small, semi-transparent window on top of the game. Clicks go straight through (Windows)."""
from __future__ import annotations

import sys
import tkinter as tk

from .advisor import Advice
from .config import Config

BG = "#0e1217"
BORDER = "#785a28"
GOLD = "#c8aa6e"
TEXT = "#e8e6e1"
MUTED = "#8a8f98"
GOOD = "#4fb37a"
WARN = "#d9a43b"
ERR = "#d9534f"
ITEM = "#f0d68f"     # item names: light gold, like item names in the League shop
CLAUDE = "#d97757"   # Claude orange, for the logo next to the title


def make_dpi_aware() -> None:
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _make_click_through(win: tk.Tk) -> None:
    if sys.platform != "win32":
        return
    import ctypes
    GWL_EXSTYLE = -20
    WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
    WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = 0x80, 0x8000000, 0x8
    user32 = ctypes.windll.user32
    hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
    style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT
                          | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST)


class Overlay:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.title("CLARAM")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", cfg.overlay_opacity)
        self.root.configure(bg=BORDER)

        # On screens scaled to 125%/150% the text grows, so the width does too.
        self.scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0) if sys.platform == "win32" else 1.0
        self.width = round(cfg.overlay_width * self.scale)
        self.root.geometry(self._position())

        family = "Segoe UI" if sys.platform == "win32" else "Helvetica"
        fs = cfg.font_size
        self.f_small = (family, fs - 1)
        self.f_text = (family, fs)
        self.f_bold = (family, fs, "bold")
        self.f_head = (family, fs - 1, "bold")

        self.panel = tk.Frame(self.root, bg=BG, padx=7, pady=4)
        self.panel.pack(padx=1, pady=1, fill="both")
        head = tk.Frame(self.panel, bg=BG)
        head.pack(fill="x")
        tk.Label(head, text="✻", fg=CLAUDE, bg=BG, font=(family, fs + 1, "bold")).pack(side="left")
        self.title = tk.Label(head, text="CLARAM", fg=GOLD, bg=BG, font=self.f_head)
        self.title.pack(side="left", padx=(3, 0))
        self.status = tk.Label(head, text="", fg=MUTED, bg=BG, font=self.f_small)
        self.status.pack(side="right")
        self.body = tk.Frame(self.panel, bg=BG)
        self.body.pack(fill="x")
        # Reminder of a choice screen you hid without picking: stays until you pick, also
        # when the overlay shrinks after respawning. Packed only while there is one.
        self.reminder = tk.Label(self.panel, text="", fg=WARN, bg=BG, font=self.f_bold,
                                 anchor="w", justify="left",
                                 wraplength=self.width - self.scale_px(16))
        self.bar = self._hotkey_bar()

        self.visible = True
        self.advice: Advice | None = None
        self.last_items: list = []
        self.root.update_idletasks()
        _make_click_through(self.root)
        self._keep_on_top()

    # -- layout -----------------------------------------------------------
    def _new_text(self) -> tk.Text:
        # The text sits in a box with a fixed height in pixels, measured exactly after drawing
        # (so no text ever gets cut off, not even with bigger fonts or display scaling).
        self.holder = tk.Frame(self.body, bg=BG, height=1)
        self.holder.pack(fill="x")
        self.holder.pack_propagate(False)
        txt = tk.Text(self.holder, bg=BG, fg=TEXT, font=self.f_text, bd=0, highlightthickness=0,
                      wrap="word", width=1, height=1, padx=0, pady=0, cursor="arrow",
                      spacing1=1, spacing3=1)
        txt.tag_configure("head", foreground=GOLD, font=self.f_head, spacing1=4)
        txt.tag_configure("rank", foreground=MUTED, font=self.f_bold)
        txt.tag_configure("name", foreground=ITEM, font=self.f_bold)
        txt.tag_configure("reason", foreground=MUTED, font=self.f_small)
        txt.tag_configure("sell", foreground=ERR, font=self.f_small)
        txt.tag_configure("now", foreground=GOOD, font=self.f_small)
        for rating, color in (("good", GOOD), ("ok", WARN), ("bad", ERR)):
            txt.tag_configure(f"r_{rating}", foreground=color, font=self.f_bold)
        txt.tag_configure("line", lmargin2=self.scale_px(16))
        txt.pack(fill="both", expand=True)
        return txt

    def _hotkey_bar(self) -> tk.Frame:
        """Bottom line that always shows what the hotkeys do, e.g. 'F7 augments  F8 items  F9 hide'."""
        bar = tk.Frame(self.panel, bg=BG)
        bar.pack(fill="x", pady=(2, 0))
        f_key = (self.f_small[0], self.f_small[1], "bold")
        for key, what in ((self.cfg.hotkey_augments, "rate augments"),
                          (self.cfg.hotkey_items, "items"),
                          (self.cfg.hotkey_toggle, "hide")):
            tk.Label(bar, text=key.upper(), fg=GOLD, bg=BG, font=f_key).pack(side="left")
            tk.Label(bar, text=what, fg=MUTED, bg=BG, font=self.f_small).pack(side="left", padx=(2, 8))
        return bar

    def _position(self) -> str:
        """'+x+y' from the settings: by default top centre of the screen."""
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        y = round(self.cfg.overlay_y * screen_h / 1080)
        anchor = self.cfg.overlay_anchor.lower()
        if anchor in ("top-center", "top-centre", "center", "centre", "midden", "middenboven"):
            x = (screen_w - self.width) // 2
        elif anchor in ("top-left", "left", "linksboven"):
            x = self.cfg.overlay_x
        else:
            x = screen_w - self.width - self.cfg.overlay_x
        return f"+{max(0, x)}+{max(0, y)}"

    def scale_px(self, px: int) -> int:
        return round(px * self.scale)

    def _render(self, lines: list[list[tuple[str, str]]]) -> None:
        for child in self.body.winfo_children():
            child.destroy()
        if lines:
            txt = self._new_text()
            for i, parts in enumerate(lines):
                if i:
                    txt.insert("end", "\n")
                start = txt.index("end-1c")
                for text, tag in parts:
                    txt.insert("end", text, tag)
                txt.tag_add("line", start, "end-1c")
            txt.config(state="disabled")
            # Draw generously at the right width first, then measure the real height.
            self.holder.config(height=self.scale_px(1200))
            self.root.geometry(f"{self.width}x{self.scale_px(1300)}")
            self.root.update()
            pixels = txt.count("1.0", "end", "ypixels")
            pixels = pixels[0] if isinstance(pixels, tuple) else pixels
            self.holder.config(height=(pixels or 20) + self.scale_px(8))
        self._fit()

    def _fit(self) -> None:
        self.root.update_idletasks()
        h = self.panel.winfo_reqheight() + 2
        self.root.geometry(f"{self.width}x{h}{self._position()}")

    # -- public API (call only from the Tk thread) ---------------------------
    def set_title(self, champion: str | None) -> None:
        self.title.config(text=f"CLARAM · {champion.upper()}" if champion else "CLARAM")

    def set_status(self, text: str, kind: str = "muted") -> None:
        color = {"muted": MUTED, "busy": WARN, "ok": GOOD, "error": ERR}[kind]
        self.status.config(text=text, fg=color)
        self._fit()

    def set_reminder(self, text: str | None) -> None:
        if text:
            self.reminder.config(text=text)
            self.reminder.pack(fill="x", pady=(3, 0), before=self.bar)
        else:
            self.reminder.pack_forget()
        self._fit()

    @staticmethod
    def _item_line(number: int, pick) -> list[tuple[str, str]]:
        if pick.name.lower() == "keep build":
            return [("✓ ", "r_good"), ("Keep build", "r_good")] + (
                [(f"  {pick.reason}", "reason")] if pick.reason else [])
        parts = [(f"{number}. ", "rank"), (pick.name, "name")]
        if getattr(pick, "sell", ""):
            parts.append((f"  sell {pick.sell}", "sell"))
        if getattr(pick, "buy_now", ""):
            parts.append((f"  now: {pick.buy_now}", "now"))
        if pick.reason:
            parts.append((f"  {pick.reason}", "reason"))
        return parts

    def show_advice(self, advice: Advice) -> None:
        self.advice = advice
        if advice.items:
            self.last_items = list(advice.items)
        lines: list[list[tuple[str, str]]] = []
        if advice.cards_visible and advice.augments:
            head = ("STAT ANVIL" if advice.stat_anvils else
                    "EMPOWER (extra pick)" if advice.empower else "AUGMENTS")
            lines.append([(f"{head}  (left → right)", "head")])
            best = advice.augments[0].name
            # Same order as on your screen (left -> right), colour = rating.
            for pick in sorted(advice.augments, key=lambda p: p.x):
                r = pick.rating if pick.rating in ("good", "ok", "bad") else "ok"
                parts = [("› ", f"r_{r}"), (pick.name, f"r_{r}")]
                if pick.name == best and r == "good":
                    parts.append((" ★", "r_good"))
                if pick.reason:
                    parts.append((f"  {pick.reason}", "reason"))
                lines.append(parts)
        if advice.skill_order:
            lines.append([("SKILLS", "head")])
            order = advice.skill_order.split(" · ")[0]
            # 'max Q > E > W · start Q, E, W · R at 6/11/16 · reason': the order stands out.
            rest = advice.skill_order.split(" · ")[1:]
            parts = [(order, "name")]
            if rest:
                parts.append(("  " + " · ".join(rest), "reason"))
            lines.append(parts)
        if advice.items:
            late = advice.late_game or advice.items[0].name.lower() == "keep build"
            head = "BUILD SWAPS" if late else ("OPENING ITEMS" if advice.plan else "NEXT ITEMS")
            lines.append([(head, "head")])
            for i, pick in enumerate(advice.items, start=1):  # number = build order
                lines.append(self._item_line(i, pick))
        self._render(lines)

    def collapse(self) -> None:
        """After respawning: only the first item stays, on one line."""
        if self.last_items:
            first = self.last_items[0]
            self._render([[(p, t) for p, t in self._item_line(1, first) if t != "reason"]])
        else:
            self._render([])

    def clear(self) -> None:
        self.advice = None
        self.last_items = []
        self._render([])

    def toggle(self) -> None:
        self.visible = not self.visible
        if self.visible:
            self.root.deiconify()
            _make_click_through(self.root)
        else:
            self.root.withdraw()

    def _keep_on_top(self) -> None:
        # The game can push the window back. Put it on top every now and then, without
        # taking focus or redrawing anything (that could make the game stutter briefly).
        if self.visible:
            if sys.platform == "win32":
                import ctypes
                HWND_TOPMOST = -1
                SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x1, 0x2, 0x10, 0x200
                user32 = ctypes.windll.user32
                hwnd = user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                    SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
            else:
                self.root.attributes("-topmost", True)
        self.root.after(5000, self._keep_on_top)
