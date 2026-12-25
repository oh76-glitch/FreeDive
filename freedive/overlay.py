"""On-screen Companion Overlay, Guide Ink Overlay, Answer Toast, and Confirmation Pill."""

from __future__ import annotations

import math
import time
import tkinter as tk
from typing import Callable

from .win_helpers import exclude_from_capture, get_cursor_pos, get_work_area, make_click_through

TRANS_KEY = "#010101"

# All-Green FreeDive Theme (no orange/coral!)
CORAL = "#22C55E"       # Primary vibrant emerald accent (kept alias name for imports)
CORAL_LIGHT = "#86EFAC" # Bright mint highlight
GREEN = "#22C55E"
GREEN_LIGHT = "#86EFAC"
AMBER = "#F5B731"
ROSE = "#F43F5E"
EMERALD = "#34D399"
PILL_BG = "#111614"
PILL_BORDER = "#1F3328"
TEXT_PRIMARY = "#F0FDF4"
TEXT_MUTED = "#86A896"


def _rounded_rect(canvas: tk.Canvas, x1, y1, x2, y2, r, **kwargs) -> int:
    pts = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, **kwargs)


class CompanionOverlay:
    """Floating coral teardrop companion that smoothly glides to targets & reacts to voice."""

    WIN_W = 280
    WIN_H = 148
    ORB_CX = 140
    ORB_CY = 54

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.enabled = True
        self.state = "idle"  # idle | listening | thinking | working | paused | error | done
        self.label = ""
        self.mic_level = 0.0
        self._phase = 0.0
        self._state_t = time.monotonic()

        cx, cy = get_cursor_pos()
        self._x = float(cx + 22)
        self._y = float(cy + 22)
        self._target_x: float | None = None
        self._target_y: float | None = None
        self._click_flash_t = 0.0

        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", TRANS_KEY)
        self.win.configure(bg=TRANS_KEY)
        self.win.geometry(f"{self.WIN_W}x{self.WIN_H}+{int(self._x - self.ORB_CX)}+{int(self._y - self.ORB_CY)}")

        self.canvas = tk.Canvas(
            self.win,
            width=self.WIN_W,
            height=self.WIN_H,
            bg=TRANS_KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack()

        self.win.update_idletasks()
        hwnd = self.win.winfo_id()
        # Get top-level HWND (winfo_id on Toplevel returns inner wrapper; GetParent gives real HWND)
        import ctypes

        top_hwnd = ctypes.windll.user32.GetParent(hwnd) or hwnd
        make_click_through(top_hwnd, click_through=True, tool_window=True)
        exclude_from_capture(top_hwnd)

        self._tick()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if enabled:
            self.win.deiconify()
        else:
            self.win.withdraw()

    def set_state(self, state: str, label: str = "") -> None:
        self.state = state
        self.label = label
        self._state_t = time.monotonic()
        if state in ("idle", "listening", "thinking"):
            self._target_x = None
            self._target_y = None
        if self.enabled:
            self.win.deiconify()

    def set_mic_level(self, level: float) -> None:
        self.mic_level = max(0.0, min(1.0, level))

    def fly_to(self, x: float, y: float, label: str = "Working", flash: bool = True) -> None:
        self._target_x = float(x)
        self._target_y = float(y)
        self.state = "working"
        self.label = label
        self._state_t = time.monotonic()
        if flash:
            self._click_flash_t = time.monotonic()
        if self.enabled:
            self.win.deiconify()

    def _tick(self) -> None:
        if self.enabled:
            now = time.monotonic()
            self._phase += 0.14

            # Auto-return Done/Error to Idle after a few seconds
            if self.state == "done" and now - self._state_t > 3.2:
                self.state = "idle"
                self.label = ""
                self._target_x = None
                self._target_y = None
            elif self.state == "error" and now - self._state_t > 5.0:
                self.state = "idle"
                self.label = ""
                self._target_x = None
                self._target_y = None

            # Determine desired screen position
            if self._target_x is not None and self._target_y is not None:
                dx, dy = self._target_x, self._target_y
                lerp = 0.28
            else:
                mx, my = get_cursor_pos()
                dx, dy = float(mx + 26), float(my + 26)
                lerp = 0.16 if self.state == "idle" else 0.22

            self._x += (dx - self._x) * lerp
            self._y += (dy - self._y) * lerp

            # Allow the companion orb to glide freely across all monitors (virtual desktop)
            import ctypes

            u32 = ctypes.windll.user32
            vl = u32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
            vt = u32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
            vw = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
            vh = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
            wx = int(max(vl - 40, min(vl + vw - self.WIN_W + 40, self._x - self.ORB_CX)))
            wy = int(max(vt - 10, min(vt + vh - self.WIN_H + 20, self._y - self.ORB_CY)))
            self.win.geometry(f"+{wx}+{wy}")

            self._redraw(now)

        self.root.after(33, self._tick)

    def _redraw(self, now: float) -> None:
        c = self.canvas
        c.delete("all")
        cx, cy = self.ORB_CX, self.ORB_CY

        # 1. Outer state rings (vibrant green theme)
        if self.state == "listening":
            pulse = 1.0 + 0.18 * math.sin(self._phase * 1.4) + self.mic_level * 0.65
            r1 = 26 * pulse
            r2 = 38 * pulse
            c.create_oval(cx - r2, cy - r2, cx + r2, cy + r2, outline="#14532D", width=3)
            c.create_oval(cx - r1, cy - r1, cx + r1, cy + r1, outline="#16A34A", width=3)
        elif self.state == "thinking":
            r = 25 + 4 * math.sin(self._phase * 1.6)
            c.create_oval(cx - r, cy - r, cx + r, cy + r, outline="#15803D", width=2)
        elif self.state == "working":
            age = now - self._click_flash_t
            if age < 0.75:
                r = 16 + age * 46
                c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=GREEN_LIGHT, width=2)

        # 2. FreeDive green teardrop pointer
        if self.state == "paused":
            fill, highlight = AMBER, "#FCD77F"
        elif self.state == "error":
            fill, highlight = ROSE, "#F7899A"
        else:
            fill, highlight = GREEN, GREEN_LIGHT

        # Pointed beak top-left + round orb
        r = 15
        if self.state == "idle":
            r = 11  # smaller, unobtrusive when idle
        beak_dx = -int(r * 1.35)
        beak_dy = -int(r * 1.35)

        # White halo border
        c.create_polygon(
            cx + beak_dx - 2, cy + beak_dy - 2,
            cx + int(r * 0.85), cy - int(r * 0.45),
            cx - int(r * 0.45), cy + int(r * 0.85),
            fill="#FFFFFF",
            outline="#FFFFFF",
        )
        c.create_oval(cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2, fill="#FFFFFF", outline="")

        # Coral fill
        c.create_polygon(
            cx + beak_dx + 1, cy + beak_dy + 1,
            cx + int(r * 0.72), cy - int(r * 0.35),
            cx - int(r * 0.35), cy + int(r * 0.72),
            fill=fill,
            outline="",
        )
        c.create_oval(cx - r, cy - r, cx + r, cy + r, fill=fill, outline="")

        # Inner highlight / state glyph
        if self.state == "paused":
            c.create_rectangle(cx - 5, cy - 6, cx - 2, cy + 6, fill="#FFFFFF", outline="")
            c.create_rectangle(cx + 2, cy - 6, cx + 5, cy + 6, fill="#FFFFFF", outline="")
        elif self.state == "error":
            c.create_rectangle(cx - 2, cy - 7, cx + 2, cy + 1, fill="#FFFFFF", outline="")
            c.create_oval(cx - 2, cy + 4, cx + 2, cy + 8, fill="#FFFFFF", outline="")
        elif self.state == "done":
            c.create_line(cx - 6, cy + 1, cx - 1, cy + 6, cx + 7, cy - 5, fill="#FFFFFF", width=2.5)
        else:
            hr = max(3, int(r * 0.32))
            c.create_oval(cx - hr - 2, cy - hr - 2, cx + hr - 2, cy + hr - 2, fill=highlight, outline="")

        # 3. Status pill below orb (hidden in Idle to stay unobtrusive)
        if self.state != "idle":
            dot_color = {
                "listening": GREEN,
                "thinking": GREEN,
                "working": GREEN,
                "paused": AMBER,
                "error": ROSE,
                "done": EMERALD,
            }.get(self.state, GREEN)

            text = self.label or self.state.capitalize()
            if len(text) > 28:
                text = text[:27] + "…"
            pill_w = max(106, min(self.WIN_W - 16, 48 + len(text) * 7))
            px1 = cx - pill_w // 2
            px2 = cx + pill_w // 2
            py1 = cy + 28
            py2 = py1 + 30
            _rounded_rect(c, px1, py1, px2, py2, 14, fill=PILL_BG, outline=PILL_BORDER, width=1)
            c.create_oval(px1 + 12, py1 + 11, px1 + 20, py1 + 19, fill=dot_color, outline="")
            c.create_text(
                px1 + 28,
                (py1 + py2) // 2,
                text=text,
                anchor="w",
                fill=TEXT_PRIMARY,
                font=("Segoe UI Semibold", 9),
            )


