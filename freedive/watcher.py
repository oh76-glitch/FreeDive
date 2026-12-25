"""Continuous Screen Monitor & Passive Context Tracker for FreeDive.

Two layers, zero wasted GPU:
1. Passive Activity Timeline: tracks active window switches every 2.5s (0% GPU) so FreeDive
   always knows what you've been doing ("what was I just looking at?", "go back to that app").
2. Active Watch Rules: monitors your screen continuously for a user-specified condition
   (e.g. "tell me when the download finishes", "keep clicking Skip Ad whenever it pops up",
   "alert me when the build succeeds"). Uses 0.4ms 16x16 frame-diff gating so Ollama is ONLY
   called when the screen actually changes, checking live UIA elements first (~0.5s) or Vision
   if the condition is visual.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import ctypes
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

import httpx

from .fast_planner import FastScreenGrabber, _compact_ui_lines, _is_own_window, _sig_diff
from .uia_bridge import snapshot_elements
from .win_helpers import get_foreground_hwnd

_VISUAL_WATCH_RE = re.compile(
    r"\b(?:color|red|green|blue|icon|image|thumbnail|loading|spinner|progress|bar|video\s+end|blank|black|popup)\b",
    re.I,
)

WATCH_SYSTEM_PROMPT = """You monitor a Windows screen for a user's watch condition.
Reply with EXACTLY ONE line, no markdown:
- If the condition IS met right now: TRIGGERED | <short spoken alert for the user>
- If the condition is NOT met yet: WAITING

