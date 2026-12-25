"""Native Gemini App / Chrome Gemini Bridge (zero API key required!).

Uses the user's already signed-in Google Gemini in Chrome (or installed Gemini Desktop App)
to generate high-quality writing, research, summaries, and structured data, then copies
Gemini's response cleanly back into FreeDive, Microsoft Word, Excel, or speech!
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import uiautomation as auto

from freefall.act.events import OSEvent
from .uia_bridge import (
    _invoke_control,
    _send_backend,
    atomic_click_and_restore,
    find_target_window,
)
from .win_helpers import (
    copy_to_clipboard,
    focus_hwnd,
    get_foreground_hwnd,
    open_url_in_chrome,
    read_clipboard,
)

GEMINI_APP_URL = "https://gemini.google.com/app"
GEMINI_EXE = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Gemini" / "Gemini.exe"


def _is_gemini_title(name: str) -> bool:
    low = (name or "").strip().lower()
    if "gemini" not in low:
        return False
    # Exclude non-app pages like GitHub code tabs ("gemini_bridge.py") or API docs
    if any(bad in low for bad in ("github", ".py", "api", "exchange", "crypto", "pricing", "docs")):
        return False
    return low.startswith(("google gemini", "gemini")) or "google gemini" in low


def _find_gemini_tab_in_chrome():
    """Find an already-open Chrome window and (optional) real Google Gemini tab."""
    root = auto.GetRootControl()
    t0 = time.perf_counter()
    for w in root.GetChildren():
        try:
            nm = (w.Name or "").strip()
            if "chrome" not in nm.lower():
                continue
            if _is_gemini_title(nm):
                return w, None
            # Search Chrome's top tab strip only (skip DocumentControl DOM!)
            found_tab = None

            def walk_tabs(c, d=0):
                nonlocal found_tab
                if found_tab is not None or d > 8 or (time.perf_counter() - t0) > 0.4:
                    return
                try:
                    ct = c.ControlTypeName
                    if ct == "DocumentControl":
                        return
                    if ct == "TabItemControl" and _is_gemini_title(c.Name or ""):
                        found_tab = c
                        return
                    for ch in c.GetChildren():
                        walk_tabs(ch, d + 1)
                except Exception:
                    pass

            walk_tabs(w)
            if found_tab is not None:
                return w, found_tab
        except Exception:
            continue
    return None, None


def _ensure_gemini_window(timeout_s: float = 8.0):
    """Focus an open Gemini tab in Chrome (or launch gemini.google.com/app in Chrome) and return its UIA WindowControl."""
    w, tab = _find_gemini_tab_in_chrome()
    if w is not None:
        hwnd = int(w.NativeWindowHandle or 0)
        if hwnd:
            focus_hwnd(hwnd)
            time.sleep(0.15)
        if tab is not None:
            ok, _ = _invoke_control(tab)
            if not ok:
                try:
                    r = tab.BoundingRectangle
                    atomic_click_and_restore(r.left + r.width() / 2, r.top + r.height() / 2)
                except Exception:
                    pass
            time.sleep(0.35)
        return w

    # Launch Gemini cleanly in Google Chrome (keeps window open & exposes full UIA DOM!)
    open_url_in_chrome(GEMINI_APP_URL)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        time.sleep(0.45)
        w2, tab2 = _find_gemini_tab_in_chrome()
        if w2 is not None:
            hwnd = int(w2.NativeWindowHandle or 0)
            if hwnd:
                focus_hwnd(hwnd)
            if tab2 is not None:
                _invoke_control(tab2)
            # Wait briefly for Gemini input box to paint
            time.sleep(0.9)
            return w2
    return find_target_window(hint="Chrome")


def _scan_gemini_controls(win, budget_s: float = 0.75) -> dict[str, Any]:
    """Scan Gemini's live UIA tree for prompt box, send button, stop button, and response Copy buttons."""
    t0 = time.perf_counter()
    res: dict[str, Any] = {
        "prompt_box": None,
        "send_btn": None,
        "stop_btn": None,
        "copy_btns": [],
        "copy_code_btns": [],
    }

    def walk(c, d=0):
        if d > 30 or (time.perf_counter() - t0) > budget_s:
            return
        try:
            ct = c.ControlTypeName
            if c.IsOffscreen:
                return
            nm = " ".join((c.Name or "").split())
            low = nm.lower()
            if ct in ("EditControl", "DocumentControl"):
                if any(k in low for k in ("enter a prompt", "ask gemini", "prompt here", "message gemini", "rich-textarea")):
                    res["prompt_box"] = c
            elif ct == "ButtonControl" and nm:
                if low in ("send message", "send", "submit") or "send message" in low:
                    res["send_btn"] = c
                elif "stop response" in low or "stop generating" in low or low == "stop":
                    res["stop_btn"] = c
                elif low in ("copy", "copy response") or ("copy response" in low):
                    res["copy_btns"].append(c)
                elif low == "copy code":
                    res["copy_code_btns"].append(c)
            for ch in c.GetChildren():
                ch_low = (ch.Name or "").strip().lower()
                if ch_low in ("bookmarks", "bookmarks bar"):
                    continue
                walk(ch, d + 1)
                if (time.perf_counter() - t0) > budget_s:
                    return
        except Exception:
            pass

    walk(win)
    return res