class GuideInkOverlay:
    """Full-screen click-through canvas for Guide mode drawings (point, circle, arrow, highlight)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._items: list[tuple[str, tuple]] = []
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.attributes("-transparentcolor", TRANS_KEY)
        self.win.configure(bg=TRANS_KEY)
        import ctypes

        u32 = ctypes.windll.user32
        self._vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        self._vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        sw = int(u32.GetSystemMetrics(78)) or root.winfo_screenwidth()
        sh = int(u32.GetSystemMetrics(79)) or root.winfo_screenheight()
        self.win.geometry(f"{sw}x{sh}+{self._vx}+{self._vy}")

        self.canvas = tk.Canvas(self.win, width=sw, height=sh, bg=TRANS_KEY, highlightthickness=0, bd=0)
        self.canvas.pack()

        self.win.update_idletasks()
        hwnd = self.win.winfo_id()
        top_hwnd = u32.GetParent(hwnd) or hwnd
        if self._vx < 0 or self._vy < 0:
            # Ensure Win32 places window accurately on negative-coordinate secondary monitors
            u32.SetWindowPos(top_hwnd, -1, self._vx, self._vy, sw, sh, 0x0010)
        make_click_through(top_hwnd, click_through=True, tool_window=True)
        exclude_from_capture(top_hwnd)
        self.win.withdraw()

    def clear(self) -> None:
        self._items.clear()
        self.canvas.delete("all")
        self.win.withdraw()

    def draw_point(self, x: float, y: float, label: str = "") -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        r = 16
        self.canvas.create_oval(x - r, y - r, x + r, y + r, outline=CORAL, width=3)
        self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill=CORAL, outline="#FFFFFF", width=1.5)
        if label:
            tw = max(70, min(280, len(label) * 7 + 24))
            bx1 = x + 20
            by1 = y - 16
            _rounded_rect(self.canvas, bx1, by1, bx1 + tw, by1 + 30, 10, fill=PILL_BG, outline=CORAL, width=1.5)
            self.canvas.create_text(
                bx1 + 12, by1 + 15, text=label[:36], anchor="w", fill=TEXT_PRIMARY, font=("Segoe UI Semibold", 9)
            )

    def draw_circle(self, x: float, y: float, r: float) -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        self.canvas.create_oval(x - r, y - r, x + r, y + r, outline=CORAL, width=4)

    def draw_highlight(self, x: float, y: float, w: float, h: float) -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        self.canvas.create_rectangle(x, y, x + w, y + h, outline=AMBER, width=4)

    def draw_arrow(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self.win.deiconify()
        x1, y1, x2, y2 = x1 - self._vx, y1 - self._vy, x2 - self._vx, y2 - self._vy
        self.canvas.create_line(x1, y1, x2, y2, fill=CORAL, width=4, arrow=tk.LAST, arrowshape=(14, 18, 6))

    def draw_flight_trail(self, x1: float, y1: float, x2: float, y2: float, ttl_ms: int = 1350) -> None:
        """Draw a fading dashed emerald flight trail and target click ring across all monitors."""
        self.win.deiconify()
        x1, y1, x2, y2 = x1 - self._vx, y1 - self._vy, x2 - self._vx, y2 - self._vy
        ids: list[int] = []
        # Subtle curved control point for natural flight arc
        mx = (x1 + x2) / 2.0
        my = (y1 + y2) / 2.0 - min(60.0, math.hypot(x2 - x1, y2 - y1) * 0.14)
        ids.append(
            self.canvas.create_line(
                x1, y1, mx, my, x2, y2,
                smooth=True,
                fill=GREEN_LIGHT,
                width=2.5,
                dash=(6, 6),
            )
        )
        ids.append(self.canvas.create_oval(x2 - 18, y2 - 18, x2 + 18, y2 + 18, outline=GREEN, width=2.5))
        ids.append(self.canvas.create_oval(x2 - 5, y2 - 5, x2 + 5, y2 + 5, fill=GREEN, outline="#FFFFFF", width=1.5))

        def _cleanup() -> None:
            for item_id in ids:
                try:
                    self.canvas.delete(item_id)
                except Exception:
                    pass
            if not self.canvas.find_all():
                self.win.withdraw()

        self.root.after(ttl_ms, _cleanup)


class AnswerToast:
    """Floating speech-bubble reply card shown near bottom-right when Freefall says something."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._hide_after: str | None = None
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=PILL_BORDER)
        self.win.withdraw()

        inner = tk.Frame(self.win, bg=PILL_BG, padx=14, pady=10)
        inner.pack(padx=1, pady=1)

        hdr = tk.Frame(inner, bg=PILL_BG)
        hdr.pack(fill="x")
        tk.Label(hdr, text="● FreeDive", fg=CORAL, bg=PILL_BG, font=("Segoe UI Semibold", 9)).pack(side="left")
        close_btn = tk.Label(hdr, text="✕", fg=TEXT_MUTED, bg=PILL_BG, font=("Segoe UI", 9), cursor="hand2")
        close_btn.pack(side="right")
        close_btn.bind("<Button-1>", lambda _e: self.hide())

        self.msg_lbl = tk.Label(
            inner,
            text="",
            fg=TEXT_PRIMARY,
            bg=PILL_BG,
            font=("Segoe UI", 10),
            wraplength=340,
            justify="left",
        )
        self.msg_lbl.pack(anchor="w", pady=(6, 0))

        self.win.update_idletasks()
        import ctypes

        hwnd = self.win.winfo_id()
        top_hwnd = ctypes.windll.user32.GetParent(hwnd) or hwnd
        exclude_from_capture(top_hwnd)

    def show(self, text: str, duration_ms: int = 9000) -> None:
        if self._hide_after:
            try:
                self.root.after_cancel(self._hide_after)
            except Exception:
                pass
            self._hide_after = None
        self.msg_lbl.configure(text=text)
        self.win.update_idletasks()
        wl, wt, wr, wb = get_work_area()
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        self.win.geometry(f"+{wr - w - 20}+{wb - h - 20}")
        self.win.deiconify()
        self._hide_after = self.root.after(duration_ms, self.hide)

    def hide(self) -> None:
        self.win.withdraw()


