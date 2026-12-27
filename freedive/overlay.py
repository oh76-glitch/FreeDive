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
        self.cursor_speed = "default"  # slow | default | fastest
        self._phase = 0.0
        self._state_t = time.monotonic()
        self._destroyed = False
        self._top_hwnd = 0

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
        self._top_hwnd = top_hwnd
        make_click_through(top_hwnd, click_through=True, tool_window=True)
        exclude_from_capture(top_hwnd)

        self._tick()

    def set_speed(self, speed: str) -> None:
        s = (speed or "default").strip().lower()
        self.cursor_speed = s if s in ("slow", "default", "fastest") else "default"

    def destroy(self) -> None:
        self._destroyed = True
        try:
            self.win.destroy()
        except Exception:
            pass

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
        if self._destroyed:
            return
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

            # Customizable cursor speed presets (Slow / Teaching | Default | Fastest)
            speed_lerp = {"slow": 0.11, "default": 0.28, "fastest": 0.74}.get(self.cursor_speed, 0.28)
            idle_lerp = {"slow": 0.10, "default": 0.16, "fastest": 0.35}.get(self.cursor_speed, 0.16)

            if self._target_x is not None and self._target_y is not None:
                dx, dy = self._target_x, self._target_y
                lerp = speed_lerp
            else:
                mx, my = get_cursor_pos()
                dx, dy = float(mx + 26), float(my + 26)
                lerp = idle_lerp if self.state == "idle" else min(0.45, speed_lerp)

            self._x += (dx - self._x) * lerp
            self._y += (dy - self._y) * lerp

            # Allow the companion orb to glide freely across all monitors (including negative virtual coords!)
            import ctypes

            u32 = ctypes.windll.user32
            vl = u32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
            vt = u32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
            vw = u32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
            vh = u32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
            wx = int(max(vl - 40, min(vl + vw - self.WIN_W + 40, self._x - self.ORB_CX)))
            wy = int(max(vt - 10, min(vt + vh - self.WIN_H + 20, self._y - self.ORB_CY)))
            if (wx < 0 or wy < 0) and self._top_hwnd:
                # SetWindowPos handles negative left/top monitor coordinates reliably on Windows
                u32.SetWindowPos(self._top_hwnd, -1, wx, wy, self.WIN_W, self.WIN_H, 0x0010 | 0x0001)
            else:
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