def ask_gemini_app(
    prompt: str,
    *,
    return_to_hwnd: int = 0,
    timeout_s: float = 32.0,
    should_stop=None,
    visual_mode: bool = False,
) -> tuple[bool, str]:
    """Ask the user's signed-in Gemini (in Chrome) a prompt.

    When `visual_mode=True` (image/video generation), submits the prompt and leaves Chrome focused on Gemini
    so the user sees the generated picture/video directly instead of trying to clipboard-copy text.
    """
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return False, "Empty prompt"

    orig_hwnd = 0 if visual_mode else (return_to_hwnd or get_foreground_hwnd())
    prev_clipboard = read_clipboard()
    hwnd = 0
    try:
        with auto.UIAutomationInitializerInThread():
            win = _ensure_gemini_window(timeout_s=8.0)
            if win is None:
                return False, "Could not open Google Gemini in Chrome."

            hwnd = int(win.NativeWindowHandle or 0)
            if hwnd:
                focus_hwnd(hwnd)
                time.sleep(0.25)

            # Wait up to 5s for Gemini's prompt box to appear; never blind-paste into an unrelated page!
            ctrls = _scan_gemini_controls(win)
            wait_load_until = time.monotonic() + 5.0
            while ctrls["prompt_box"] is None and time.monotonic() < wait_load_until:
                if should_stop and should_stop():
                    return False, "Cancelled."
                time.sleep(0.45)
                ctrls = _scan_gemini_controls(win)

            if ctrls["prompt_box"] is None:
                # Open a fresh Gemini tab explicitly if current tab wasn't actually Gemini
                open_url_in_chrome(GEMINI_APP_URL)
                time.sleep(2.2)
                win2, _ = _find_gemini_tab_in_chrome()
                if win2 is not None:
                    win = win2
                    hwnd = int(win.NativeWindowHandle or 0)
                    if hwnd:
                        focus_hwnd(hwnd)
                ctrls = _scan_gemini_controls(win)
                if ctrls["prompt_box"] is None:
                    return False, "Could not locate Gemini's prompt box in Chrome (make sure you're signed in)."

            before_copy_count = len(ctrls["copy_btns"])

            pbox = ctrls["prompt_box"]
            try:
                r = pbox.BoundingRectangle
                if r.width() > 20 and r.height() > 10:
                    atomic_click_and_restore(r.left + min(120, r.width() * 0.3), r.top + r.height() / 2)
                else:
                    pbox.SetFocus()
            except Exception:
                pass

            time.sleep(0.12)
            if hwnd:
                focus_hwnd(hwnd)
                time.sleep(0.08)

            # Paste prompt cleanly via clipboard + Ctrl+V, then press Enter!
            sentinel = "__FREEDIVE_GEMINI_SENTINEL__"
            copy_to_clipboard(clean_prompt)
            time.sleep(0.06)
            b = _send_backend()
            b.post(OSEvent("key_down", key="control"))
            b.post(OSEvent("key_down", key="v"))
            time.sleep(0.03)
            b.post(OSEvent("key_up", key="v"))
            b.post(OSEvent("key_up", key="control"))
            time.sleep(0.18)
            b.post(OSEvent("key_down", key="return"))
            time.sleep(0.03)
            b.post(OSEvent("key_up", key="return"))

            if visual_mode:
                # Leave Chrome open on Gemini so the user sees the generated image/video directly!
                return True, f'Sent "{clean_prompt[:60]}" to Google Gemini in Chrome.'

            # Wait for Gemini to start & finish generating!
            deadline = time.monotonic() + timeout_s
            saw_generating = False
            stable_ticks = 0
            final_copy_btn = None
            time.sleep(1.2)

            while time.monotonic() < deadline:
                if should_stop and should_stop():
                    return False, "Cancelled."
                ctrls = _scan_gemini_controls(win, budget_s=0.65)
                stop_btn = ctrls["stop_btn"]
                copy_btns = ctrls["copy_btns"]
                if stop_btn is not None:
                    saw_generating = True
                    stable_ticks = 0
                elif len(copy_btns) > before_copy_count or (saw_generating and copy_btns):
                    stable_ticks += 1
                    final_copy_btn = copy_btns[-1]
                    if stable_ticks >= 2:
                        break
                time.sleep(0.55)

            if final_copy_btn is None:
                return False, "Gemini did not finish responding in time."

            # Put sentinel in clipboard, click Gemini's Copy response button, and read exact response!
            copy_to_clipboard(sentinel)
            time.sleep(0.06)
            ok_click, _ = _invoke_control(final_copy_btn)
            if not ok_click:
                try:
                    cr = final_copy_btn.BoundingRectangle
                    atomic_click_and_restore(cr.left + cr.width() / 2, cr.top + cr.height() / 2)
                except Exception:
                    pass
            else:
                time.sleep(0.22)
                if read_clipboard() == sentinel:
                    try:
                        cr = final_copy_btn.BoundingRectangle
                        atomic_click_and_restore(cr.left + cr.width() / 2, cr.top + cr.height() / 2)
                    except Exception:
                        pass

            time.sleep(0.25)
            reply = read_clipboard()
            if not reply or reply == sentinel or reply == clean_prompt:
                try:
                    cr = final_copy_btn.BoundingRectangle
                    atomic_click_and_restore(cr.left + cr.width() / 2, cr.top + cr.height() / 2)
                    time.sleep(0.30)
                    reply = read_clipboard()
                except Exception:
                    pass

            if not reply or reply == sentinel or reply == clean_prompt:
                return False, "Could not copy Gemini's reply from the page."

            reply = re.sub(r"^```[a-zA-Z]*\s*\n?", "", reply.strip())
            reply = re.sub(r"\n?```\s*$", "", reply).strip()
            return True, reply
    finally:
        if orig_hwnd and orig_hwnd != hwnd:
            try:
                focus_hwnd(orig_hwnd)
                time.sleep(0.12)
            except Exception:
                pass
        if prev_clipboard and prev_clipboard != "__FREEDIVE_GEMINI_SENTINEL__":
            try:
                copy_to_clipboard(prev_clipboard)
            except Exception:
                pass
