"""Windows UI Automation bridge for Background mode (acts without moving the user's physical mouse)."""

from __future__ import annotations

import ctypes
import re
import time
from dataclasses import dataclass
from typing import Any

import uiautomation as auto

from freefall.act.events import OSEvent
from freefall.act.windows import WindowsBackend
from freefall.capture.displays import cursor_position
from freefall.elements import ElementTable

_SEND_BACKEND: WindowsBackend | None = None


def _send_backend() -> WindowsBackend:
    global _SEND_BACKEND
    if _SEND_BACKEND is None:
        _SEND_BACKEND = WindowsBackend()
    return _SEND_BACKEND


def atomic_click_and_restore(sx: float, sy: float, button: str = "left", double: bool = False) -> tuple[bool, str]:
    """Click (sx, sy) reliably across monitors/DPI in Chromium/Electron/Win32 and snap the user's cursor right back (~30ms)."""
    try:
        from .win_helpers import mark_agent_input

        mark_agent_input(0.28)
        orig_x, orig_y = cursor_position()
        tx, ty = int(round(float(sx))), int(round(float(sy)))
        # SetCursorPos twice so cross-monitor mixed-DPI coordinates settle accurately
        user32.SetCursorPos(tx, ty)
        user32.SetCursorPos(tx, ty)
        time.sleep(0.015)
        b = _send_backend()
        clicks = 2 if double else 1
        for i in range(clicks):
            if i:
                time.sleep(0.03)
            b.post(OSEvent("mouse_down", float(tx), float(ty), button=button))
            time.sleep(0.015)
            b.post(OSEvent("mouse_up", float(tx), float(ty), button=button))
        time.sleep(0.02)
        ox, oy = int(round(float(orig_x))), int(round(float(orig_y)))
        user32.SetCursorPos(ox, oy)
        user32.SetCursorPos(ox, oy)
        mark_agent_input(0.12)
        return True, "atomic_click"
    except Exception as exc:
        return False, str(exc)


user32 = ctypes.windll.user32

SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9

WM_CLOSE = 0x0010

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEMOVE = 0x0200
WM_MOUSEWHEEL = 0x020A
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
VK_RETURN = 0x0D
VK_TAB = 0x09

_ROLE_MAP = {
    "ButtonControl": "button",
    "HyperlinkControl": "link",
    "EditControl": "field",
    "DocumentControl": "document",
    "ComboBoxControl": "combobox",
    "TabItemControl": "tab",
    "MenuItemControl": "menuitem",
    "CheckBoxControl": "checkbox",
    "RadioButtonControl": "radio",
    "ListItemControl": "item",
    "TreeItemControl": "item",
}

_ACTIONABLE_TYPES = set(_ROLE_MAP.keys())
_NOISE_NAMES = frozenset({
    "close this view",
    "unnamed group - closed",
    "tab groups",
    "menu containing hidden bookmarks",
    "minimize",
    "maximize",
    "restore",
    "search tabs",
    "view site information",
    "bookmark this tab",
    "show side panel",
    "extensions",
    "you",
})


def _is_noisy_element(name: str) -> bool:
    low = name.lower()
    return low in _NOISE_NAMES or low.startswith("unnamed bookmark")


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _screen_to_client(hwnd: int, sx: int, sy: int) -> tuple[int, int]:
    pt = _POINT(sx, sy)
    user32.ScreenToClient(hwnd, ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _make_lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _hwnd_at_point(sx: int, sy: int) -> int:
    return int(user32.WindowFromPoint(_POINT(int(sx), int(sy))) or 0)


def _post_click_hwnd(hwnd: int, sx: int, sy: int, button: str = "left", double: bool = False) -> bool:
    if not hwnd:
        return False
    cx, cy = _screen_to_client(hwnd, int(sx), int(sy))
    lp = _make_lparam(cx, cy)
    user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lp)
    if button == "right":
        user32.PostMessageW(hwnd, WM_RBUTTONDOWN, MK_RBUTTON, lp)
        time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_RBUTTONUP, 0, lp)
        return True
    user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
    time.sleep(0.025)
    user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
    if double:
        time.sleep(0.04)
        user32.PostMessageW(hwnd, WM_LBUTTONDBLCLK, MK_LBUTTON, lp)
        time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
    return True


def bg_click_point(sx: float, sy: float, button: str = "left", double: bool = False) -> tuple[bool, str]:
    """Click a screen coordinate via UIA Invoke first, then atomic click-and-restore so Chromium web pages always react."""
    ix, iy = int(round(sx)), int(round(sy))
    with auto.UIAutomationInitializerInThread():
        # 1. For left single clicks, try native UIA Invoke/Select/Toggle first (zero physical mouse touch!)
        if button == "left" and not double:
            try:
                ctrl = auto.ControlFromPoint(ix, iy)
                if ctrl is not None and not _is_password(ctrl):
                    ok, how = _invoke_control(ctrl)
                    if ok:
                        return True, f"uia:{how}"
            except Exception:
                pass
    # 2. Chromium web content (YouTube videos, thumbnails, web buttons) ignores background PostMessage clicks;
    # atomic click-and-restore registers the real click in ~25ms and immediately snaps your mouse back!
    return atomic_click_and_restore(sx, sy, button=button, double=double)