class ConfirmPill:
    """Clickable floating confirmation pill before risky actions (Cancel / Now + countdown)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._callback: Callable[[bool], None] | None = None
        self._remaining = 30
        self._timer_id: str | None = None

        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=AMBER)
        self.win.withdraw()

        frame = tk.Frame(self.win, bg=PILL_BG, padx=14, pady=10)
        frame.pack(padx=1, pady=1)

        self.title_lbl = tk.Label(frame, text="", fg=TEXT_PRIMARY, bg=PILL_BG, font=("Segoe UI Semibold", 10))
        self.title_lbl.pack(anchor="w")

        self.reason_lbl = tk.Label(
            frame, text="", fg=TEXT_MUTED, bg=PILL_BG, font=("Segoe UI", 9), wraplength=340, justify="left"
        )
        self.reason_lbl.pack(anchor="w", pady=(2, 8))

        btns = tk.Frame(frame, bg=PILL_BG)
        btns.pack(fill="x")

        self.timer_lbl = tk.Label(btns, text="", fg=AMBER, bg=PILL_BG, font=("Segoe UI", 9))
        self.timer_lbl.pack(side="left")

        now_btn = tk.Button(
            btns,
            text="Allow Now",
            bg=CORAL,
            fg="#FFFFFF",
            activebackground="#16A34A",
            activeforeground="#FFFFFF",
            relief="flat",
            padx=12,
            pady=4,
            font=("Segoe UI Semibold", 9),
            cursor="hand2",
            command=lambda: self._resolve(True),
        )
        now_btn.pack(side="right", padx=(8, 0))

        cancel_btn = tk.Button(
            btns,
            text="Cancel",
            bg="#262932",
            fg=TEXT_PRIMARY,
            activebackground="#343844",
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            padx=12,
            pady=4,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=lambda: self._resolve(False),
        )
        cancel_btn.pack(side="right")

        self.win.update_idletasks()
        import ctypes

        hwnd = self.win.winfo_id()
        top_hwnd = ctypes.windll.user32.GetParent(hwnd) or hwnd
        exclude_from_capture(top_hwnd)

    def ask(self, action_text: str, reason: str, callback: Callable[[bool], None], timeout_s: int = 30) -> None:
        self._callback = callback
        self._remaining = timeout_s
        self.title_lbl.configure(text=action_text)
        self.reason_lbl.configure(text=f"Confirm risky action: {reason}")
        self._update_timer_label()
        self.win.update_idletasks()
        wl, wt, wr, wb = get_work_area()
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        # Show right near bottom-right above the Freefall popover where the user is looking
        self.win.geometry(f"+{wr - w - 24}+{max(wt + 40, wb - h - 380)}")
        self.win.deiconify()
        self.win.lift()
        self._schedule_tick()

    def _update_timer_label(self) -> None:
        self.timer_lbl.configure(text=f"Auto-cancels in {self._remaining}s")

    def _schedule_tick(self) -> None:
        if self._timer_id:
            try:
                self.root.after_cancel(self._timer_id)
            except Exception:
                pass
        self._timer_id = self.root.after(1000, self._tick)

    def _tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self._resolve(False)
            return
        self._update_timer_label()
        self._schedule_tick()

    def _resolve(self, allowed: bool) -> None:
        if self._timer_id:
            try:
                self.root.after_cancel(self._timer_id)
            except Exception:
                pass
            self._timer_id = None
        self.win.withdraw()
        cb = self._callback
        self._callback = None
        if cb:
            cb(allowed)