Be strict and factual: only reply TRIGGERED when the UI elements or screenshot clearly show the condition happened."""


def _hwnd_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 256)
        return buf.value.strip()
    except Exception:
        return ""


@dataclass
class WatchRule:
    goal: str
    action_task: str = ""
    continuous: bool = False
    interval_s: float = 2.5
    started_t: float = 0.0
    checks: int = 0
    last_trigger_t: float = 0.0


class ScreenWatcher:
    """Background continuous screen monitor and passive context tracker."""

    def __init__(
        self,
        *,
        get_model: Callable[[], str],
        on_watch_status: Callable[[bool, str], None],
        on_trigger: Callable[[str, str], None],
        is_busy: Callable[[], bool] | None = None,
    ) -> None:
        self._get_model = get_model
        self._on_watch_status = on_watch_status
        self._on_trigger = on_trigger
        self._is_busy = is_busy

        self._grabber = FastScreenGrabber()
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()
        self._rule: WatchRule | None = None
        self._activity: collections.deque[tuple[float, str, str]] = collections.deque(maxlen=8)
        self._last_title = ""
        self._thread: threading.Thread | None = None

    @property
    def active_rule(self) -> WatchRule | None:
        with self._lock:
            return self._rule

    def start_background(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="freedive-watcher")
        self._thread.start()

    def stop_background(self) -> None:
        self._stop_evt.set()

    def recent_activity(self, limit: int = 5, max_age_s: float = 120.0) -> list[str]:
        now = time.monotonic()
        with self._lock:
            items = [(ts, title) for mono, ts, title in self._activity if (now - mono) <= max_age_s][-limit:]
        return [f"{ts} {title}" for ts, title in items]

    def start_watch(self, goal: str, *, action_task: str = "", continuous: bool = False) -> None:
        rule = WatchRule(
            goal=goal.strip(),
            action_task=action_task.strip(),
            continuous=continuous,
            interval_s=2.5,
            started_t=time.monotonic(),
        )
        with self._lock:
            self._rule = rule
        mode_tag = "continuous" if continuous else "watch"
        self._on_watch_status(True, f"{rule.goal[:36]} ({mode_tag})")

    def stop_watch(self) -> bool:
        with self._lock:
            had = self._rule is not None
            self._rule = None
        if had:
            self._on_watch_status(False, "")
        return had

    def _record_passive_activity(self) -> tuple[int, str]:
        fg = get_foreground_hwnd()
        if not fg or _is_own_window(fg):
            return 0, ""
        title = _hwnd_title(fg)[:75]
        if title and title != self._last_title:
            self._last_title = title
            ts = datetime.now().strftime("%H:%M")
            with self._lock:
                self._activity.append((time.monotonic(), ts, title))
        return fg, title

    def _check_condition_sync(self, rule: WatchRule, hwnd: int, win_title: str, frame, jpeg: bytes, disp) -> tuple[bool, str]:
        """Evaluate watch condition via fast UIA check first, or 512px Vision if visual."""
        model_spec = self._get_model()
        if not model_spec.startswith("ollama:"):
            return False, ""
        model = model_spec.split(":", 1)[1].strip()

        # Fast keyword shortcut for obvious UIA button watches (e.g. "Skip Ad", "Skip", "Continue", "Accept")
        m_btn = re.search(
            r'\b(?:skip(?:\s+ads?)?|continue|accept|retry|reconnect|dismiss|play\s+next|next\s+episode)\b',
            rule.goal,
            re.I,
        )
        table, infos, _win = snapshot_elements(
            fallback_hwnd=hwnd,
            frame_seq=frame.seq,
            frame_w=frame.width,
            frame_h=frame.height,
            disp_x=disp.x,
            disp_y=disp.y,
            disp_w=disp.width_pt,
            disp_h=disp.height_pt,
            limit=32,
            budget_s=0.30,
        )
        if m_btn and infos:
            needle = m_btn.group(0).lower()
            for info in infos.values():
                if needle in (info.name or "").lower():
                    return True, f'Spotted "{info.name[:40]}" on screen!'

        use_vision = bool(_VISUAL_WATCH_RE.search(rule.goal)) or table is None or len(table) == 0
        ctx_parts = [f"Window: {win_title or 'Desktop'}", f"Watch condition: {rule.goal}"]
        if table is not None and len(table) > 0:
            ctx_parts.append("UI:\n" + _compact_ui_lines(table, limit=28))
        user_msg: dict[str, object] = {"role": "user", "content": "\n".join(ctx_parts)}
        if use_vision:
            user_msg["images"] = [base64.b64encode(jpeg).decode("ascii")]

        try:
            resp = httpx.post(
                "http://127.0.0.1:11434/api/chat",
                json={
                    "model": model,
                    "stream": False,
                    "keep_alive": "60m",
                    "options": {"temperature": 0.0, "num_predict": 40, "num_ctx": 3072},
                    "messages": [
                        {"role": "system", "content": WATCH_SYSTEM_PROMPT},
                        user_msg,
                    ],
                },
                timeout=20.0,
            )
            if resp.status_code != 200:
                return False, ""
            out = ((resp.json().get("message") or {}).get("content") or "").strip()
            if out.upper().startswith("TRIGGERED"):
                alert = out.split("|", 1)[1].strip() if "|" in out else f"Condition met: {rule.goal}"
                return True, alert
        except Exception:
            pass
        return False, ""

    def _loop(self) -> None:
        last_sig: bytes | None = None
        last_eval_t = 0.0
        while not self._stop_evt.is_set():
            fg, title = self._record_passive_activity()
            rule = self.active_rule
            if rule is None:
                last_sig = None
                self._stop_evt.wait(2.5)
                continue

            if self._is_busy and self._is_busy():
                self._stop_evt.wait(1.0)
                continue

            now = time.monotonic()
            # Brief cooldown after triggering a continuous watch so it doesn't spam
            if rule.last_trigger_t and (now - rule.last_trigger_t) < 4.5:
                self._stop_evt.wait(1.0)
                continue

            try:
                frame, jpeg, disp, cur_sig = self._grabber.grab_with_sig(512, 60, fg)
                diff = _sig_diff(last_sig, cur_sig)
                # Only hit Ollama if screen actually changed OR first check OR 15s heartbeat
                if last_sig is None or diff >= 1.5 or (now - last_eval_t) >= 15.0:
                    last_sig = cur_sig
                    last_eval_t = now
                    rule.checks += 1
                    self._on_watch_status(True, f"Watching: {rule.goal[:28]} (#{rule.checks})")
                    triggered, alert = self._check_condition_sync(rule, fg, title, frame, jpeg, disp)
                    if triggered:
                        rule.last_trigger_t = time.monotonic()
                        action = rule.action_task
                        if not rule.continuous:
                            with self._lock:
                                self._rule = None
                            self._on_watch_status(False, "")
                        self._on_trigger(alert, action)
            except Exception:
                pass

            self._stop_evt.wait(rule.interval_s)