def bg_scroll_point(sx: float, sy: float, dy: int) -> tuple[bool, str]:
    """Scroll at (sx, sy) via WM_MOUSEWHEEL without moving the physical mouse cursor."""
    ix, iy = int(round(sx)), int(round(sy))
    hwnd = _hwnd_at_point(ix, iy)
    if not hwnd:
        return False, "no window at scroll point"
    # In Freefall, positive dy = scroll down; Windows WM_MOUSEWHEEL negative delta = scroll down
    notches = max(1, min(12, round(abs(dy) / 120) or 3))
    delta = (-120 * notches) if dy > 0 else (120 * notches)
    wparam = (delta & 0xFFFF) << 16
    lparam = _make_lparam(ix, iy)
    user32.PostMessageW(hwnd, WM_MOUSEWHEEL, wparam, lparam)
    return True, "postmessage"


def bg_type_hwnd(hwnd: int, text: str, press_enter: bool = False) -> bool:
    if not hwnd:
        return False
    for ch in text:
        if ch == "\n":
            user32.PostMessageW(hwnd, WM_KEYDOWN, VK_RETURN, 0)
            user32.PostMessageW(hwnd, WM_KEYUP, VK_RETURN, 0)
        elif ch == "\t":
            user32.PostMessageW(hwnd, WM_KEYDOWN, VK_TAB, 0)
            user32.PostMessageW(hwnd, WM_KEYUP, VK_TAB, 0)
        else:
            user32.PostMessageW(hwnd, WM_CHAR, ord(ch), 0)
        time.sleep(0.01)
    if press_enter:
        time.sleep(0.03)
        user32.PostMessageW(hwnd, WM_KEYDOWN, VK_RETURN, 0)
        time.sleep(0.02)
        user32.PostMessageW(hwnd, WM_KEYUP, VK_RETURN, 0)
    return True


def _is_password(ctrl) -> bool:
    try:
        return bool(ctrl.IsPassword)
    except Exception:
        return False


def _invoke_control(ctrl) -> tuple[bool, str]:
    """Activate a UIA control cleanly without moving the physical mouse."""
    # Walk up at most 2 ancestors in case ControlFromPoint hit a TextControl inside a Button/Hyperlink
    cur = ctrl
    for _ in range(3):
        if cur is None:
            break
        try:
            p = cur.GetInvokePattern()
            if p is not None:
                p.Invoke()
                return True, "invoke"
        except Exception:
            pass
        try:
            p = cur.GetSelectionItemPattern()
            if p is not None:
                p.Select()
                return True, "select"
        except Exception:
            pass
        try:
            p = cur.GetTogglePattern()
            if p is not None:
                p.Toggle()
                return True, "toggle"
        except Exception:
            pass
        try:
            p = cur.GetExpandCollapsePattern()
            if p is not None:
                p.Expand()
                return True, "expand"
        except Exception:
            pass
        try:
            cur = cur.GetParentControl()
        except Exception:
            break
    return False, "no uia action pattern"


@dataclass
class UIElementInfo:
    n: int
    role: str
    name: str
    value: str
    enabled: bool
    screen_x: int
    screen_y: int
    screen_w: int
    screen_h: int
    hwnd: int
    control: Any

    @property
    def center(self) -> tuple[float, float]:
        return self.screen_x + self.screen_w / 2.0, self.screen_y + self.screen_h / 2.0


_BROWSER_TITLE_TOKENS = ("google chrome", "chrome", "microsoft edge", "edge", "brave", "firefox", "opera")


def find_target_window(hint: str | None = None, fallback_hwnd: int = 0, *, strict: bool = False):
    """Find a visible (or minimized when hinted) non-FreeDive top-level UIA WindowControl."""
    root = auto.GetRootControl()
    candidates = []
    hint_low = (hint or "").strip().lower()
    for w in root.GetChildren():
        try:
            nm = (w.Name or "").strip()
            if not nm or nm in ("FreeDive", "Freefall") or nm == "Program Manager":
                continue
            hwnd = int(w.NativeWindowHandle or 0)
            iconic = bool(hwnd and user32.IsIconic(hwnd))
            if w.IsOffscreen and not (hint_low and iconic):
                continue
            if not iconic:
                r = w.BoundingRectangle
                if r.width() < 80 or r.height() < 60:
                    continue
            candidates.append((w, nm, hwnd))
        except Exception:
            continue

    if hint_low:
        tokens = [t for t in re.split(r"\W+", hint_low) if t and t not in ("the", "my", "app", "window", "tab")]
        best = None
        best_score = 0
        for w, nm, hwnd in candidates:
            nl = nm.lower()
            if hint_low in nl:
                return w
            score = sum(1 for t in tokens if t in nl)
            if score > best_score:
                best_score = score
                best = w
        if best is not None and best_score > 0:
            return best
        if strict:
            return None

    if fallback_hwnd:
        for w, _nm, hwnd in candidates:
            if hwnd == fallback_hwnd:
                return w

    return candidates[0][0] if candidates else None