class FloatingNoteCard:
    """Individual dismissible + copyable on-screen Skydive+ annotation or summary card (always-on-top, capture-excluded)."""

    def __init__(
        self,
        root: tk.Tk,
        x: float,
        y: float,
        text: str,
        *,
        title: str = "Note",
        max_chars: int = 260,
        wrap_w: int = 260,
        show_copy: bool = False,
        bg_color: str = PILL_BG,
        text_color: str = TEXT_PRIMARY,
        accent_color: str = GREEN,
        opacity: float = 0.94,
        on_close: Callable[["FloatingNoteCard"], None] | None = None,
    ) -> None:
        self.root = root
        self._on_close = on_close
        self._full_text = (text or "").strip()
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-alpha", max(0.35, min(1.0, float(opacity))))
        except Exception:
            pass
        self.win.configure(bg=accent_color)

        self._inner = tk.Frame(self.win, bg=bg_color, padx=12, pady=9)
        self._inner.pack(padx=1, pady=1)

        self._hdr = tk.Frame(self._inner, bg=bg_color)
        self._hdr.pack(fill="x")
        self._badge = tk.Label(self._hdr, text=f"● {title[:36]}", fg=accent_color, bg=bg_color, font=("Segoe UI Semibold", 8))
        self._badge.pack(side="left")
        self._close_btn = tk.Label(
            self._hdr, text="✕", fg=TEXT_MUTED, bg=bg_color, font=("Segoe UI Semibold", 9), cursor="hand2", padx=4
        )
        self._close_btn.pack(side="right")
        self._close_btn.bind("<Button-1>", lambda _e: self.dismiss())

        self._copy_btn = None
        if show_copy:
            self._copy_btn = tk.Label(
                self._hdr, text="Copy", fg=accent_color, bg=bg_color, font=("Segoe UI Semibold", 8), cursor="hand2", padx=6
            )
            self._copy_btn.pack(side="right")
            self._copy_btn.bind("<Button-1>", lambda _e: self._copy_text())

        self._body = tk.Label(
            self._inner,
            text=self._full_text[:max_chars],
            fg=text_color,
            bg=bg_color,
            font=("Segoe UI", 9),
            wraplength=wrap_w,
            justify="left",
            anchor="w",
        )
        self._body.pack(anchor="w", pady=(5, 0))

        self.win.update_idletasks()
        import ctypes

        u32 = ctypes.windll.user32
        vl = int(u32.GetSystemMetrics(76))
        vt = int(u32.GetSystemMetrics(77))
        vw = int(u32.GetSystemMetrics(78)) or 1920
        vh = int(u32.GetSystemMetrics(79)) or 1080
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        px = int(max(vl + 12, min(vl + vw - w - 12, x + 16)))
        py = int(max(vt + 12, min(vt + vh - h - 12, y - h // 2)))
        hwnd = self.win.winfo_id()
        top_hwnd = u32.GetParent(hwnd) or hwnd
        if px < 0 or py < 0:
            u32.SetWindowPos(top_hwnd, -1, px, py, w, h, 0x0010 | 0x0001)
        else:
            self.win.geometry(f"+{px}+{py}")
        exclude_from_capture(top_hwnd)

    def _copy_text(self) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self._full_text)
            if self._copy_btn is not None:
                self._copy_btn.configure(text="Copied ✓")
                self.win.after(1500, lambda: self._copy_btn and self._copy_btn.configure(text="Copy"))
        except Exception:
            pass

    def apply_style(self, bg_color: str, text_color: str, accent_color: str, opacity: float) -> None:
        try:
            self.win.configure(bg=accent_color)
            self.win.attributes("-alpha", max(0.35, min(1.0, float(opacity))))
            for w in (self._inner, self._hdr):
                w.configure(bg=bg_color)
            self._badge.configure(fg=accent_color, bg=bg_color)
            self._close_btn.configure(bg=bg_color)
            if self._copy_btn is not None:
                self._copy_btn.configure(fg=accent_color, bg=bg_color)
            self._body.configure(fg=text_color, bg=bg_color)
        except Exception:
            pass

    def dismiss(self) -> None:
        cb = self._on_close
        self._on_close = None
        try:
            self.win.destroy()
        except Exception:
            pass
        if cb:
            cb(self)


class GuideInkOverlay:
    """Full virtual-desktop click-through Skydive teaching & annotation overlay."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._items: list[tuple[str, tuple]] = []
        self._notes: list[FloatingNoteCard] = []
        self._bg_color = PILL_BG
        self._text_color = TEXT_PRIMARY
        self._accent_color = GREEN
        self._opacity = 0.94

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

    def set_style(self, bg_color: str, text_color: str, accent_color: str, opacity: float) -> None:
        self._bg_color = bg_color or PILL_BG
        self._text_color = text_color or TEXT_PRIMARY
        self._accent_color = accent_color or GREEN
        self._opacity = max(0.35, min(1.0, float(opacity or 0.94)))
        for note in list(self._notes):
            note.apply_style(self._bg_color, self._text_color, self._accent_color, self._opacity)

    def _draw_label_pill(self, lx: float, ly: float, label: str) -> None:
        if not label:
            return
        tw = max(76, min(300, len(label) * 7 + 26))
        _rounded_rect(
            self.canvas,
            lx,
            ly,
            lx + tw,
            ly + 30,
            10,
            fill=self._bg_color,
            outline=self._accent_color,
            width=1.8,
        )
        self.canvas.create_text(
            lx + 12,
            ly + 15,
            text=label[:40],
            anchor="w",
            fill=self._text_color,
            font=("Segoe UI Semibold", 9),
        )

    def clear_annotations(self) -> None:
        self._items.clear()
        for note in list(self._notes):
            note.dismiss()
        self._notes.clear()
        try:
            self.canvas.delete("all")
            self.win.withdraw()
        except Exception:
            pass

    def clear(self) -> None:
        self.clear_annotations()

    def destroy(self) -> None:
        self.clear_annotations()
        try:
            self.win.destroy()
        except Exception:
            pass

    def show_note(self, x: float, y: float, text: str) -> FloatingNoteCard:
        def _rm(n: FloatingNoteCard) -> None:
            if n in self._notes:
                self._notes.remove(n)

        card = FloatingNoteCard(
            self.root,
            x,
            y,
            text,
            bg_color=self._bg_color,
            text_color=self._text_color,
            accent_color=self._accent_color,
            opacity=self._opacity,
            on_close=_rm,
        )
        self._notes.append(card)
        while len(self._notes) > 5:
            oldest = self._notes.pop(0)
            oldest.dismiss()
        return card

    def show_summary_card(self, title: str, text: str) -> FloatingNoteCard:
        """Display a sleek Skydive+ Floating Summary / Answer Card (with Copy & Dismiss) near top-right."""
        def _rm(n: FloatingNoteCard) -> None:
            if n in self._notes:
                self._notes.remove(n)

        sw = self.root.winfo_screenwidth() or 1920
        card = FloatingNoteCard(
            self.root,
            max(40, sw - 435),
            92,
            text,
            title=title or "FreeDive Summary",
            max_chars=1400,
            wrap_w=385,
            show_copy=True,
            bg_color=self._bg_color,
            text_color=self._text_color,
            accent_color=self._accent_color,
            opacity=max(0.92, self._opacity),
            on_close=_rm,
        )
        self._notes.append(card)
        while len(self._notes) > 4:
            oldest = self._notes.pop(0)
            oldest.dismiss()
        return card

    def draw_point(self, x: float, y: float, label: str = "") -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        r = 16
        self.canvas.create_oval(x - r, y - r, x + r, y + r, outline=self._accent_color, width=3)
        self.canvas.create_oval(x - 5, y - 5, x + 5, y + 5, fill=self._accent_color, outline="#FFFFFF", width=1.5)
        if label:
            self._draw_label_pill(x + 20, y - 16, label)

    def draw_circle(self, x: float, y: float, r: float, label: str = "") -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        rr = max(14.0, float(r))
        self.canvas.create_oval(x - rr - 3, y - rr - 3, x + rr + 3, y + rr + 3, outline="#14532D", width=2)
        self.canvas.create_oval(x - rr, y - rr, x + rr, y + rr, outline=self._accent_color, width=4)
        if label:
            self._draw_label_pill(x + rr + 10, y - 15, label)

    def highlight_bbox(self, x: float, y: float, w: float, h: float, label: str = "") -> None:
        self.win.deiconify()
        x, y = x - self._vx, y - self._vy
        pad = 4
        _rounded_rect(
            self.canvas,
            x - pad,
            y - pad,
            x + max(12.0, w) + pad,
            y + max(12.0, h) + pad,
            8,
            fill="",
            outline=self._accent_color,
            width=3.5,
        )
        if label:
            ly = y - 38 if y > 48 else y + max(12.0, h) + 10
            self._draw_label_pill(x, ly, label)

    def draw_highlight(self, x: float, y: float, w: float, h: float, label: str = "") -> None:
        self.highlight_bbox(x, y, w, h, label=label)

    def draw_arrow(self, x1: float, y1: float, x2: float, y2: float, label: str = "") -> None:
        self.win.deiconify()
        x1, y1, x2, y2 = x1 - self._vx, y1 - self._vy, x2 - self._vx, y2 - self._vy
        self.canvas.create_line(
            x1, y1, x2, y2, fill=self._accent_color, width=4, arrow=tk.LAST, arrowshape=(14, 18, 6)
        )
        if label:
            self._draw_label_pill(x1 - 10, y1 - 34, label)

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
    """Customizable floating on-screen text reply card (Skydive-style non-blocking feedback)."""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self._hide_after: str | None = None
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=PILL_BORDER)
        self.win.withdraw()

        self._inner = tk.Frame(self.win, bg=PILL_BG, padx=14, pady=10)
        self._inner.pack(padx=1, pady=1)

        self._hdr = tk.Frame(self._inner, bg=PILL_BG)
        self._hdr.pack(fill="x")
        self._brand_lbl = tk.Label(self._hdr, text="● FreeDive", fg=CORAL, bg=PILL_BG, font=("Segoe UI Semibold", 9))
        self._brand_lbl.pack(side="left")
        self._close_btn = tk.Label(self._hdr, text="✕", fg=TEXT_MUTED, bg=PILL_BG, font=("Segoe UI", 9), cursor="hand2")
        self._close_btn.pack(side="right")
        self._close_btn.bind("<Button-1>", lambda _e: self.hide())

        self.msg_lbl = tk.Label(
            self._inner,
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

    def set_style(self, bg_color: str, text_color: str, accent_color: str, opacity: float) -> None:
        bg = bg_color or PILL_BG
        fg = text_color or TEXT_PRIMARY
        ac = accent_color or CORAL
        try:
            self.win.configure(bg=ac)
            self.win.attributes("-alpha", max(0.35, min(1.0, float(opacity or 0.94))))
            self._inner.configure(bg=bg)
            self._hdr.configure(bg=bg)
            self._brand_lbl.configure(fg=ac, bg=bg)
            self._close_btn.configure(bg=bg)
            self.msg_lbl.configure(fg=fg, bg=bg)
        except Exception:
            pass

    def show(self, text: str, duration_ms: int = 9000, *, avoid_popover: bool = True) -> None:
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
        ty = wb - h - 20
        # Position cleanly above popover when popover is visible so they never overlap!
        if avoid_popover:
            try:
                if self.root.state() != "withdrawn":
                    py = self.root.winfo_y()
                    if py > wt + h + 24:
                        ty = py - h - 12
            except Exception:
                pass
        self.win.geometry(f"+{wr - w - 20}+{ty}")
        self.win.deiconify()
        self._hide_after = self.root.after(duration_ms, self.hide)

    def hide(self) -> None:
        self.win.withdraw()

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class ConfirmPill:
    """High-stakes confirmation banner supporting Click, Enter/Esc keys, AND voice Yes/No approval."""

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
        self.win.bind("<Return>", lambda _e: self._resolve(True))
        self.win.bind("<Escape>", lambda _e: self._resolve(False))

        frame = tk.Frame(self.win, bg=PILL_BG, padx=14, pady=10)
        frame.pack(padx=1, pady=1)

        tk.Label(
            frame,
            text="⚠ High-Stakes Action — Confirm to Proceed",
            fg=AMBER,
            bg=PILL_BG,
            font=("Segoe UI Semibold", 8),
        ).pack(anchor="w")

        self.title_lbl = tk.Label(frame, text="", fg=TEXT_PRIMARY, bg=PILL_BG, font=("Segoe UI Semibold", 10))
        self.title_lbl.pack(anchor="w", pady=(2, 0))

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
            text='Approve (Enter / "Yes")',
            bg=CORAL,
            fg="#052E16",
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
            text="Cancel (Esc)",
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

    @property
    def active(self) -> bool:
        return self._callback is not None

    def resolve_external(self, allowed: bool) -> bool:
        """Resolve an active confirmation from voice ('yes'/'confirm'/'no'/'cancel') or text."""
        if self._callback is None:
            return False
        self._resolve(allowed)
        return True

    def ask(self, action_text: str, reason: str, callback: Callable[[bool], None], timeout_s: int = 30) -> None:
        self._callback = callback
        self._remaining = timeout_s
        self.title_lbl.configure(text=action_text)
        self.reason_lbl.configure(text=f"{reason} — click Approve, press Enter, or say \"Yes\".")
        self._update_timer_label()
        self.win.update_idletasks()
        wl, wt, wr, wb = get_work_area()
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        self.win.geometry(f"+{wr - w - 24}+{max(wt + 40, wb - h - 380)}")
        self.win.deiconify()
        self.win.lift()
        try:
            self.win.focus_force()
        except Exception:
            pass
        self._schedule_tick()

    def destroy(self) -> None:
        self._resolve(False)
        try:
            self.win.destroy()
        except Exception:
            pass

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