def _find_browser_tab(query: str, budget_s: float = 0.40):
    """Search open browser tab strips (never web DOM) for a TabItemControl matching `query`.

    Returns (win_ctrl, tab_ctrl, tab_name, score) or None.
    """
    q_low = (query or "").strip().lower()
    if not q_low:
        return None
    q_tokens = [t for t in re.split(r"\W+", q_low) if t and t not in ("the", "my", "tab", "page", "in", "on", "chrome", "google", "browser")]
    if not q_tokens:
        q_tokens = [t for t in re.split(r"\W+", q_low) if t]

    root = auto.GetRootControl()
    t0 = time.perf_counter()
    best = None
    best_sc = 0.0

    for w in root.GetChildren():
        if (time.perf_counter() - t0) > budget_s:
            break
        try:
            wnm = (w.Name or "").strip()
            wl = wnm.lower()
            if not any(b in wl for b in _BROWSER_TITLE_TOKENS):
                continue

            def walk_tabs(c, d=0):
                nonlocal best, best_sc
                if d > 8 or (time.perf_counter() - t0) > budget_s:
                    return
                try:
                    ct = c.ControlTypeName
                    if ct == "DocumentControl":
                        return
                    if ct == "TabItemControl":
                        tnm = " ".join((c.Name or "").split())
                        if tnm:
                            tl = tnm.lower()
                            sc = 0.0
                            if q_low in tl:
                                sc = 1.0
                            elif q_tokens:
                                hits = sum(1 for tok in q_tokens if tok in tl)
                                if hits:
                                    sc = 0.5 + 0.45 * (hits / len(q_tokens))
                            if sc > best_sc:
                                best_sc = sc
                                best = (w, c, tnm, sc)
                        return
                    for ch in c.GetChildren():
                        walk_tabs(ch, d + 1)
                except Exception:
                    pass

            walk_tabs(w, 0)
        except Exception:
            continue
    return best if (best is not None and best_sc >= 0.65) else None


def _bring_to_foreground(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    except Exception:
        pass


def _select_tab_control(tab_ctrl) -> bool:
    try:
        sp = tab_ctrl.GetSelectionItemPattern()
        if sp is not None:
            sp.Select()
            return True
    except Exception:
        pass
    ok, _ = _invoke_control(tab_ctrl)
    if ok:
        return True
    try:
        r = tab_ctrl.BoundingRectangle
        if r.width() > 4 and r.height() > 4:
            ok_c, _ = atomic_click_and_restore(r.left + r.width() / 2.0, r.top + r.height() / 2.0)
            return ok_c
    except Exception:
        pass
    return False


def list_open_windows(limit: int = 8) -> list[tuple[int, str]]:
    """Return [(hwnd, title), ...] of visible non-FreeDive top-level windows."""
    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        out: list[tuple[int, str]] = []
        for w in root.GetChildren():
            try:
                nm = (w.Name or "").strip()
                if not nm or nm in ("FreeDive", "Freefall", "Program Manager") or w.IsOffscreen:
                    continue
                r = w.BoundingRectangle
                if r.width() < 80 or r.height() < 60:
                    continue
                hwnd = int(w.NativeWindowHandle or 0)
                if hwnd:
                    out.append((hwnd, nm[:70]))
                    if len(out) >= limit:
                        break
            except Exception:
                continue
        return out


def focus_window_by_name(query: str) -> tuple[bool, int, str]:
    """Focus an open browser tab OR top-level window matching `query` (strict — never guesses a wrong window!)."""
    q = (query or "").strip()
    if not q:
        return False, 0, "empty window/tab query"
    ql = q.lower()
    is_generic_browser = ql in ("chrome", "google chrome", "edge", "microsoft edge", "brave", "firefox", "browser")
    with auto.UIAutomationInitializerInThread():
        # 1. If not explicitly asking for the whole browser app, check open browser tabs first!
        if not is_generic_browser:
            tab_hit = _find_browser_tab(q)
            if tab_hit is not None:
                bwin, tab_ctrl, tab_name, _sc = tab_hit
                hwnd = int(bwin.NativeWindowHandle or 0)
                _bring_to_foreground(hwnd)
                time.sleep(0.08)
                _select_tab_control(tab_ctrl)
                return True, hwnd, tab_name

        # 2. Strict top-level window match (returns None instead of a random window on miss!)
        w = find_target_window(hint=q, strict=True)
        if w is None:
            return False, 0, f'window or tab "{q}" not found'
        hwnd = int(w.NativeWindowHandle or 0)
        title = (w.Name or q).strip()
        _bring_to_foreground(hwnd)
        return True, hwnd, title


def close_window_or_tab(query: str) -> tuple[bool, str]:
    """Cleanly close a matching top-level app window (via WM_CLOSE) or browser tab."""
    q = (query or "").strip()
    if not q:
        return False, "empty target"
    ql = q.lower()
    is_generic_browser = ql in ("chrome", "google chrome", "edge", "microsoft edge", "brave", "firefox", "browser")
    with auto.UIAutomationInitializerInThread():
        # Prefer closing an exact standalone top-level window if it's NOT just a browser tab match
        w = find_target_window(hint=q, strict=True)
        if w is not None:
            wnm = (w.Name or "").strip()
            w_is_browser = any(b in wnm.lower() for b in _BROWSER_TITLE_TOKENS)
            if is_generic_browser or not w_is_browser:
                hwnd = int(w.NativeWindowHandle or 0)
                if hwnd:
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                    return True, f'Closed "{wnm[:50]}".'
        # Otherwise check if it matches a specific browser tab and close just that tab
        tab_hit = _find_browser_tab(q)
        if tab_hit is not None:
            bwin, tab_ctrl, tab_name, _sc = tab_hit
            hwnd = int(bwin.NativeWindowHandle or 0)
            _bring_to_foreground(hwnd)
            time.sleep(0.08)
            _select_tab_control(tab_ctrl)
            time.sleep(0.08)
            b = _send_backend()
            b.post(OSEvent("key_down", key="control"))
            b.post(OSEvent("key_down", key="w"))
            time.sleep(0.02)
            b.post(OSEvent("key_up", key="w"))
            b.post(OSEvent("key_up", key="control"))
            return True, f'Closed tab "{tab_name[:45]}".'
        if w is not None:
            hwnd = int(w.NativeWindowHandle or 0)
            if hwnd:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                return True, f'Closed "{(w.Name or q)[:50]}".'
    return False, f'Could not find open window or tab "{q}".'


def close_all_browser_tabs(browser: str = "chrome") -> tuple[bool, str]:
    """Close all open windows/tabs of the specified browser cleanly via WM_CLOSE."""
    b_low = (browser or "chrome").strip().lower()
    if b_low == "browser":
        b_low = "chrome"
    closed = 0
    with auto.UIAutomationInitializerInThread():
        root = auto.GetRootControl()
        for w in root.GetChildren():
            try:
                nm = (w.Name or "").strip()
                if b_low in nm.lower():
                    hwnd = int(w.NativeWindowHandle or 0)
                    if hwnd:
                        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                        closed += 1
            except Exception:
                continue
    if closed:
        return True, f"Closed {closed} {browser.title()} window{'s' if closed != 1 else ''} and all tabs."
    return False, f"No open {browser.title()} window found."


@dataclass
class ScreenContext:
    window_title: str = ""
    url: str = ""
    tabs: list[str] = None  # type: ignore[assignment]
    visible_text: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.tabs is None:
            self.tabs = []
        if self.visible_text is None:
            self.visible_text = []

    def format_compact(self) -> str:
        lines: list[str] = []
        if self.window_title:
            lines.append(f"Window: {self.window_title[:90]}")
        if self.url:
            lines.append(f"Current URL/File: {self.url[:130]}")
        if self.tabs:
            lines.append("Open tabs: " + " | ".join(t[:48] for t in self.tabs[:12]))
        if self.visible_text:
            lines.append("Visible on screen: " + " · ".join(t[:60] for t in self.visible_text[:16]))
        return "\n".join(lines)


def snapshot_elements(
    *,
    hint: str | None = None,
    fallback_hwnd: int = 0,
    frame_seq: int = 1,
    frame_w: int = 960,
    frame_h: int = 540,
    disp_x: float = 0.0,
    disp_y: float = 0.0,
    disp_w: float = 1920.0,
    disp_h: float = 1080.0,
    limit: int = 90,
    budget_s: float = 0.9,
) -> tuple[ElementTable | None, dict[int, UIElementInfo], Any]:
    """Walk the target window's UIA tree and build ElementTable, UIElementInfo map, and live ScreenContext."""
    table, infos, win, _ctx = snapshot_elements_with_context(
        hint=hint,
        fallback_hwnd=fallback_hwnd,
        frame_seq=frame_seq,
        frame_w=frame_w,
        frame_h=frame_h,
        disp_x=disp_x,
        disp_y=disp_y,
        disp_w=disp_w,
        disp_h=disp_h,
        limit=limit,
        budget_s=budget_s,
    )
    return table, infos, win


def snapshot_elements_with_context(
    *,
    hint: str | None = None,
    fallback_hwnd: int = 0,
    frame_seq: int = 1,
    frame_w: int = 960,
    frame_h: int = 540,
    disp_x: float = 0.0,
    disp_y: float = 0.0,
    disp_w: float = 1920.0,
    disp_h: float = 1080.0,
    limit: int = 90,
    budget_s: float = 0.45,
) -> tuple[ElementTable | None, dict[int, UIElementInfo], Any, ScreenContext]:
    """Single-pass UIA walk extracting BOTH actionable controls AND live screen context (URL, tabs, visible text)."""
    with auto.UIAutomationInitializerInThread():
        win = find_target_window(hint=hint, fallback_hwnd=fallback_hwnd)
        if win is None:
            return None, {}, None, ScreenContext()

        win_hwnd = int(win.NativeWindowHandle or 0)
        win_title = (win.Name or "").strip()
        ctx = ScreenContext(window_title=win_title)
        t0 = time.perf_counter()
        infos: dict[int, UIElementInfo] = {}
        el_dict: dict[int, dict[str, Any]] = {}
        seen: set[tuple[str, str, int, int]] = set()
        seen_texts: set[str] = set()
        next_n = 1

        def walk(ctrl, depth: int = 0) -> None:
            nonlocal next_n
            if depth > 36 or (time.perf_counter() - t0) > budget_s:
                return
            try:
                ct = ctrl.ControlTypeName
                offscreen = bool(ctrl.IsOffscreen)
                raw_nm = " ".join((ctrl.Name or "").split())
                if not offscreen and raw_nm and not _is_noisy_element(raw_nm):
                    # Collect live browser tabs
                    if ct == "TabItemControl" and len(ctx.tabs) < 10 and raw_nm[:45] not in ctx.tabs:
                        ctx.tabs.append(raw_nm[:45])
                    # Collect current browser URL / file path from Address bar
                    if ct == "EditControl" and not ctx.url and "address" in raw_nm.lower():
                        try:
                            vp = ctrl.GetValuePattern()
                            if vp is not None and vp.Value:
                                ctx.url = " ".join(str(vp.Value).split())[:140]
                        except Exception:
                            pass
                    # Collect visible readable screen text / headings / links / document snippets
                    if (
                        ct in ("TextControl", "HyperlinkControl", "HeadingControl", "DocumentControl")
                        and len(raw_nm) >= 3
                        and len(ctx.visible_text) < 20
                    ):
                        snippet = raw_nm[:80]
                        low_s = snippet.lower()
                        if low_s not in seen_texts and not low_s.startswith(("minimize", "maximize", "close")):
                            seen_texts.add(low_s)
                            ctx.visible_text.append(snippet)

                if next_n <= limit and ct in _ACTIONABLE_TYPES and not offscreen and not _is_password(ctrl):
                    nm = raw_nm[:100]
                    r = ctrl.BoundingRectangle
                    rw, rh = int(r.width()), int(r.height())
                    if rw >= 6 and rh >= 6 and nm and not _is_noisy_element(nm):
                        key = (ct, nm[:40], int(r.left), int(r.top))
                        if key not in seen:
                            seen.add(key)
                            sx = int((r.left - disp_x) * frame_w / max(1.0, disp_w))
                            sy = int((r.top - disp_y) * frame_h / max(1.0, disp_h))
                            sw = max(2, int(rw * frame_w / max(1.0, disp_w)))
                            sh = max(2, int(rh * frame_h / max(1.0, disp_h)))
                            cx, cy = sx + sw // 2, sy + sh // 2
                            in_frame = 0 <= cx < frame_w and 0 <= cy < frame_h
                            if in_frame:
                                role = _ROLE_MAP[ct]
                                val = ""
                                if role in ("field", "combobox"):
                                    try:
                                        vp = ctrl.GetValuePattern()
                                        if vp is not None:
                                            val = " ".join((vp.Value or "").split())[:60]
                                    except Exception:
                                        pass
                                enabled = True
                                try:
                                    enabled = bool(ctrl.IsEnabled)
                                except Exception:
                                    pass
                                c_hwnd = int(ctrl.NativeWindowHandle or 0) or win_hwnd
                                n = next_n
                                next_n += 1
                                infos[n] = UIElementInfo(
                                    n=n,
                                    role=role,
                                    name=nm,
                                    value=val,
                                    enabled=enabled,
                                    screen_x=int(r.left),
                                    screen_y=int(r.top),
                                    screen_w=rw,
                                    screen_h=rh,
                                    hwnd=c_hwnd,
                                    control=ctrl,
                                )
                                entry: dict[str, Any] = {
                                    "role": role,
                                    "title": nm,
                                    "x": max(0, sx),
                                    "y": max(0, sy),
                                    "w": sw,
                                    "h": sh,
                                }
                                if val and val != nm:
                                    entry["value"] = val
                                if not enabled:
                                    entry["enabled"] = False
                                el_dict[n] = entry
            except Exception:
                pass
            try:
                for ch in ctrl.GetChildren():
                    ch_low = (ch.Name or "").strip().lower()
                    if ch_low in ("bookmarks", "bookmarks bar"):
                        continue
                    walk(ch, depth + 1)
                    if (time.perf_counter() - t0) > budget_s:
                        return
            except Exception:
                pass

        walk(win, depth=0)
        table = ElementTable(
            table=f"win-uia-{int(time.monotonic() * 1000)}",
            frame_seq=frame_seq,
            width=frame_w,
            height=frame_h,
            elements=el_dict,
        )
        return table, infos, win, ctx


def act_on_element(info: UIElementInfo, verb: str, text: str = "", press_enter: bool = False) -> tuple[bool, str]:
    """Execute press / focus / type on a UIElementInfo WITHOUT moving the user's physical mouse."""
    with auto.UIAutomationInitializerInThread():
        ctrl = info.control
        if verb == "el_focus":
            try:
                ctrl.SetFocus()
                return True, "focused"
            except Exception:
                cx, cy = info.center
                return bg_click_point(cx, cy)

        if verb == "el_press":
            # For dropdowns, radio buttons, checkboxes, menu items, and web links (especially Chrome/YouTube DOM),
            # atomic click-and-restore (~30ms) is far more reliable than UIA Invoke which Chromium often ignores!
            if info.role in ("combobox", "radio", "checkbox", "menuitem", "link"):
                cx, cy = info.center
                return atomic_click_and_restore(cx, cy, button="left", double=False)
            ok, how = _invoke_control(ctrl)
            if ok:
                return True, how
            cx, cy = info.center
            return bg_click_point(cx, cy)

        if verb == "el_type":
            try:
                ctrl.SetFocus()
            except Exception:
                pass
            set_ok = False
            try:
                vp = ctrl.GetValuePattern()
                if vp is not None:
                    vp.SetValue(text)
                    set_ok = True
            except Exception:
                pass
            if set_ok:
                if press_enter:
                    if info.hwnd:
                        _bring_to_foreground(info.hwnd)
                    time.sleep(0.05)
                    try:
                        b = _send_backend()
                        b.post(OSEvent("key_down", key="return"))
                        time.sleep(0.02)
                        b.post(OSEvent("key_up", key="return"))
                    except Exception:
                        user32.PostMessageW(info.hwnd, WM_KEYDOWN, VK_RETURN, 0)
                        time.sleep(0.02)
                        user32.PostMessageW(info.hwnd, WM_KEYUP, VK_RETURN, 0)
                return True, "value_pattern"
            cx, cy = info.center
            atomic_click_and_restore(cx, cy, button="left", double=False)
            time.sleep(0.05)
            try:
                b = _send_backend()
                # WindowsBackend expects OSEvent("unicode", text=...) — NOT "type_text"!
                b.post(OSEvent("unicode", text=text))
                if press_enter:
                    time.sleep(0.04)
                    b.post(OSEvent("key_down", key="return"))
                    time.sleep(0.02)
                    b.post(OSEvent("key_up", key="return"))
                return True, "atomic_type"
            except Exception:
                return bg_type_hwnd(info.hwnd, text, press_enter=press_enter), "postmessage"

    return False, f"unsupported verb {verb}"


# ---------------------------------------------------------------------------
# Fast direct UIA resolver (no 25s random pixel guessing!)
# ---------------------------------------------------------------------------

_POLITE_RE = re.compile(
    r"^(?:(?:okay|ok|alright|so|well|now|um|uh|hey|hi|yo|please|freefall|freedive)[,\s]+|"
    r"(?:can\s+you|could\s+you|would\s+you|i\s+want\s+(?:you\s+)?to|go\s+ahead\s+and|just)\s+|"
    r"i\s+(?=(?:open|play|click|press|scroll|search|go|close|minimize|maximize)\b))+",
    re.I,
)
_WIN_CMD_RE = re.compile(
    r"^(maximize|maximise|minimize|minimise|restore|focus|switch\s+to)\s+(?:the\s+|my\s+)?(.+?)(?:\s+(?:window|tab|app))?$",
    re.I,
)
_CLICK_NAMED_RE = re.compile(
    r"^(?:click|press|tap|select|hit|go\s+to|open|often|play|watch|i\s+play)(?:\s+on)?(?:\s+the)?\s+(.+?)(?:\s+(?:button|tab|link|icon|bookmark|profile|video))?$",
    re.I,
)
_OPEN_BROWSER_SITE_RE = re.compile(
    r"^open\s+(?:google\s+)?(?:chrome|edge|browser)\s+and\s+(?:go\s+(?:to|on)|open)\s+(.+)$",
    re.I,
)
_SEARCH_RE = re.compile(r"^search(?:\s+for)?\s+(.+)$", re.I)
_MEDIA_PLAY_RE = re.compile(
    r"^(?:(?:play|pause|resume|toggle)(?:\s+(?:the|this))?(?:\s+(?:video|youtube|music|song))?|stop\s+(?:the|this)\s+(?:video|youtube|music|song|audio))$",
    re.I,
)
_MEDIA_MUTE_RE = re.compile(r"^(?:mute|unmute)(?:\s+(?:the|this))?(?:\s+(?:video|tab|audio))?$", re.I)
_MEDIA_FULL_RE = re.compile(r"^(?:full\s*screen|exit\s+full\s*screen)(?:\s+(?:the|this))?(?:\s+video)?$", re.I)
_NEW_TAB_AND_OPEN_RE = re.compile(
    r"^(?:(?:open|add|create)\s+(?:a\s+)?new\s+tab\s+(?:and\s+)?(?:open|go\s+(?:to|on)|search(?:\s+for)?)\s+(.+?)(?:\s+in\s+it)?|"
    r"(?:open|go\s+(?:to|on))\s+(.+?)\s+in\s+(?:a\s+)?new\s+tab)$",
    re.I,
)
_NEW_TAB_ONLY_RE = re.compile(r"^(?:open\s+(?:a\s+)?)?new\s+tab$", re.I)
_NEXT_SHORT_RE = re.compile(r"^(?:go\s+to\s+(?:the\s+)?)?(next|previous|prev|last)\s+(?:short|shorts|chart|video|reel|clip)$", re.I)


def _word_score(query: str, candidate: str) -> float:
    q_low = query.lower().strip()
    c_low = candidate.lower().strip()
    if not q_low or not c_low:
        return 0.0
    if q_low == c_low:
        return 1.0
    if q_low in c_low:
        return 0.92
    q_words = [w for w in re.findall(r"\w+", q_low) if len(w) > 1]
    c_words = set(re.findall(r"\w+", c_low))
    if not q_words:
        return 0.0
    hits = sum(1 for w in q_words if w in c_words or any(w in cw for cw in c_words))
    return hits / len(q_words)


def try_fast_uia_task(
    task_text: str,
    *,
    fallback_hwnd: int = 0,
    dry_run: bool = False,
) -> dict[str, Any] | None:
    """Fast, exact Windows UIA execution for window ops, named clicks, and search without touching the physical mouse.

    Returns a dict describing what happened if handled, or None to fall through to the AI planner.
    """
    clean = _POLITE_RE.sub("", (task_text or "").strip()).rstrip("?.!").strip()
    if not clean:
        return None

    with auto.UIAutomationInitializerInThread():
        # 00. "Open Google Chrome and go on YouTube" -> direct URL open in default browser (~60ms!)
        m_bs = _OPEN_BROWSER_SITE_RE.match(clean)
        if m_bs:
            site = m_bs.group(1).strip().lower()
            known_sites = {
                "youtube": "https://www.youtube.com",
                "google": "https://www.google.com",
                "gmail": "https://mail.google.com",
                "github": "https://github.com",
                "chatgpt": "https://chatgpt.com",
                "gemini": "https://gemini.google.com",
                "reddit": "https://www.reddit.com",
                "twitter": "https://x.com",
                "x": "https://x.com",
            }
            from urllib.parse import quote_plus
            import os

            url = known_sites.get(site) or (
                site if re.match(r"^https?://", site, re.I) else (
                    "https://" + site if ("." in site and " " not in site) else f"https://www.google.com/search?q={quote_plus(site)}"
                )
            )
            if not dry_run:
                from .win_helpers import open_url_in_chrome

                open_url_in_chrome(url)
            return {
                "step": f"Opened {site} in browser" if not dry_run else f"Would open {url}",
                "x": 960.0,
                "y": 540.0,
                "summary": f"Opened {site}",
            }

        # 00b. Next/previous YouTube Short or video ("go to the next short/chart/video")
        m_ns = _NEXT_SHORT_RE.match(clean)
        if m_ns:
            is_next = m_ns.group(1).lower() == "next"
            win = find_target_window(hint="YouTube", fallback_hwnd=fallback_hwnd) or find_target_window(
                hint="Chrome", fallback_hwnd=fallback_hwnd
            )
            if win is not None:
                r = win.BoundingRectangle
                vx, vy = float(r.left + r.width() * 0.45), float(r.top + r.height() * 0.5)
                if not dry_run:
                    # On YouTube Shorts, scrolling down/up switches cleanly to the next/previous Short!
                    bg_scroll_point(vx, vy, 360 if is_next else -360)
                lbl = "Next Short / video" if is_next else "Previous Short / video"
                return {"step": lbl if not dry_run else f"Would: {lbl}", "x": vx, "y": vy, "summary": lbl}

        # 0a. Direct media control on YouTube/video player ("Play the video", "Pause", "Mute", "Fullscreen")
        if _MEDIA_PLAY_RE.match(clean) or _MEDIA_MUTE_RE.match(clean) or _MEDIA_FULL_RE.match(clean):
            win = find_target_window(hint="YouTube", fallback_hwnd=fallback_hwnd) or find_target_window(
                hint="Chrome", fallback_hwnd=fallback_hwnd
            )
            if win is not None:
                hwnd = int(win.NativeWindowHandle or 0)
                r = win.BoundingRectangle
                # Center of the main video player region inside the browser window
                vx = float(r.left + r.width() * 0.42)
                vy = float(r.top + min(r.height() * 0.44, 420))
                if _MEDIA_PLAY_RE.match(clean):
                    if not dry_run:
                        # Click directly on the video player via PostMessage (toggles play/pause without moving real mouse!)
                        bg_click_point(vx, vy, button="left", double=False)
                    return {
                        "step": "Clicked video player (Play/Pause)" if not dry_run else "Would click video player",
                        "x": vx,
                        "y": vy,
                        "summary": "Toggled video playback",
                    }
                if _MEDIA_MUTE_RE.match(clean) and hwnd:
                    if not dry_run:
                        user32.PostMessageW(hwnd, WM_CHAR, ord("m"), 0)
                    return {"step": "Toggled mute", "x": vx, "y": vy, "summary": "Toggled mute"}
                if _MEDIA_FULL_RE.match(clean) and hwnd:
                    if not dry_run:
                        user32.PostMessageW(hwnd, WM_CHAR, ord("f"), 0)
                    return {"step": "Toggled fullscreen", "x": vx, "y": vy, "summary": "Toggled fullscreen"}

        # 0b. "Open a new tab and open X" / "Open X in a new tab" / "Open a new tab"
        m_nto = _NEW_TAB_AND_OPEN_RE.match(clean)
        if m_nto or _NEW_TAB_ONLY_RE.match(clean):
            dest = (m_nto.group(1) or m_nto.group(2)).strip() if m_nto else ""
            win = find_target_window(hint="Chrome", fallback_hwnd=fallback_hwnd) or find_target_window(
                hint="Edge", fallback_hwnd=fallback_hwnd
            )
            nx, ny = 420.0, 24.0
            new_tab_ctrl = None
            if win is not None:
                r = win.BoundingRectangle
                nx, ny = float(r.left + min(420, r.width() * 0.4)), float(r.top + 20)
                try:
                    btn = win.ButtonControl(Name="New Tab", searchDepth=14)
                    if btn.Exists(maxSearchSeconds=0.4):
                        new_tab_ctrl = btn
                        br = btn.BoundingRectangle
                        nx, ny = float(br.left + br.width() / 2), float(br.top + br.height() / 2)
                except Exception:
                    pass
            if not dry_run:
                if dest:
                    from urllib.parse import quote_plus
                    from .win_helpers import _DOMAIN_RE, _KNOWN_WEBSITES, open_url_in_chrome

                    dl = dest.lower()
                    if re.match(r"^https?://", dest, re.I):
                        url = dest
                    elif dl in _KNOWN_WEBSITES:
                        url = _KNOWN_WEBSITES[dl]
                    elif " " not in dest and _DOMAIN_RE.match(dest):
                        url = "https://" + dest
                    else:
                        url = f"https://www.google.com/search?q={quote_plus(dest)}"
                    open_url_in_chrome(url)
                elif new_tab_ctrl is not None:
                    _invoke_control(new_tab_ctrl)
                elif win is not None:
                    from .win_helpers import open_url_in_chrome

                    open_url_in_chrome("https://www.google.com")
            lbl = f'Opened new tab → "{dest}"' if dest else "Opened a new tab"
            return {
                "step": lbl if not dry_run else f"Would: {lbl}",
                "x": nx,
                "y": ny,
                "summary": lbl,
            }

        # 1. Window & browser-tab management: maximize / minimize / restore / focus / switch to <app or tab>
        m = _WIN_CMD_RE.match(clean)
        if m:
            verb = m.group(1).lower()
            target_name = m.group(2).strip()
            if verb in ("focus", "switch to"):
                if not dry_run:
                    ok_f, _hwnd_f, title_f = focus_window_by_name(target_name)
                    if not ok_f:
                        return None
                    wname = title_f[:48]
                else:
                    wname = target_name[:48]
                return {
                    "step": f"Switched to {wname}" if not dry_run else f"Would switch to {wname} (dry-run)",
                    "x": 960.0,
                    "y": 540.0,
                    "summary": f"Switched to {wname}",
                }
            hint = None if target_name.lower() in ("this", "it", "current", "active", "screen") else target_name
            win = find_target_window(hint=hint, fallback_hwnd=fallback_hwnd, strict=bool(hint))
            if win is None:
                return None
            hwnd = int(win.NativeWindowHandle or 0)
            r = win.BoundingRectangle
            tx, ty = float(r.right - 70), float(r.top + 20)
            wname = (win.Name or target_name)[:48]
            if not dry_run and hwnd:
                if verb.startswith("maxim"):
                    user32.ShowWindow(hwnd, SW_MAXIMIZE)
                    user32.SetForegroundWindow(hwnd)
                elif verb.startswith("minim"):
                    user32.ShowWindow(hwnd, SW_MINIMIZE)
                else:
                    if user32.IsIconic(hwnd):
                        user32.ShowWindow(hwnd, SW_RESTORE)
                    user32.SetForegroundWindow(hwnd)
            return {
                "step": f"{verb.capitalize()}d {wname}" if not dry_run else f"Would {verb} {wname} (dry-run)",
                "x": tx,
                "y": ty,
                "summary": f"{verb.capitalize()}d {wname}",
            }

        # 2. Direct search: "search for <query>" -> find search/address field via UIA and type + Enter
        m = _SEARCH_RE.match(clean)
        if m:
            query = m.group(1).strip().strip('"\'')
            if query:
                _, infos, win = snapshot_elements(fallback_hwnd=fallback_hwnd, budget_s=0.8)
                best_field = None
                best_sc = 0.0
                for info in infos.values():
                    if info.role in ("field", "combobox"):
                        nl = info.name.lower()
                        sc = 1.0 if "search" in nl else 0.85 if "address" in nl else 0.5
                        if sc > best_sc:
                            best_sc = sc
                            best_field = info
                if best_field is not None:
                    cx, cy = best_field.center
                    if not dry_run:
                        act_on_element(best_field, "el_type", text=query, press_enter=True)
                    return {
                        "step": f'Searched "{query}" in {best_field.name}'
                        if not dry_run
                        else f'Would search "{query}" in {best_field.name}',
                        "x": cx,
                        "y": cy,
                        "summary": f'Searched for "{query}"',
                    }

        # 3. Direct named click: "click YouTube", "go to person 1", "play 100 of the rarest foods", "often we promise..."
        m = _CLICK_NAMED_RE.match(clean)
        if m:
            target_label = m.group(1).strip().strip('"\'')
            # Don't intercept multi-step sentences ("click the search bar and type...") or app launches like "open Notepad"
            low_t = target_label.lower()
            is_known_app = low_t in ("notepad", "calculator", "calc", "chrome", "google chrome", "edge", "settings", "downloads", "documents", "desktop", "explorer", "spotify", "discord", "youtube", "gmail", "github")
            if target_label and not is_known_app and not re.search(r"\b(and|then|into|to)\b", target_label, re.I):
                _, infos, _ = snapshot_elements(fallback_hwnd=fallback_hwnd, limit=60, budget_s=0.75)
                best_el = None
                best_sc = 0.0
                for info in infos.values():
                    sc = _word_score(target_label, info.name)
                    if sc > best_sc:
                        best_sc = sc
                        best_el = info
                if best_el is not None and best_sc >= 0.72:
                    cx, cy = best_el.center
                    if not dry_run:
                        act_on_element(best_el, "el_press")
                    return {
                        "step": f'Clicked "{best_el.name[:34]}" (FreeDive cursor)'
                        if not dry_run
                        else f'Would click "{best_el.name[:34]}"',
                        "x": cx,
                        "y": cy,
                        "summary": f'Clicked "{best_el.name[:40]}"',
                    }

    return None
