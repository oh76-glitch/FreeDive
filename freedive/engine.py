"""FreeDive Windows Desktop App engine: drives FreeDive's Brain, Executor, STT, and SafetyGate in-process."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from freefall.act.backend import make_input_backend
from freefall.act.events import OSEvent
from freefall.act.executor import ExecResult, Executor
from freefall.act.focus import make_front_app
from freefall.act.interrupt import UserInputMonitor
from freefall.act.mapping import Mapping
from freefall.audio import make_stt
from freefall.audio.utterance import clean_transcript
from freefall.brain import Brain, BrainConfig
from freefall.capture.backends import make_backend
from freefall.capture.capturer import Capturer
from freefall.capture.displays import cursor_position, pick_display
from freefall.capture.gate import ChangeGate
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall import instant
from freefall.commands import Command, describe_command, parse_line
from freefall.config import load_config
from freefall.decide import get_decider
from freefall.elements import ElementStore
from freefall.providers import get_provider
from freefall.providers._http import aclose_all
from freefall.safety import KillSwitch, SafetyGate
from freefall.safety.gate import Verdict
from freefall.tasks import TaskStore
from freefall.telemetry import Telemetry
from freefall.types import Frame

from .app_finder import APP_FINDER
from .config_store import AppSettings, save_settings
from .fast_planner import FastOllamaPlanner, is_complex_task, is_teach_request
from .watcher import ScreenWatcher
from .uia_bridge import (
    ScreenContext,
    UIElementInfo,
    act_on_element,
    bg_click_point,
    bg_scroll_point,
    bg_type_hwnd,
    snapshot_elements,
    snapshot_elements_with_context,
    try_fast_uia_task,
)
from .win_helpers import (
    PhysicalInputOverride,
    copy_to_clipboard,
    ensure_ollama_running,
    focus_hwnd,
    mark_agent_input,
    open_target,
    parse_color_name,
)


def _send_hotkey(keys: list[str], backend=None) -> None:
    """Press a key or modifier combo cleanly via WindowsBackend.post(OSEvent(...)) (never .press!)."""
    if not keys:
        return
    key_map = {"ctrl": "control", "win": "super", "enter": "return"}
    norm_keys = [key_map.get(k.lower(), k.lower()) for k in keys]
    b = backend if backend is not None else make_input_backend(True)
    mark_agent_input(0.22)
    for k in norm_keys:
        b.post(OSEvent("key_down", key=k))
    time.sleep(0.025)
    for k in reversed(norm_keys):
        b.post(OSEvent("key_up", key=k))


def _friendly_step(cmd: Command) -> str:
    v, a = cmd.verb, cmd.args
    if v == "click":
        return f"Clicked ({a.get('x')}, {a.get('y')})"
    if v == "double":
        return f"Double-clicked ({a.get('x')}, {a.get('y')})"
    if v == "move":
        return f"Moved pointer to ({a.get('x')}, {a.get('y')})"
    if v == "scroll":
        dy = a.get("dy", 0)
        return "Scrolled down" if dy > 0 else "Scrolled up"
    if v == "type":
        txt = str(a.get("text", ""))
        return f'Typed "{txt[:32]}{"…" if len(txt) > 32 else ""}"'
    if v == "press":
        keys = "+".join(a.get("keys", []))
        return f"Pressed {keys}"
    if v == "open":
        return f'Opened "{a.get("text") or a.get("target") or ""}"'
    if v == "copy":
        return "Copied text to clipboard"
    if v == "point":
        lbl = a.get("label") or ""
        return f'Pointed at "{lbl}"' if lbl else f"Pointed at ({a.get('x')}, {a.get('y')})"
    if v in ("circle", "highlight", "arrow", "clear"):
        return f"Drew {v}" if v != "clear" else "Cleared drawings"
    if v == "say":
        txt = str(a.get("text", ""))
        return f'Replied: "{txt[:36]}{"…" if len(txt) > 36 else ""}"'
    if v == "el_press":
        return f"Clicked element #{a.get('el', '')}"
    if v == "el_type":
        txt = str(a.get("text", ""))
        return f'Typed "{txt[:28]}" into #{a.get("el", "")}'
    if v == "el_focus":
        return f"Focused element #{a.get('el', '')}"
    if v == "done":
        return "Finished task"
    return describe_command(cmd)


class WindowsDesktopExecutor(Executor):
    """Executor subclass with Background mode (FreeDive's own coral cursor via UIA), Windows `open`, `copy`, and Guide drawing."""

    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch,
        *,
        live: bool,
        background: bool,
        guide: bool,
        target_hwnd: int,
        uia_elements: dict[int, UIElementInfo],
        on_fly: Callable[[float, float, str], None],
        on_draw: Callable[[str, dict[str, Any]], None],
        on_say: Callable[[str], None],
        on_step: Callable[[str, str, float], None],
        cursor_speed: str = "default",
    ) -> None:
        super().__init__(backend, clock, killswitch, live=live)
        self.background = background
        self.guide = guide
        self.target_hwnd = target_hwnd
        self.uia_elements = uia_elements
        self.on_fly = on_fly
        self.on_draw = on_draw
        self.on_say = on_say
        self.on_step = on_step
        self.cursor_speed = cursor_speed
        self._virtual_pos: tuple[float, float] = cursor_position()

    def _glide_delay(self) -> float:
        return {"slow": 0.28, "default": 0.06, "fastest": 0.01}.get(self.cursor_speed, 0.06)

    def _map_xy(self, x: float, y: float, frame: Frame | None) -> tuple[float, float]:
        if frame is not None:
            m = Mapping.for_frame(frame)
            return m.to_global(x, y)
        return float(x), float(y)

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        t0 = time.perf_counter()
        v, a = cmd.verb, cmd.args

        # Say replies: display bubble + optional local TTS
        if v == "say":
            text = str(a.get("text", "")).strip()
            if text:
                self.on_say(text)
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
            return res

        # Guide / ink drawing verbs
        if v == "clear":
            self.on_draw("clear", {})
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step("Cleared drawings", "done", time.perf_counter() - t0)
            return res

        if v == "point" and "x" in a and "y" in a:
            sx, sy = self._map_xy(a["x"], a["y"], frame)
            lbl = str(a.get("label", ""))
            self.on_fly(sx, sy, lbl or "Look here")
            self.on_draw("point", {"x": sx, "y": sy, "label": lbl})
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
            return res

        if v == "circle" and "x" in a and "y" in a:
            sx, sy = self._map_xy(a["x"], a["y"], frame)
            r = float(a.get("r", 36))
            if frame is not None and frame.width:
                m = Mapping.for_frame(frame)
                r = r * (m.width_pt / max(1, frame.width))
            lbl = str(a.get("label", ""))
            self.on_fly(sx, sy, lbl or "Highlighting")
            self.on_draw("circle", {"x": sx, "y": sy, "r": max(16.0, r), "label": lbl})
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
            return res

        if v == "highlight" and all(k in a for k in ("x", "y", "w", "h")):
            sx, sy = self._map_xy(a["x"], a["y"], frame)
            sx2, sy2 = self._map_xy(a["x"] + a["w"], a["y"] + a["h"], frame)
            lbl = str(a.get("label", ""))
            self.on_fly((sx + sx2) / 2, (sy + sy2) / 2, lbl or "Highlighting")
            self.on_draw(
                "highlight",
                {"x": sx, "y": sy, "w": max(10.0, sx2 - sx), "h": max(10.0, sy2 - sy), "label": lbl},
            )
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
            return res

        if v == "arrow" and all(k in a for k in ("x1", "y1", "x2", "y2")):
            sx1, sy1 = self._map_xy(a["x1"], a["y1"], frame)
            sx2, sy2 = self._map_xy(a["x2"], a["y2"], frame)
            lbl = str(a.get("label", ""))
            self.on_fly(sx2, sy2, lbl or "Pointing")
            self.on_draw("arrow", {"x1": sx1, "y1": sy1, "x2": sx2, "y2": sy2, "label": lbl})
            res = ExecResult(cmd, posted_t=self.clock.now())
            self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
            return res

        # Guide mode never clicks or opens anything
        if self.guide:
            res = ExecResult(cmd, posted_t=self.clock.now())
            if v not in ("done", "wait", "inspect", "note", "task"):
                res.error = "guide mode never clicks or types"
            return res

        # UI Automation element commands (`press #N`, `type #N "..."`, `focus #N`)
        # Runs via UIA patterns (with atomic click-and-restore fallback for Chromium) — keeps user's mouse in place!
        if v in ("el_press", "el_type", "el_focus"):
            raw_id = a.get("el")
            n = int(raw_id) if isinstance(raw_id, (int, str)) and str(raw_id).isdigit() else 0
            info = self.uia_elements.get(n)
            res = ExecResult(cmd, posted_t=self.clock.now())
            if info is None:
                res.error = f"element #{n} not found in current UI tree"
                return res
            sx, sy = info.center
            vx, vy = self._virtual_pos
            if abs(sx - vx) + abs(sy - vy) > 20:
                self.on_draw("trail", {"x1": vx, "y1": vy, "x2": sx, "y2": sy})
            self._virtual_pos = (sx, sy)
            lbl = f'{info.name[:24]}'
            self.on_fly(sx, sy, lbl)
            await asyncio.sleep(self._glide_delay())
            if not self.live:
                self.on_step(f'{_friendly_step(cmd)} "{info.name[:28]}" (dry-run)', "done", time.perf_counter() - t0)
                return res
            mark_agent_input(0.32)
            auto_enter = (
                v == "el_type"
                and any(k in (info.name or "").lower() for k in ("address", "search", "url", "omnibox", "query"))
            )
            ok, how = await asyncio.to_thread(act_on_element, info, v, str(a.get("text", "")), auto_enter)
            if ok:
                res.injected = True
                action_word = "Clicked" if v == "el_press" else "Typed into" if v == "el_type" else "Focused"
                self.on_step(f'{action_word} "{info.name[:30]}"', "done", time.perf_counter() - t0)
            else:
                res.error = how
                self.on_step(f'Could not act on "{info.name[:26]}"', "error", time.perf_counter() - t0)
            return res

        # Windows native `open "..."`
        if v == "open":
            target = str(a.get("text") or a.get("target") or "")
            res = ExecResult(cmd, posted_t=self.clock.now())
            if not self.live:
                self.on_step(f'Would open "{target}" (dry-run)', "done", time.perf_counter() - t0)
                return res
            ok, kind_or_err, label = open_target(target)
            if ok:
                res.injected = True
                res.opened_kind = kind_or_err
                res.opened_app = label
                self.on_step(f'Opened "{label}"', "done", time.perf_counter() - t0)
                await asyncio.sleep(0.45)  # give Windows a moment to paint the opened window
            else:
                res.error = kind_or_err
                self.on_step(f'Could not open "{target}"', "error", time.perf_counter() - t0)
            return res

        # Windows clipboard `copy "..."`
        if v == "copy":
            res = ExecResult(cmd, posted_t=self.clock.now())
            if not self.live:
                self.on_step("Would copy to clipboard (dry-run)", "done", time.perf_counter() - t0)
                return res
            ok, err = copy_to_clipboard(str(a.get("text", "")))
            if ok:
                res.injected = True
                self.on_step("Copied to clipboard", "done", time.perf_counter() - t0)
            else:
                res.error = err
            return res

        # Background mode: FreeDive uses its OWN coral cursor (UI Automation + atomic click)
        # and NEVER moves the user's physical Windows mouse!
        # Note: `type` intentionally falls through to `super().execute()` (SendInput Unicode keystrokes),
        # which works reliably in Win11 Notepad, Chrome, VS Code, Electron, and Save dialogs without moving the mouse!
        if self.background and self.live and v in ("move", "click", "double", "scroll"):
            res = ExecResult(cmd, posted_t=self.clock.now())
            if v in ("move", "click", "double", "scroll") and "x" in a and "y" in a:
                sx, sy = self._map_xy(a["x"], a["y"], frame)
                vx, vy = self._virtual_pos
                if abs(sx - vx) + abs(sy - vy) > 20:
                    self.on_draw("trail", {"x1": vx, "y1": vy, "x2": sx, "y2": sy})
                self._virtual_pos = (sx, sy)
                self.on_fly(sx, sy, _friendly_step(cmd))
                await asyncio.sleep(0.06)
                if v == "move":
                    res.injected = True
                    self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
                    return res
                if v in ("click", "double"):
                    btn = str(a.get("button", "left"))
                    ok, how = await asyncio.to_thread(bg_click_point, sx, sy, btn, v == "double")
                    if ok:
                        res.injected = True
                        self.on_step(_friendly_step(cmd) + " (own cursor)", "done", time.perf_counter() - t0)
                    else:
                        res.error = how
                        self.on_step(f"Background click failed: {how}", "error", time.perf_counter() - t0)
                    return res
                if v == "scroll":
                    dy = int(a.get("dy", 360))
                    ok, how = await asyncio.to_thread(bg_scroll_point, sx, sy, dy)
                    if ok:
                        res.injected = True
                        self.on_step(_friendly_step(cmd) + " (own cursor)", "done", time.perf_counter() - t0)
                    else:
                        res.error = how
                    return res
            # (`type` falls through to SendInput below so Win11/Chromium/Electron apps always receive text)

        # Drive / Dry-run mode: glide the companion orb + real cursor toward target with a visible trail!
        if v in ("move", "click", "double", "scroll") and "x" in a and "y" in a:
            sx, sy = self._map_xy(a["x"], a["y"], frame)
            self.on_fly(sx, sy, _friendly_step(cmd))
            try:
                cx, cy = cursor_position()
                if abs(sx - cx) + abs(sy - cy) > 25:
                    self.on_draw("trail", {"x1": cx, "y1": cy, "x2": sx, "y2": sy})
                if self.live:
                    steps = 8
                    for i in range(1, steps + 1):
                        if self.killswitch.stopped:
                            break
                        t = i / steps
                        e = t * t * (3.0 - 2.0 * t)
                        self.backend.post(OSEvent("mouse_move", cx + (sx - cx) * e, cy + (sy - cy) * e))
                        await asyncio.sleep(0.011)
                    await asyncio.sleep(0.015)
                else:
                    await asyncio.sleep(0.08)
            except Exception:
                await asyncio.sleep(0.14)
        elif v == "drag" and "x2" in a and "y2" in a:
            sx1, sy1 = self._map_xy(a["x1"], a["y1"], frame)
            sx2, sy2 = self._map_xy(a["x2"], a["y2"], frame)
            self.on_fly(sx1, sy1, "Dragging")
            await asyncio.sleep(0.10)
            self.on_fly(sx2, sy2, "Dropping")

        # Ensure target app has keyboard focus before sending `press` or `type` (never moves physical mouse!)
        if self.live and v in ("press", "type") and self.target_hwnd:
            focus_hwnd(self.target_hwnd)
            await asyncio.sleep(0.04)

        # Fast Unicode clipboard paste for long text (>40 chars or non-ASCII like Arabic) so Word/Notepad/Docs
        # receive whole paragraphs cleanly in 50ms with zero dropped characters!
        if self.live and v == "type":
            txt = str(a.get("text", ""))
            if len(txt) > 40 or any(ord(ch) > 127 for ch in txt):
                res = ExecResult(cmd, posted_t=self.clock.now())
                ok_cp, err_cp = copy_to_clipboard(txt)
                if ok_cp:
                    await asyncio.sleep(0.03)
                    self.backend.post(OSEvent("key_down", key="control"))
                    self.backend.post(OSEvent("key_down", key="v"))
                    await asyncio.sleep(0.02)
                    self.backend.post(OSEvent("key_up", key="v"))
                    self.backend.post(OSEvent("key_up", key="control"))
                    res.injected = True
                    self.on_step(_friendly_step(cmd), "done", time.perf_counter() - t0)
                    return res

        res = await super().execute(cmd, frame)
        if v not in ("done", "wait", "inspect", "note", "task"):
            status = "error" if res.error else "done"
            step_lbl = _friendly_step(cmd)
            if not self.live and not res.error:
                step_lbl += " (dry-run)"
            self.on_step(step_lbl, status, time.perf_counter() - t0)
        return res


class FreeDiveEngine:
    """Runs Freefall tasks and cached local STT on a background asyncio event loop."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        on_state: Callable[[str, str], None],
        on_step: Callable[[str, str, float], None],
        on_say: Callable[[str], None],
        on_fly: Callable[[float, float, str], None],
        on_draw: Callable[[str, dict[str, Any]], None],
        on_log: Callable[[str], None],
        on_confirm_request: Callable[[str, str, Callable[[bool], None]], None],
        on_task_done: Callable[[str, str], None],
        on_stt_ready: Callable[[str, bool, str], None],
        on_thought: Callable[[str], None] | None = None,
        on_watch_status: Callable[[bool, str], None] | None = None,
        on_style_change: Callable[[dict[str, Any]], None] | None = None,
        on_speed_change: Callable[[str], None] | None = None,
    ) -> None:
        self.settings = settings
        self.on_state = on_state
        self.on_step = on_step
        self.on_say = on_say
        self.on_fly = on_fly
        self.on_draw = on_draw
        self.on_log = on_log
        self.on_confirm_request = on_confirm_request
        self.on_task_done = on_task_done
        self.on_stt_ready = on_stt_ready
        self.on_thought = on_thought
        self.on_watch_status = on_watch_status
        self.on_style_change = on_style_change
        self.on_speed_change = on_speed_change

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="freedive-engine")
        self._thread.start()

        self._stt_cache: dict[str, Any] = {}
        self._stt_lock = threading.Lock()
        self._fast_planner = FastOllamaPlanner()
        self._watcher = ScreenWatcher(
            get_model=lambda: self.settings.provider,
            on_watch_status=self._handle_watch_status,
            on_trigger=self._handle_watch_trigger,
            is_busy=lambda: self._busy,
        )
        self._watcher.start_background()
        self._current_kill: KillSwitch | None = None
        self._current_future: Any = None
        self._run_lock: asyncio.Lock | None = None
        self._busy = False
        self._last_scroll: tuple[float, int, int] | None = None
        self._recent_turns: list[tuple[float, str, str]] = []
        self._steering_lock = threading.Lock()
        self._steering_queue: list[str] = []
        self._shutdown_evt = threading.Event()
        self._keepalive_started = False

    @property
    def busy(self) -> bool:
        return self._busy

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _handle_watch_status(self, active: bool, label: str) -> None:
        if self.on_watch_status:
            try:
                self.on_watch_status(active, label)
            except Exception:
                pass

    def _handle_watch_trigger(self, alert: str, action_task: str) -> None:
        self.on_step(f"Monitor alert: {alert[:40]}", "done", 0.0)
        self.on_say(alert)
        if action_task and not self._busy:
            self.run_task(action_task)

    def start_watch(self, goal: str, *, action_task: str = "", continuous: bool = False) -> None:
        self._watcher.start_watch(goal, action_task=action_task, continuous=continuous)

    def stop_watch(self) -> bool:
        return self._watcher.stop_watch()

    def shutdown(self) -> None:
        self._shutdown_evt.set()
        self._watcher.stop_background()
        self.stop_current("app closing")
        try:
            fut = asyncio.run_coroutine_threadsafe(self._fast_planner.close(), self._loop)
            fut.result(timeout=1.5)
        except Exception:
            pass
        try:
            self._loop.call_soon_threadsafe(self._loop.stop)
        except Exception:
            pass

    def stop_current(self, reason: str = "stopped by user") -> None:
        if self._current_kill is not None:
            try:
                self._current_kill.trigger(reason)
            except Exception:
                pass
        if self._current_future is not None and not self._current_future.done():
            try:
                self._current_future.cancel()
            except Exception:
                pass

    # --- Pre-warm local STT & Ollama in background ---

    def warmup_async(self) -> None:
        threading.Thread(target=self._warmup_worker, daemon=True, name="freedive-warmup").start()

    def _warmup_worker(self) -> None:
        # 0. Autonomously index installed Windows apps in background (zero hardcoded paths!)
        APP_FINDER.warm_async()
        # 1. Start Ollama and pre-load the selected vision model into GPU VRAM (keep_alive=60m)
        if self.settings.provider.startswith("ollama:"):
            ok = ensure_ollama_running(wait_s=15.0)
            if ok:
                model_name = self.settings.provider.split(":", 1)[1].strip()
                try:
                    import httpx

                    httpx.post(
                        "http://127.0.0.1:11434/api/chat",
                        json={"model": model_name, "messages": [], "keep_alive": "60m", "options": {"num_ctx": 3072}},
                        timeout=45.0,
                    )
                except Exception as exc:
                    self.on_log(f"Ollama warmup note: {exc}")
                # Start ONE lightweight 25-min background GPU keep-alive thread (never leak duplicates!)
                if not self._keepalive_started:
                    self._keepalive_started = True
                    threading.Thread(target=self._ollama_keepalive_loop, daemon=True, name="freedive-gpu-keepalive").start()
            else:
                self.on_log("Ollama is not running on 127.0.0.1:11434.")
        # 2. Preload local English speech model so first voice command is instant!
        spec = self.settings.stt
        try:
            stt = self._get_or_load_stt(spec)
            if hasattr(stt, "_load"):
                stt._load()
            self.on_stt_ready(spec, True, "")
        except Exception as exc:
            self.on_stt_ready(spec, False, str(exc))

    def _ollama_keepalive_loop(self) -> None:
        import httpx

        while not self._shutdown_evt.wait(25 * 60):
            if not self.settings.provider.startswith("ollama:"):
                continue
            model_name = self.settings.provider.split(":", 1)[1].strip()
            try:
                httpx.post(
                    "http://127.0.0.1:11434/api/chat",
                    json={"model": model_name, "messages": [], "keep_alive": "60m", "options": {"num_ctx": 3072}},
                    timeout=15.0,
                )
            except Exception:
                pass

    def set_language(self, _lang_code: str = "en") -> None:
        """Enforce English-only mode on cached Whisper STT for maximum speed & accuracy."""
        self.settings.stt_language = "en"
        with self._stt_lock:
            for stt in self._stt_cache.values():
                if hasattr(stt, "language_hint"):
                    stt.language_hint = "en"

    def _get_or_load_stt(self, spec: str):
        hint = "en"
        self.settings.stt_language = "en"
        os.environ["FREEFALL_SPEECH_LANGUAGE"] = "en"
        # Upstream freefall leaves Whisper's `languages` tuple empty (), which drops
        # `language_hint="en"` and forces slow auto-detection (causing Arabic/Russian/Welsh slips).
        # Pinning `languages=("en",)` makes onnx-asr WhisperHf skip language detection
        # and hard-lock the `<|en|>` decoder token — faster AND strictly English!
        try:
            from dataclasses import replace as _dc_replace
            from freefall.audio import local_speech as _ls

            for _wkey in ("whisper:small", "whisper:turbo"):
                _m = _ls.MODELS.get(_wkey)
                if _m is not None and _m.languages != ("en",):
                    _ls.MODELS[_wkey] = _dc_replace(_m, languages=("en",))
            if getattr(_ls, "_model", None) is not None and str(getattr(_ls._model, "spec", "")).startswith("whisper:"):
                _ls._model.options = {"language": "en"}
        except Exception:
            pass
        with self._stt_lock:
            if spec in self._stt_cache:
                stt = self._stt_cache[spec]
                if hasattr(stt, "language_hint"):
                    stt.language_hint = hint
                return stt
            cfg = load_config(
                None,
                {
                    "provider": self.settings.provider,
                    "decider": self.settings.decider,
                    "stt": spec,
                    "stt_language": hint,
                },
            )
            stt = make_stt(spec, cfg)
            if hasattr(stt, "language_hint"):
                stt.language_hint = hint
            self._stt_cache[spec] = stt
            return stt

    @staticmethod
    def filter_english_transcript(raw_text: str) -> str:
        """Clean Whisper output and drop non-Latin scripts, repetition loops, vocalizations, or silence hallucinations."""
        import re as _re

        text = clean_transcript(raw_text).lstrip("-•*—– \"'\t").strip()
        if not text:
            return ""
        letters = [ch for ch in text if ch.isalpha()]
        ascii_letters = [ch for ch in letters if "a" <= ch.lower() <= "z"]
        if letters and (len(ascii_letters) / len(letters)) < 0.75:
            return ""
        norm = _re.sub(r"[^a-z0-9\s]", " ", text.lower())
        norm = _re.sub(r"\s+", " ", norm).strip()
        if len(norm) < 2:
            return ""
        # Exact hallucination / noise phrases
        if norm in {
            "you",
            "thank you",
            "thanks",
            "thanks for watching",
            "thank you for watching",
            "please subscribe",
            "subscribe",
            "bye",
            "bye bye",
            "goodbye",
            "okay",
            "ok",
            "yeah",
            "yes",
            "no",
            "um",
            "uh",
            "hmm",
            "huh",
            "oh",
            "ah",
            "so",
            "the",
            "and",
            "i",
            "a",
            "music",
            "applause",
            "laughter",
        }:
            return ""
        words = _re.findall(r"[a-z]+", norm)
        if not words:
            return ""
        # Repetition-loop killer: "Okay, okay, okay, okay." / "Mas... Mas... Mas..."
        if len(words) >= 4 and (len(set(words)) / len(words)) <= 0.35:
            return ""
        if _re.search(r"\b([a-z]+)(?:\s+\1){2,}\b", norm):
            return ""
        # Elongated vocalization killer: "Zaaaaaah", "uhhhhh", "wooooow" (unless real action verb present)
        _ACTION_CUE = _re.compile(
            r"\b(?:open|close|play|pause|stop|cancel|search|find|click|press|type|write|create|make|"
            r"scroll|turn|mute|unmute|switch|focus|go|watch|ask|maximize|minimize|refresh|reload|add|schedule)\b",
            _re.I,
        )
        if _re.search(r"([a-z])\1{3,}", norm) and not _ACTION_CUE.search(norm):
            return ""
        # All-filler utterance killer
        _FILLERS = {
            "okay", "ok", "alright", "yeah", "yep", "yes", "no", "nope", "um", "uh", "hmm", "huh",
            "oh", "ah", "so", "well", "like", "right", "sure", "just", "please", "hey", "hi", "yo",
            "buddy", "bro", "man", "dude", "freedive", "freefall",
        }
        if all(w in _FILLERS for w in words):
            return ""
        return text

    @staticmethod
    def classify_intent(raw_text: str, *, from_vad: bool = False) -> tuple[str, str]:
        """0ms Intent Gate: returns (kind, reply) where kind is 'stop' | 'chat' | 'ignore' | 'task'."""
        import re as _re

        t = (raw_text or "").strip().strip("?.! ").strip()
        if not t:
            return "ignore", ""
        low = _re.sub(r"\s+", " ", t.lower())

        # 1. Explicit Stop / Cancel / Already-Finished guard (NEVER launch a new LLM run!)
        if _re.match(
            r"^(?:stop(?:\s+(?:it|that|now|everything|all|freedive|please|doing\s+that|talking|speaking))?|"
            r"stop[\s,]+(?:you\s+)?(?:finished|done)\b.*|"
            r"cancel(?:\s+(?:it|that|this|everything))?|abort|never\s*mind|forget\s+it|shut\s+up|be\s+quiet|"
            r"that'?s\s+(?:enough|all|it)|(?:you\s+)?finished\s+it\b.*|(?:we'?re|i'?m|it'?s|so|all)\s+done\b.*)$",
            low,
        ):
            return "stop", "Stopped."

        # 2. Praise / Appreciation (0ms friendly reply, zero desktop clicks!)
        if _re.match(
            r"^(?:(?:good|great|nice|awesome|amazing)\s+(?:job|work)|well\s+done|thank(?:s|\s+you)(?:\s+so\s+much)?|"
            r"bravo|perfect|you'?re\s+(?:the\s+best|awesome|great))(?:\s*,?\s*(?:buddy|bro|man|dude|freedive))?$",
            low,
        ):
            return "chat", "Anytime!"

        # 3. Conversational greetings / listening checks / exclamations with NO actionable task
        _TASK_CUE = _re.compile(
            r"\b(?:open|close|play|pause|resume|search|find|click|press|type|write|create|make|draft|"
            r"scroll|turn|mute|unmute|switch|focus|go|watch|ask|gemini|maximize|minimize|refresh|reload|"
            r"add|schedule|copy|paste|save|delete|summarize|explain|read|check|volume|louder|quieter|"
            r"tab|tabs|chrome|youtube|word|excel|calendar|notepad|settings|pdf|screen|file|folder)\b",
            _re.I,
        )
        if _re.match(r"^(?:can\s+you\s+hear\s+me|you\s+hear\s+(?:me|what\s+i'?m\s+saying)|are\s+you\s+(?:there|listening))$", low):
            return "chat", "Yes, I'm here and listening!"
        if _re.match(r"^(?:can\s+you|could\s+you|would\s+you|please|will\s+you)$", low):
            return "ignore", ""
        if _re.match(r"^(?:how\s+about\s+that|next\s+time[\s,]+(?:yes\s+)?i(?:'m|\s+am)\s+here|good\s+luck\b.*|to\s+you,\s+\w+|can\s+you\s+take\s+us)$", low):
            return "ignore", ""
        # Self-UI / hotkey echo guard ("Control Space, I share this mic Press to talk...")
        if _re.search(r"\b(?:control\s+space.*press\s+to\s+talk|press\s+to\s+talk.*control\s+space)\b", low):
            return "ignore", ""
        if _re.match(r"^(?:hi|hello|hey)(?:[\s,!]+|$)", low) and not _TASK_CUE.search(low):
            return "chat", "Hey! Tell me what you'd like me to do."

        # 4. Always-On VAD ambient-speech guard: drop pure side-chatter with no command/question cue
        if from_vad:
            _QUESTION_CUE = _re.compile(
                r"\b(?:what|who|where|when|why|how\s+(?:much|many|do|to|is|are|can)|which|is\s+the|are\s+there|tell\s+me)\b",
                _re.I,
            )
            _FOLLOWUP_CUE = _re.compile(
                r"\b(?:again|more|back|forward|next|previous|louder|quieter|bigger|smaller|undo|redo|retry|instead)\b",
                _re.I,
            )
            if not (_TASK_CUE.search(low) or _QUESTION_CUE.search(low) or _FOLLOWUP_CUE.search(low)):
                return "ignore", ""

        return "task", ""

    def transcribe_async(self, pcm: bytes, rate: int, callback: Callable[[str, str | None], None]) -> None:
        """Transcribe recorded PCM16 audio on the background loop and invoke callback(text, error)."""
        if len(pcm) < 4800:  # < 0.15s
            callback("", None)
            return
        # Silence gate: skip pure silence / accidental Ctrl+Space taps in 0ms instead of making Whisper loop!
        try:
            import array

            samples = array.array("h")
            samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
            if samples and max(abs(min(samples)), abs(max(samples))) < 320:
                callback("", None)
                return
        except Exception:
            pass

        async def _do():
            try:
                stt = await asyncio.to_thread(self._get_or_load_stt, self.settings.stt)
                raw = await stt.transcribe(pcm, rate)
                text = self.filter_english_transcript(raw)
                callback(text, None)
            except Exception as exc:
                callback("", str(exc))

        asyncio.run_coroutine_threadsafe(_do(), self._loop)

    def _record_recent(self, user_text: str, summary: str) -> None:
        now = time.monotonic()
        self._recent_turns.append((now, user_text[:100], (summary or "Done")[:100]))
        self._recent_turns = [t for t in self._recent_turns[-4:] if now - t[0] <= 60.0]

    def _get_recent_context(self, current_task: str = "") -> list[str]:
        import re as _re

        now = time.monotonic()
        self._recent_turns = [t for t in self._recent_turns[-4:] if now - t[0] <= 60.0]
        if not self._recent_turns:
            return []
        # Gate context injection so unrelated past turns never hijack a fresh request!
        if current_task and not _re.search(
            r"\b(?:it|that|this|them|those|again|too|also|same|previous|last|more|didn'?t|did\s+not|"
            r"still|instead|else|another|both|there|here|already|didn|forgot)\b",
            current_task,
            _re.I,
        ):
            return []
        return [f'User: "{u}" -> {s}' for _ts, u, s in self._recent_turns[-2:]]

    def steer_active_task(self, instruction: str) -> bool:
        """Inject a live mid-task steering update ('No, the other file') without restarting the active task."""
        clean = (instruction or "").strip()
        if not clean or not self._busy:
            return False
        with self._steering_lock:
            self._steering_queue.append(clean)
        self.on_log(f"Steering active task: {clean!r}")
        self.on_step(f'↳ Steered: "{clean[:38]}"', "done", 0.0)
        return True

    def pull_steering(self) -> list[str]:
        with self._steering_lock:
            items = list(self._steering_queue)
            self._steering_queue.clear()
        return items

    def _try_handle_skydive_meta_command(self, norm_text: str) -> str | None:
        """0ms natural commands for clearing annotations, customizing overlay style, and changing cursor speed."""
        import re as _re

        t = (norm_text or "").strip().rstrip("?.! ").strip()
        low = _re.sub(r"\s+", " ", t.lower())

        # 1. Clear annotations / drawings / notes
        if _re.match(
            r"^(?:(?:please|can\s+you|could\s+you)\s+)*"
            r"(?:clear|hide|remove|dismiss)\s+(?:all\s+)?(?:the\s+)?"
            r"(?:annotations?|marks?|drawings?|ink|highlights?|circles?|arrows?|notes?|overlays?)$",
            low,
        ):
            self.on_draw("clear", {})
            return "Cleared all on-screen annotations."

        # 2. Customize cursor speed ("set cursor speed to slow", "move faster", "teaching speed")
        m_spd = _re.match(
            r"^(?:(?:please|can\s+you|could\s+you)\s+)*"
            r"(?:(?:set|change|make)\s+(?:the\s+)?(?:cursor|mouse|pointer)\s+speed\s+(?:to\s+)?|"
            r"(?:move|go|click)\s+)(slow|slower|teaching|default|normal|medium|fast|faster|fastest|instant)$",
            low,
        )
        if m_spd:
            tok = m_spd.group(1)
            new_spd = "slow" if tok in ("slow", "slower", "teaching") else (
                "fastest" if tok in ("fast", "faster", "fastest", "instant") else "default"
            )
            self.settings.cursor_speed = new_spd
            save_settings(self.settings)
            if self.on_speed_change:
                self.on_speed_change(new_spd)
            lbl = {"slow": "Slow / Teaching", "default": "Default", "fastest": "Fastest"}[new_spd]
            return f"Cursor speed set to {lbl}."

        # 3. Reset overlay colors
        if _re.match(r"^(?:reset|restore)\s+(?:the\s+)?overlay(?:\s+(?:colors?|style|theme))?$", low):
            self.settings.overlay_bg_color = "#111614"
            self.settings.overlay_text_color = "#F0FDF4"
            self.settings.overlay_accent_color = "#22C55E"
            self.settings.overlay_opacity = 0.94
            save_settings(self.settings)
            if self.on_style_change:
                self.on_style_change({
                    "bg": self.settings.overlay_bg_color,
                    "text": self.settings.overlay_text_color,
                    "accent": self.settings.overlay_accent_color,
                    "opacity": self.settings.overlay_opacity,
                })
            return "Reset overlay colors to FreeDive Emerald."

        # 4. Change overlay background / text / accent color ("change the text background to dark gray")
        m_col = _re.match(
            r"^(?:(?:please|can\s+you|could\s+you)\s+)*"
            r"(?:change|set|make)\s+(?:the\s+)?(?:overlay\s+|note\s+|annotation\s+)?"
            r"(text\s+background|background|bg|text|font|accent|border|highlight)(?:\s+color)?\s+(?:to\s+|be\s+)?(.+)$",
            low,
        )
        if m_col:
            prop = m_col.group(1).strip()
            hex_c = parse_color_name(m_col.group(2))
            if hex_c:
                if "background" in prop or prop == "bg":
                    self.settings.overlay_bg_color = hex_c
                    what = "overlay background"
                elif prop in ("text", "font"):
                    self.settings.overlay_text_color = hex_c
                    what = "overlay text"
                else:
                    self.settings.overlay_accent_color = hex_c
                    what = "overlay accent"
                save_settings(self.settings)
                if self.on_style_change:
                    self.on_style_change({
                        "bg": self.settings.overlay_bg_color,
                        "text": self.settings.overlay_text_color,
                        "accent": self.settings.overlay_accent_color,
                        "opacity": self.settings.overlay_opacity,
                    })
                return f"Updated {what} color to {m_col.group(2).strip()}."

        # 5. Change overlay opacity ("set overlay opacity to 80%")
        m_op = _re.match(
            r"^(?:(?:please|can\s+you|could\s+you)\s+)*"
            r"(?:change|set|make)\s+(?:the\s+)?(?:overlay|note|text)\s+opacity\s+(?:to\s+)?(\d{2,3})\s*%?$",
            low,
        )
        if m_op:
            pct = max(35, min(100, int(m_op.group(1))))
            self.settings.overlay_opacity = round(pct / 100.0, 2)
            save_settings(self.settings)
            if self.on_style_change:
                self.on_style_change({
                    "bg": self.settings.overlay_bg_color,
                    "text": self.settings.overlay_text_color,
                    "accent": self.settings.overlay_accent_color,
                    "opacity": self.settings.overlay_opacity,
                })
            return f"Set overlay opacity to {pct}%."

        return None

    def run_task(self, text: str, target_hwnd: int = 0, *, from_vad: bool = False) -> None:
        clean = (text or "").strip()
        if not clean:
            return
        norm_preview = self.normalize_english_intent(clean)
        intent_kind, canned = self.classify_intent(norm_preview, from_vad=from_vad)
        if intent_kind == "ignore":
            self.on_log(f"IntentGate ignored: {clean!r}")
            return
        if intent_kind == "stop":
            self.pull_steering()
            self.stop_current("stopped by voice")
            self.on_draw("clear", {})
            self.on_step("Stopped", "done", 0.0)
            self.on_state("paused", "Stopped")
            self.on_task_done("stopped", canned)
            return
        # 0ms Skydive overlay/speed/annotation commands work even mid-task without interrupting!
        meta_reply = self._try_handle_skydive_meta_command(norm_preview)
        if meta_reply is not None:
            self.on_say(meta_reply)
            self.on_step(meta_reply, "done", 0.0)
            if not self._busy:
                self.on_state("done", "Done")
                self.on_task_done("done", meta_reply)
            return
        if intent_kind == "chat":
            self.on_say(canned)
            self.on_step(canned, "done", 0.0)
            if not self._busy:
                self.on_state("done", "Done")
                self.on_task_done("done", canned)
            return
        # Mid-Task Steering: if a task is ALREADY running, inject steering instead of restarting from scratch!
        if self._busy:
            self.steer_active_task(norm_preview)
            return
        # Clear any stale steering queue before launching a fresh task
        self.pull_steering()
        self.stop_current("replaced by new request")
        fut = asyncio.run_coroutine_threadsafe(
            self._run_task_serialized(clean, target_hwnd), self._loop
        )
        fut.add_done_callback(self._log_future_exception)
        self._current_future = fut

    def _log_future_exception(self, fut) -> None:
        try:
            exc = fut.exception()
            if exc is not None:
                self.on_log(f"Task exception: {type(exc).__name__}: {exc}")
        except Exception:
            pass

    async def _run_task_serialized(self, task_text: str, target_hwnd: int = 0) -> None:
        if self._run_lock is None:
            self._run_lock = asyncio.Lock()
        async with self._run_lock:
            try:
                await self._run_task_async(task_text, target_hwnd=target_hwnd)
            finally:
                self._busy = False

    @staticmethod
    def normalize_english_intent(task_text: str) -> str:
        """Normalize English casual speech & common Whisper phonetic slips (zero latency)."""
        import re as _re

        norm_task = task_text.strip().lstrip("-•*—– \"'\t").strip()
        for pat, rep in [
            (r"\bgogill\.com\b", "google.com"),
            (r"\bgogill\b", "Google"),
            (r"\bgoogle\s+(?:crone|crown|cran|crop|crump|crum|crome|chrom)\b", "Google Chrome"),
            (r"\b(?:tidal|tailor)\s+swift\b", "Taylor Swift"),
            (r"\b(?:the|this)\s+example\b", "the exam"),
            (r"\baim\s+training\b", "aim trainer"),
            (r"\bshrimp\s+test\b", "chimp test"),
            (r"\bsequence\s+of\s+memory\b", "sequence memory"),
            (r"\banti[\s\-]+gravity\b", "Antigravity"),
            (r"\b(?:you|your)\s+tube\b", "YouTube"),
            (r"\bopen\s+youtube\s+and\s+set\b", "open YouTube and search"),
            (r"^\s*i'?ll\s+open\b", "open"),
            (r"\bopen\s+google\s+maps\s+(?:and|in)\s+(?:google\s+)?chrome\b", "open Google Maps"),
            (r"\bmr\.?\s+beast\b", "MrBeast"),
            (r"\bnote\s+pad\b", "Notepad"),
            (r"\bmicrosoft\s+world\b", "Microsoft Word"),
            (r"\btrading\s+(?:you|view)\b", "TradingView"),
            (r"\blisterface\b", "MrBeast"),
            (r"\bmister\s+beast\b", "MrBeast"),
            (r"\b(?:3\s*dive|tree\s*dive|free\s*dive)\b", "FreeDive"),
            (r"\bopen\s+(?:a\s+)?new\s+job\b", "open a new tab"),
            (r"\bset\s+of\s+your\s+home\b", "instead of Yahoo"),
            (r"\bsomewhere\s+about\b", "summary about"),
            (
                r"\boften\b(?=\s+(?:youtube|google|chrome|notepad|word|excel|settings|tradingview|discord|spotify|a\s+new\s+tab|the\b))",
                "open",
            ),
            (r"^\s*then\s+you\b", "Can you"),
            (r"\bset\s+for\s+youtube\b", "search YouTube"),
            (r"^\s*turn\s+(?:you|it)\s+up\b", "turn up volume"),
            (
                r"^\s*up\s+in\s+(a\s+new\s+tab|new\s+tab|google\s+chrome|chrome|youtube|notepad|word|excel|discord|spotify|settings|tradingview|gemini)\b",
                r"open \1",
            ),
        ]:
            norm_task = _re.sub(pat, rep, norm_task, flags=_re.I)
        return norm_task

    async def _run_task_async(self, task_text: str, target_hwnd: int = 0) -> None:
        self._busy = True
        self.settings.apply_env()
        mode = self.settings.mode  # background | drive | guide | dry-run
        background = mode == "background"
        live = mode in ("background", "drive")
        guide = mode == "guide"

        self.on_state("thinking", "Finding target…")
        self.on_log(f"Starting ({mode}): {task_text}")

        # Normalize English casual speech & common Whisper phonetic slips (zero latency!)
        import re as _re

        norm_task = self.normalize_english_intent(task_text)
        # Natural Teach Mode detection ("show me where X is", "highlight settings", "where is the Save button")
        if not guide and is_teach_request(norm_task):
            guide = True
            live = False

        # Strip casual conversational fillers (leading AND trailing politeness) for Tier 0 single-action matching
        clean_cmd = _re.sub(
            r"^(?:(?:okay|ok|alright|so|well|now|um|uh|hey|hi|please|freefall|freedive)[,\s]+|"
            r"(?:can\s+you|could\s+you|would\s+you|and\s+you|i\s+want\s+(?:you\s+)?to|just)\s+|"
            r"i\s+(?=(?:open|play|click|press|scroll|search|zoom|type|start|launch|close)\b))+",
            "",
            norm_task,
            flags=_re.I,
        ).rstrip("?.!").strip()
        clean_cmd = _re.sub(r"(?:,\s*|\s+)(?:please|thanks|thank\s+you|buddy|bro)$", "", clean_cmd, flags=_re.I).strip()

        # Check continuous Screen Monitoring / Watch commands FIRST ("watch my screen...", "tell me when...", "stop watching")
        if _re.match(r"^(?:stop|cancel|end|turn\s+off)\s+(?:watching|monitoring|the\s+watch|the\s+monitor)\b", clean_cmd, _re.I):
            had = self.stop_watch()
            reply = "Stopped monitoring your screen." if had else "I wasn't watching anything right now."
            self.on_say(reply)
            self.on_step(reply, "done", 0.05)
            self.on_state("done", "Done")
            self.on_task_done("done", reply)
            self._busy = False
            return

        m_watch = _re.match(
            r"^(?:(?:keep\s+)?(?:watch|monitor)(?:ing)?(?:\s+(?:my\s+screen|this\s+page|this|for))?\s+|"
            r"(?:tell|alert|notify|let)\s+me\s+(?:know\s+)?(?:when|if|as\s+soon\s+as)\s+)(.+)$",
            clean_cmd,
            _re.I,
        )
        if m_watch and not guide:
            raw_watch = m_watch.group(1).strip()
            continuous = bool(_re.search(r"\b(?:keep|always|whenever|every\s+time|continuously)\b", clean_cmd, _re.I))
            action_task = ""
            # Split optional follow-up action ("... and click Skip Ad" / "and click Skip Ad whenever it pops up")
            m_act = _re.search(r"(?:^|\s+)(?:and|then)\s+((?:click|press|open|pause|play|close|type|scroll)\b.+)$", raw_watch, _re.I)
            if m_act:
                full_act = m_act.group(1).strip()
                action_task = _re.sub(r"\s+(?:whenever|when|if|as\s+soon\s+as|every\s+time)\b.*$", "", full_act, flags=_re.I).strip()
                goal_text = raw_watch[: m_act.start()].strip() or full_act
            else:
                goal_text = _re.sub(r"^(?:and\s+)?(?:tell|alert|notify|let)\s+me\s+(?:know\s+)?(?:when|if)\s+", "", raw_watch, flags=_re.I).strip()
            self.start_watch(goal_text, action_task=action_task, continuous=continuous)
            reply = (
                f'Watching continuously for "{goal_text[:50]}"'
                + (f' — will "{action_task[:40]}" when seen.' if action_task else ".")
            )
            self.on_say(reply)
            self.on_step(reply, "done", 0.05)
            self._record_recent(norm_task, reply)
            self.on_state("done", "Watching…")
            self.on_task_done("done", reply)
            self._busy = False
            return

        # Direct "Ask Gemini ..." / "Use Gemini to ..." fast lane (zero API key — uses your signed-in Chrome Gemini!)
        m_gem = _re.match(r"^(?:ask\s+gemini(?:\s+to|\s+about)?|use\s+gemini\s+to)\s+(.+)$", clean_cmd, _re.I)
        if m_gem and not guide:
            g_q = m_gem.group(1).strip()
            if g_q:
                from .gemini_bridge import ask_gemini_app

                self.on_state("working", "Asking Google Gemini…")
                self.on_step(f'Asking Gemini: "{g_q[:34]}"', "working", 0.0)
                if not live:
                    msg = f'Would ask Gemini: "{g_q}" (dry-run)'
                    self.on_step(msg, "done", 0.05)
                    self.on_state("done", "Done")
                    self.on_task_done("done", msg)
                    self._busy = False
                    return
                is_visual_gen = bool(
                    _re.search(
                        r"\b(?:make|generate|create|draw|render|design)\s+(?:me\s+)?(?:a|an)?\s*"
                        r"(?:picture|image|photo|drawing|illustration|artwork|logo|video|clip|animation)\b",
                        g_q,
                        _re.I,
                    )
                )
                ok_g, g_reply = await asyncio.to_thread(
                    ask_gemini_app,
                    g_q if is_visual_gen else f"{g_q}\n(Give a clear, concise answer with no filler.)",
                    return_to_hwnd=target_hwnd,
                    visual_mode=is_visual_gen,
                )
                if ok_g:
                    self._record_recent(norm_task, g_reply[:160])
                    self.on_step("Got response from Google Gemini", "done", 0.0)
                    self.on_draw("show_card", {"title": "Gemini Answer", "text": g_reply[:1400]})
                    self.on_say(g_reply[:450])
                    self.on_state("done", "Done")
                    self.on_task_done("done", g_reply[:450])
                else:
                    self.on_step(f"Gemini error: {g_reply[:36]}", "error", 0.0)
                    self.on_state("error", "Gemini error")
                    self.on_task_done("error", g_reply)
                self._busy = False
                return

        # Direct Gemini-boosted Word (.docx) & Excel (.xlsx) fast lanes when gemini_boost is enabled!
        if self.settings.gemini_boost and not guide:
            m_gdoc = _re.match(
                r"^(?:write|create|make|draft)\s+(?:me\s+)?(?:a\s+)?(?:detailed\s+|short\s+|full\s+|professional\s+)?"
                r"(?:word\s+)?(?:document|doc|essay|report)\s+(?:about|on|for)\s+(.+)$",
                clean_cmd,
                _re.I,
            )
            if m_gdoc:
                topic = m_gdoc.group(1).strip().rstrip(".")
                title = topic[:50].title()
                self.on_state("working", "Drafting with Gemini…")
                self.on_step(f'Drafting Word doc via Gemini: "{title[:28]}"', "working", 0.0)
                if not live:
                    msg = f'Would draft Word doc "{title}.docx" via Gemini (dry-run)'
                    self.on_step(msg, "done", 0.05)
                    self.on_state("done", "Done")
                    self.on_task_done("done", msg)
                    self._busy = False
                    return
                from .gemini_bridge import ask_gemini_app
                from .office_tools import create_word_document

                ok_g, g_reply = await asyncio.to_thread(
                    ask_gemini_app,
                    f"Write a well-structured document titled '{title}' about: {topic}. Use # for section headings and clean paragraphs. Output ONLY the document content with no intro.",
                    return_to_hwnd=target_hwnd,
                )
                if ok_g:
                    ok_d, path_or_err, fname = await asyncio.to_thread(
                        create_word_document, title, g_reply, open_after=True
                    )
                    if ok_d:
                        msg = f'Drafted with Gemini and opened "{fname}" on your Desktop.'
                        self._record_recent(norm_task, msg)
                        self.on_step(f'Created "{fname}" via Gemini', "done", 0.0)
                        self.on_say(msg)
                        self.on_state("done", "Done")
                        self.on_task_done("done", msg)
                    else:
                        self.on_state("error", "Doc error")
                        self.on_task_done("error", path_or_err)
                else:
                    self.on_state("error", "Gemini error")
                    self.on_task_done("error", g_reply)
                self._busy = False
                return

            m_gxls = _re.match(
                r"^(?:create|make|build|generate)\s+(?:me\s+)?(?:an?\s+)?(?:excel\s+)"
                r"(?:(?:budget|expense|tracker|schedule|plan|report|inventory)\s+)?"
                r"(?:sheet|spreadsheet|workbook|table|file)?(?:\s+(?:for|about|of|with)\s+)?(.+)$",
                clean_cmd,
                _re.I,
            )
            if m_gxls:
                topic = m_gxls.group(1).strip().rstrip(".")
                title = (topic[:45] or "Spreadsheet").title()
                self.on_state("working", "Building Excel with Gemini…")
                self.on_step(f'Building Excel via Gemini: "{title[:28]}"', "working", 0.0)
                if not live:
                    msg = f'Would build Excel "{title}.xlsx" via Gemini (dry-run)'
                    self.on_step(msg, "done", 0.05)
                    self.on_state("done", "Done")
                    self.on_task_done("done", msg)
                    self._busy = False
                    return
                from .gemini_bridge import ask_gemini_app
                from .office_tools import create_excel_spreadsheet

                ok_g, g_reply = await asyncio.to_thread(
                    ask_gemini_app,
                    f"Create an Excel spreadsheet for: {clean_cmd}. Reply ONLY with plain comma-separated rows separated by newlines (first row headers, numeric values without currency symbols, Excel formulas like =SUM(B2:B5) where helpful). No markdown, no explanations.",
                    return_to_hwnd=target_hwnd,
                )
                if ok_g:
                    ok_x, path_or_err, fname = await asyncio.to_thread(
                        create_excel_spreadsheet, title, g_reply, open_after=True
                    )
                    if ok_x:
                        msg = f'Built with Gemini and opened "{fname}" on your Desktop.'
                        self._record_recent(norm_task, msg)
                        self.on_step(f'Created "{fname}" via Gemini', "done", 0.0)
                        self.on_say(msg)
                        self.on_state("done", "Done")
                        self.on_task_done("done", msg)
                    else:
                        self.on_state("error", "Excel error")
                        self.on_task_done("error", path_or_err)
                else:
                    self.on_state("error", "Gemini error")
                    self.on_task_done("error", g_reply)
                self._busy = False
                return

        # 0. FAST EXACT UIA & INSTANT APP/SITE/MEDIA/WINDOW/BENCHMARK LAUNCH PATH (0.05–0.8s)
        # 000. Screen-Aware Real-Time Reflex Engine for ALL 8 Human Benchmark Exams
        # (Reaction Time, Aim Trainer, Number/Verbal/Sequence/Visual Memory, Chimp Test, Typing Test)
        # Always inspects live Chrome URL + UIA text first — NEVER guesses the wrong exam or hijacks other pages!
        if not guide and live:
            from .fast_planner import _hwnd_title as _get_win_title

            active_title = (_get_win_title(target_hwnd) if target_hwnd else "").lower()
            is_hb_win = "human benchmark" in active_title
            wants_specific_hb = bool(
                _re.search(
                    r"\b(?:aim\s+train|hit\s+\d+\s+targets?|middle\s+cursor|reaction\s+time|"
                    r"number\s+memory|verbal\s+memory|sequence\s+memory|visual\s+memory|"
                    r"memory\s+(?:exam|test)|chimp\s+test|chimpanzee|typing\s+(?:exam|test))\b",
                    norm_task,
                    _re.I,
                )
            )
            wants_generic_exam = bool(
                _re.search(
                    r"\b(?:do\s+(?:this|the|that)\b|start\s+(?:the\s+|this\s+)?(?:exam|test)\b|"
                    r"do\s+it\b|all\s+the\s+way\s+through|do\s+every\s+step|start\s+over|"
                    r"try\s+again|play\s+this|complete\s+(?:this|the)\b|\bexam\b|\btargets?\b)\b",
                    norm_task,
                    _re.I,
                )
            )
            if (is_hb_win and (wants_specific_hb or wants_generic_exam)) or wants_specific_hb:
                from .reflex_runner import EXAM_LABELS, auto_run_human_benchmark, identify_human_benchmark_exam
                from .uia_bridge import _bring_to_foreground, find_target_window

                hb_hwnd = target_hwnd
                if not is_hb_win:
                    with __import__("uiautomation").UIAutomationInitializerInThread():
                        w_hb = find_target_window(hint="Human Benchmark", strict=True)
                        if w_hb is not None:
                            hb_hwnd = int(w_hb.NativeWindowHandle or 0)
                            active_title = (w_hb.Name or "").lower()
                            is_hb_win = True
                if is_hb_win and hb_hwnd:
                    _bring_to_foreground(hb_hwnd)
                    exam_id = await asyncio.to_thread(identify_human_benchmark_exam, hb_hwnd, norm_task)
                    if exam_id != "unknown":
                        exam_lbl = EXAM_LABELS.get(exam_id, exam_id)
                        self.on_log(f"Fast-lane [human_benchmark]: recognized {exam_lbl} ({exam_id})")
                        killswitch = KillSwitch()
                        self._current_kill = killswitch
                        self.on_state("working", f"Running {exam_lbl}…")
                        try:
                            ok_hb, msg_hb, _ex = await asyncio.to_thread(
                                auto_run_human_benchmark,
                                hb_hwnd,
                                hint=norm_task,
                                exam_override=exam_id,
                                killswitch=killswitch,
                                on_fly=self.on_fly,
                                on_step=self.on_step,
                            )
                        finally:
                            self._current_kill = None
                        self.on_log(f"Fast-lane [human_benchmark:{exam_id}]: ok={ok_hb} msg={msg_hb}")
                        if ok_hb:
                            self._record_recent(norm_task, msg_hb)
                            self.on_say(msg_hb)
                            self.on_state("done", "Done")
                            self.on_task_done("done", msg_hb)
                        else:
                            self.on_state("paused", msg_hb[:30])
                            self.on_task_done("stopped" if "stopped" in msg_hb.lower() else "done", msg_hb)
                        self._busy = False
                        return
                    self.on_log("Fast-lane [human_benchmark]: not on a specific test page — falling through to AI planner")

        # 00a. System Audio Volume & Mute fast-lane (0.05s — real VK_VOLUME_UP/DOWN/MUTE, NEVER PowerShell Get-Volume!)
        if not guide:
            m_vol_up = _re.match(
                r"^(?:(?:turn|put)\s+(?:the\s+)?volume\s+up|(?:turn|bring)\s+up\s+(?:the\s+)?volume|"
                r"(?:increase|raise)\s+(?:the\s+)?volume|volume\s+up|louder)(?:\s+(?:in\s+.+))?$",
                clean_cmd,
                _re.I,
            )
            m_vol_dn = _re.match(
                r"^(?:(?:turn|put)\s+(?:the\s+)?volume\s+down|(?:turn|bring)\s+down\s+(?:the\s+)?volume|"
                r"(?:decrease|lower)\s+(?:the\s+)?volume|volume\s+down|quieter)(?:\s+(?:in\s+.+))?$",
                clean_cmd,
                _re.I,
            )
            m_vol_mute = _re.match(
                r"^(?:mute|unmute)(?:\s+(?:the\s+|my\s+)?(?:volume|sound|audio|pc|computer|speakers))?$",
                clean_cmd,
                _re.I,
            )
            if m_vol_up or m_vol_dn or m_vol_mute:
                key_name = "volumeup" if m_vol_up else ("volumedown" if m_vol_dn else "mute")
                reps = 1 if m_vol_mute else 5
                msg = "Turned volume up." if m_vol_up else ("Turned volume down." if m_vol_dn else "Toggled mute.")
                if live:
                    exec_backend = make_input_backend(True)
                    for _ in range(reps):
                        _send_hotkey([key_name], backend=exec_backend)
                        await asyncio.sleep(0.02)
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f"{msg} (dry-run)", "done", 0.05)
                if live and not m_vol_mute:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # 00a2. Instant Video/YouTube seek ("go to minute 5", "skip forward 2 minutes", "go back 30 seconds")
        if not guide:
            m_seek_min = _re.match(r"^(?:go|jump|skip)\s+to\s+minute\s+(\d{1,2})$", clean_cmd, _re.I)
            m_seek_rel = _re.match(
                r"^(?:skip|go|fast)\s+(forward|ahead|back|backward)\s+(\d{1,3})\s*(min(?:ute)?s?|sec(?:ond)?s?)$",
                clean_cmd,
                _re.I,
            )
            if m_seek_min or m_seek_rel:
                if m_seek_min:
                    mins_n = max(0, min(15, int(m_seek_min.group(1))))
                    steps_10s = mins_n * 6
                    seek_msg = f"Jumped to minute {mins_n}."
                    if live:
                        if target_hwnd:
                            focus_hwnd(target_hwnd)
                            await asyncio.sleep(0.05)
                        exec_backend = make_input_backend(True)
                        _send_hotkey(["0"], backend=exec_backend)
                        await asyncio.sleep(0.06)
                        for _ in range(steps_10s):
                            _send_hotkey(["l"], backend=exec_backend)
                            await asyncio.sleep(0.02)
                else:
                    direction = m_seek_rel.group(1).lower()
                    amt = max(1, int(m_seek_rel.group(2)))
                    unit = m_seek_rel.group(3).lower()
                    secs = amt * 60 if unit.startswith("min") else amt
                    steps_10s = max(1, min(60, round(secs / 10.0)))
                    skey = "j" if direction.startswith("back") else "l"
                    seek_msg = f"Skipped {direction} {amt} {unit}."
                    if live:
                        if target_hwnd:
                            focus_hwnd(target_hwnd)
                            await asyncio.sleep(0.05)
                        exec_backend = make_input_backend(True)
                        for _ in range(steps_10s):
                            _send_hotkey([skey], backend=exec_backend)
                            await asyncio.sleep(0.02)
                self._record_recent(norm_task, seek_msg)
                self.on_step(seek_msg if live else f"{seek_msg} (dry-run)", "done", 0.1)
                if live:
                    self.on_say(seek_msg)
                self.on_state("done", "Done")
                self.on_task_done("done", seek_msg)
                self._busy = False
                return

        # 00b-intel. Apex Intelligence Lane 1: Real YouTube Video Transcript Summarizer (ZERO hallucination!)
        # Handles: "open a YouTube video on <topic> and give me a summary", "summarize this YouTube video",
        # "summarize a YouTube video about <topic>", even with "don't want to watch / use Gemini"!
        if not guide and _re.search(r"\b(?:summar(?:ize|y|ise)|tl;?dr|key\s+(?:points?|takeaways?)|what\s+does\s+this\s+(?:video|page|article)\s+say)\b", norm_task, _re.I):
            wants_yt_sum = bool(_re.search(r"\b(?:youtube|video)\b", norm_task, _re.I))
            wants_page_sum = bool(_re.search(r"\b(?:this\s+(?:page|article|site|tab|screen|webpage)|current\s+page|what(?:'s|\s+is)\s+on\s+(?:this\s+page|my\s+screen))\b", norm_task, _re.I))
            if wants_yt_sum or wants_page_sum:
                use_gem_sum = bool(_re.search(r"\b(?:gemini|antigravity)\b", norm_task, _re.I))
                wants_open_vid = bool(_re.search(r"\b(?:open|play|pull\s+up)\b", norm_task, _re.I)) and not bool(
                    _re.search(r"\b(?:don'?t|do\s+not|without)\s+open", norm_task, _re.I)
                )
                # Extract explicit YouTube topic if user named one (e.g. "open a YouTube video on how to wind an automatic watch and give me a summary")
                topic_q = ""
                if wants_yt_sum and not _re.search(r"\b(?:this|the\s+current|that)\s+(?:youtube\s+)?video\b", norm_task, _re.I):
                    m_yt_top = _re.search(
                        r"\byoutube\s+video\s+(?:on|about|for|of|explaining|showing)\s+(.+?)(?:\s*(?:and\s+(?:give|tell|make|summarize)|i\s+don'?t\s+want|give\s+me|\.|$))",
                        norm_task,
                        _re.I,
                    )
                    if not m_yt_top:
                        m_yt_top = _re.search(
                            r"\bvideo\s+(?:on|about|for|explaining)\s+(.+?)(?:\s*(?:and\s+(?:give|tell|summarize)|i\s+don'?t\s+want|give\s+me|\.|$))",
                            norm_task,
                            _re.I,
                        )
                    if m_yt_top:
                        raw_top = m_yt_top.group(1).strip(" ,.\"")
                        # Handle self-corrections like "how to wind the watch, or like how to wind an automatic watch"
                        if _re.search(r"\bor\s+like\b", raw_top, _re.I):
                            raw_top = _re.split(r"\bor\s+like\b", raw_top, flags=_re.I)[-1].strip(" ,.\"")
                        topic_q = raw_top

                if not live:
                    msg = f'Would summarize {"YouTube: " + topic_q if topic_q else "current page/video"} (dry-run)'
                    self.on_step(msg, "done", 0.05)
                    self.on_state("done", "Done")
                    self.on_task_done("done", msg)
                    self._busy = False
                    return

                from .uia_bridge import snapshot_elements_with_context
                from .web_intel import (
                    extract_youtube_video_id,
                    fetch_webpage_text,
                    fetch_youtube_info_and_transcript,
                    summarize_content,
                )
                from .win_helpers import open_url_in_chrome, resolve_youtube_first_video

                self.on_state("working", "Reading real content…")
                video_url = ""
                page_url = ""
                fallback_uia_text = ""

                if topic_q:
                    self.on_step(f'Finding YouTube video: "{topic_q[:36]}"', "working", 0.0)
                    video_url = await asyncio.to_thread(resolve_youtube_first_video, topic_q)
                    if wants_open_vid and video_url:
                        await asyncio.to_thread(open_url_in_chrome, video_url)
                        self.on_step("Opened video in Chrome", "done", 0.2)
                else:
                    # Inspect active Chrome URL & visible UIA text
                    _tbl_s, _inf_s, _w_s, ctx_s = await asyncio.to_thread(
                        snapshot_elements_with_context, fallback_hwnd=target_hwnd, limit=50, budget_s=0.40
                    )
                    page_url = (ctx_s.url or "").strip()
                    fallback_uia_text = " · ".join(ctx_s.visible_text or [])
                    if extract_youtube_video_id(page_url):
                        video_url = page_url

                if video_url and extract_youtube_video_id(video_url):
                    self.on_step("Extracting real YouTube transcript…", "working", 0.0)
                    info = await asyncio.to_thread(fetch_youtube_info_and_transcript, video_url)
                    if info.get("ok"):
                        v_title = str(info.get("title") or topic_q or "YouTube Video")
                        v_body = str(info.get("transcript") or info.get("description") or "")
                        self.on_state("thinking", "Summarizing video…")
                        ok_sum, card_txt, spoken_txt = await asyncio.to_thread(
                            summarize_content,
                            v_title,
                            v_body,
                            source_kind="YouTube video",
                            extra_context=str(info.get("description") or ""),
                            use_gemini=use_gem_sum,
                            ollama_model=self.settings.provider,
                            return_to_hwnd=target_hwnd,
                        )
                        if ok_sum:
                            self.on_log(f"Fast-lane [yt_summary]: title={v_title!r} chars={len(v_body)} gem={use_gem_sum}")
                            self._record_recent(norm_task, spoken_txt[:160])
                            self.on_step(f'Summarized "{v_title[:36]}"', "done", 0.0)
                            self.on_draw("show_card", {"title": f"Summary · {v_title[:28]}", "text": card_txt})
                            self.on_say(spoken_txt)
                            self.on_state("done", "Done")
                            self.on_task_done("done", card_txt)
                            self._busy = False
                            return
                elif page_url:
                    self.on_step(f"Reading webpage: {page_url[:40]}", "working", 0.0)
                    pinfo = await asyncio.to_thread(fetch_webpage_text, page_url)
                    p_title = str(pinfo.get("title") or page_url[:40]) if pinfo.get("ok") else page_url[:40]
                    p_body = str(pinfo.get("text") or "") if pinfo.get("ok") else fallback_uia_text
                    if p_body or fallback_uia_text:
                        self.on_state("thinking", "Summarizing page…")
                        ok_sum, card_txt, spoken_txt = await asyncio.to_thread(
                            summarize_content,
                            p_title,
                            p_body or fallback_uia_text,
                            source_kind="webpage",
                            extra_context=fallback_uia_text,
                            use_gemini=use_gem_sum,
                            ollama_model=self.settings.provider,
                            return_to_hwnd=target_hwnd,
                        )
                        if ok_sum:
                            self.on_log(f"Fast-lane [page_summary]: url={page_url!r} chars={len(p_body)}")
                            self._record_recent(norm_task, spoken_txt[:160])
                            self.on_step(f'Summarized "{p_title[:36]}"', "done", 0.0)
                            self.on_draw("show_card", {"title": f"Summary · {p_title[:28]}", "text": card_txt})
                            self.on_say(spoken_txt)
                            self.on_state("done", "Done")
                            self.on_task_done("done", card_txt)
                            self._busy = False
                            return

        # 00b-yt-ts. Apex Intelligence Lane 2: 1-Shot Compound YouTube Play + Latest + Timestamp (&t=Ns!)
        # Handles: "Open YouTube, open MrBeast latest video and start from minute 10" in 0.8s instead of 67s!
        if not guide and _re.search(r"\byoutube\b", norm_task, _re.I) and _re.search(
            r"\b(?:minute\s*(?:number\s*)?\d+|\d+(?:st|nd|rd|th)\s+minute|\b\d{1,2}:\d{2}\b|latest\s+(?:youtube\s+)?video)\b",
            norm_task,
            _re.I,
        ):
            start_secs = 0
            m_min_a = _re.search(r"\bminute\s+(?:number\s+)?(\d{1,3})\b", norm_task, _re.I)
            m_min_b = _re.search(r"\b(\d{1,3})(?:st|nd|rd|th)\s+minute\b", norm_task, _re.I)
            m_mmss = _re.search(r"\b(\d{1,2}):(\d{2})\b", norm_task)
            if m_min_a:
                start_secs = int(m_min_a.group(1)) * 60
            elif m_min_b:
                start_secs = int(m_min_b.group(1)) * 60
            elif m_mmss:
                start_secs = int(m_mmss.group(1)) * 60 + int(m_mmss.group(2))

            want_latest = bool(_re.search(r"\b(?:latest|newest|most\s+recent)\b", norm_task, _re.I))
            # Extract creator / video query cleanly
            yt_compound_q = ""
            for qpat in (
                r"\blatest\s+(?:youtube\s+)?video\s+(?:for|by|of|from)\s+([A-Za-z0-9 ._-]{2,40}?)(?:\s+(?:and|at|from|make|start)\b|[,.]|$)",
                r"\bopen\s+([A-Za-z0-9 ._-]{2,35}?)(?:'s)?\s+(?:latest|newest)\s+(?:youtube\s+)?video\b",
                r"\b(?:open|play|watch)\s+youtube[,\s]+(?:and\s+)?(?:open|play|watch|search(?:\s+for)?)\s+([A-Za-z0-9 ._-]{2,40}?)(?:\s+(?:and|at|from|make|start)\b|[,.]|$)",
                r"\b(?:play|watch|open)\s+([A-Za-z0-9 ._-]{2,40}?)\s+(?:on\s+youtube\s+)?(?:at|from)\s+(?:minute|\d+:\d+)\b",
            ):
                mq = _re.search(qpat, norm_task, _re.I)
                if mq:
                    cand_q = mq.group(1).strip(" ,.\"'")
                    if cand_q and cand_q.lower() not in ("youtube", "the", "a", "video", "it", "the latest video"):
                        yt_compound_q = cand_q
                        break
            if yt_compound_q:
                from .win_helpers import open_url_in_chrome, resolve_youtube_first_video

                if live:
                    watch_url = await asyncio.to_thread(
                        resolve_youtube_first_video, yt_compound_q, latest=want_latest, start_seconds=start_secs
                    )
                    await asyncio.to_thread(open_url_in_chrome, watch_url)
                ts_lbl = f" from {start_secs // 60}:{start_secs % 60:02d}" if start_secs > 0 else ""
                lat_lbl = " latest video" if want_latest else ""
                msg = f'Playing "{yt_compound_q}"{lat_lbl} on YouTube{ts_lbl}.'
                self.on_log(f"Fast-lane [yt_compound]: query={yt_compound_q!r} latest={want_latest} t={start_secs}s")
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f"{msg} (dry-run)", "done", 0.4)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # 00b. Instant YouTube Play-First-Video fast-lane (~0.8s — plays top video even without saying "on YouTube"!)
        m_yt_play = _re.match(
            r"^(?:(?:play|watch|put\s+on|listen\s+to)\s+(?:(?:a\s+)?(?:song|video|music)\s+(?:for|by|of)\s+)?(.+?)\s+(?:on\s+)?youtube|"
            r"(?:play|put\s+on|listen\s+to)\s+(?:(?:a\s+)?(?:song|music|track)\s+(?:for|by|of)\s+|(?:a\s+)?video\s+(?:of|about|by)\s+)(.+?)|"
            r"(?:(?:go\s+(?:on|to)|open)\s+youtube\s+(?:and\s+)?|(?:search|find)\s+(?:(?:in\s+(?:the\s+)?search\s+of\s+|on\s+)?youtube\s+)?(?:for\s+)?)(.+?)\s+(?:and|then)\s+(?:play|watch|click|open)\s+(?:the\s+)?(?:first|top|1st)\b.*)$",
            clean_cmd,
            _re.I,
        )
        if m_yt_play and not guide and not _re.search(r"\b(?:on\s+(?:spotify|apple\s+music|netflix|twitch))\b", clean_cmd, _re.I):
            yt_play_q = (m_yt_play.group(1) or m_yt_play.group(2) or m_yt_play.group(3) or "").replace('"', "").replace("'", "").strip(" ,.")
            if yt_play_q:
                from .win_helpers import open_url_in_chrome, resolve_youtube_first_video

                if live:
                    watch_url = await asyncio.to_thread(resolve_youtube_first_video, yt_play_q)
                    await asyncio.to_thread(open_url_in_chrome, watch_url)
                msg = f'Playing "{yt_play_q}" on YouTube.'
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f'Would play "{yt_play_q}" on YouTube (dry-run)', "done", 0.35)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # 00b2. Instant "Open Google Chrome and open/go to <site>" (~0.1s instead of 6 turns / 56s!)
        m_ch_site = _re.match(
            r"^(?:open|launch|start)\s+(?:google\s+)?chrome\s+(?:and\s+)?(?:open|go\s+(?:to|on)|visit|load|have|put)\s+(.+?)(?:\s+(?:on|up|in\s+it))?$",
            clean_cmd,
            _re.I,
        )
        if m_ch_site and not guide and not _re.search(r"\b(?:two|both|tabs|different|separate|search|chat)\b", m_ch_site.group(1), _re.I):
            ch_dest = m_ch_site.group(1).strip(" \"'.")
            if ch_dest and len(ch_dest.split()) <= 3:
                if live:
                    ok_cs, _k_cs, lbl_cs = await asyncio.to_thread(open_target, ch_dest)
                    if not ok_cs:
                        from urllib.parse import quote_plus
                        from .win_helpers import open_url_in_chrome

                        await asyncio.to_thread(open_url_in_chrome, f"https://www.google.com/search?q={quote_plus(ch_dest)}")
                        lbl_cs = ch_dest
                else:
                    lbl_cs = ch_dest
                msg = f"Opened {lbl_cs} in Google Chrome."
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f"{msg} (dry-run)", "done", 0.1)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # 00c. Instant "Open/Add a new tab and open/have <site> [on]" fast-lane (~0.1s — runs BEFORE complex_task!)
        m_nt_site = _re.match(
            r"^(?:(?:open|add|create|make|start)\s+(?:a\s+)?new\s+tab\s+(?:and\s+)?(?:open|go\s+(?:to|on)|visit|load|have|put)\s+(.+?)(?:\s+(?:on|up|in\s+it))?|"
            r"(?:open|go\s+(?:to|on)|visit|load)\s+(.+?)\s+in\s+(?:a\s+)?new\s+tab)$",
            clean_cmd,
            _re.I,
        )
        if m_nt_site and not guide:
            dest_site = (m_nt_site.group(1) or m_nt_site.group(2) or "").strip(" \"'.")
            if dest_site and len(dest_site.split()) <= 4:
                if live:
                    ok_nt, _k_nt, lbl_nt = await asyncio.to_thread(open_target, dest_site)
                    if not ok_nt:
                        from urllib.parse import quote_plus
                        from .win_helpers import open_url_in_chrome

                        await asyncio.to_thread(open_url_in_chrome, f"https://www.google.com/search?q={quote_plus(dest_site)}")
                        lbl_nt = dest_site
                else:
                    lbl_nt = dest_site
                msg = f'Opened {lbl_nt} in a new tab.'
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f"{msg} (dry-run)", "done", 0.1)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # 00d. Instant Close All Browser Tabs / Close Specific App or Tab fast-lane (0.1s — clean WM_CLOSE!)
        if not guide:
            m_close_all = _re.match(
                r"^close\s+all(?:\s+the)?\s+tabs(?:\s+in\s+(?:google\s+)?(chrome|edge|firefox|brave|browser))?$",
                clean_cmd,
                _re.I,
            )
            if m_close_all:
                browser_nm = (m_close_all.group(1) or "chrome").strip()
                if live:
                    from .uia_bridge import close_all_browser_tabs

                    ok_ca, msg = await asyncio.to_thread(close_all_browser_tabs, browser_nm)
                else:
                    ok_ca, msg = True, f"Would close all tabs in {browser_nm.title()} (dry-run)"
                self._record_recent(norm_task, msg)
                self.on_step(msg, "done" if ok_ca else "error", 0.1)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

            m_close_app = _re.match(
                r"^close\s+(?:the\s+|my\s+)?(.+?)(?:\s+(?:app|window|program|tab))?$",
                clean_cmd,
                _re.I,
            )
            if m_close_app:
                c_tgt = m_close_app.group(1).strip(" \"'.")
                if c_tgt and c_tgt.lower() not in ("this", "current", "tab", "this tab", "current tab", "all tabs", "all the tabs"):
                    if live:
                        from .uia_bridge import close_window_or_tab

                        ok_cl, msg = await asyncio.to_thread(close_window_or_tab, c_tgt)
                    else:
                        ok_cl, msg = True, f'Would close "{c_tgt}" (dry-run)'
                    if ok_cl:
                        self._record_recent(norm_task, msg)
                        self.on_step(msg, "done", 0.1)
                        if live:
                            self.on_say(msg)
                        self.on_state("done", "Done")
                        self.on_task_done("done", msg)
                        self._busy = False
                        return

        # 00e. Direct YouTube search shortcut ("go on YouTube and search X", "search YouTube and type X", "YouTube Taylor Swift")
        m_yt_q = _re.match(
            r"^(?:(?:go\s+(?:on|to)|open)\s+youtube\s+(?:and\s+)?(?:search(?:\s+for)?|type|look\s+(?:up|for)|find)\s+|"
            r"(?:search|find)\s+(?:on\s+)?youtube\s+(?:(?:and\s+)?(?:type|search(?:\s+for)?)\s+|for\s+)?|"
            r"(?:open\s+)?youtube\s+)(.+)$",
            clean_cmd,
            _re.I,
        )
        if m_yt_q and not guide and not _re.search(r"\b(?:and\s+(?:play|click|open|watch)|then)\b", m_yt_q.group(1), _re.I):
            yt_q = m_yt_q.group(1).replace('"', "").replace("'", "").strip()
            yt_q = _re.sub(r"^(?:and\s+)?(?:type|search(?:\s+for)?|look\s+(?:up|for)|find)\s+", "", yt_q, flags=_re.I).strip()
            if yt_q and yt_q.lower() not in ("app", "website", "site", "page", "tab", "home", "in chrome", "in google chrome", "in a new tab"):
                from urllib.parse import quote_plus
                from .win_helpers import open_url_in_chrome

                yt_url = f"https://www.youtube.com/results?search_query={quote_plus(yt_q)}"
                if live:
                    await asyncio.to_thread(open_url_in_chrome, yt_url)
                msg = f'Searched YouTube for "{yt_q}".'
                self._record_recent(norm_task, msg)
                self.on_step(msg if live else f'Would search YouTube for "{yt_q}" (dry-run)', "done", 0.15)
                if live:
                    self.on_say(msg)
                self.on_state("done", "Done")
                self.on_task_done("done", msg)
                self._busy = False
                return

        # Skipped for multi-step complex tasks so they run the full Plan-and-Execute loop instead of stopping after step 1.
        complex_task = (not guide) and is_complex_task(norm_task)
        if not guide and not complex_task:
            # 0a0. Instant browser/window navigation hotkeys (0.05s, zero LLM & zero app scan!)
            _INSTANT_HOTKEYS = [
                (r"^(?:(?:open|add|create)\s+(?:a\s+)?)?new\s+tab$", ("ctrl", "t"), "Opened a new tab."),
                (r"^close\s+(?:this\s+|the\s+|current\s+)?tab$", ("ctrl", "w"), "Closed the tab."),
                (r"^reopen\s+(?:the\s+)?(?:last\s+|closed\s+)?tab$", ("ctrl", "shift", "t"), "Reopened the closed tab."),
                (r"^(?:refresh|reload)(?:\s+(?:the\s+|this\s+)?page)?$", ("ctrl", "r"), "Refreshed the page."),
                (r"^go\s+back(?:\s+a\s+page)?$", ("alt", "left"), "Went back."),
                (r"^go\s+forward(?:\s+a\s+page)?$", ("alt", "right"), "Went forward."),
            ]
            for _hk_pat, _hk_keys, _hk_msg in _INSTANT_HOTKEYS:
                if _re.match(_hk_pat, clean_cmd, _re.I):
                    if live:
                        if target_hwnd:
                            focus_hwnd(target_hwnd)
                            await asyncio.sleep(0.05)
                        _send_hotkey(list(_hk_keys))
                    self._record_recent(norm_task, _hk_msg)
                    self.on_step(_hk_msg if live else f"{_hk_msg} (dry-run)", "done", 0.05)
                    if live:
                        self.on_say(_hk_msg)
                    self.on_state("done", "Done")
                    self.on_task_done("done", _hk_msg)
                    self._busy = False
                    return

            # 0a. Instant single app/site open: "Google Chrome", "open Gemini app", "open a dialer", "open sound settings"
            m_open = _re.match(
                r"^(?:(?:open|launch|start|run|go\s+to|visit)(?:\s+up)?\s+)?(?:(?:a|an|the|my)\s+)?(.+?)(?:\s+(?:up|app))?$",
                clean_cmd,
                _re.I,
            )
            cand = (m_open.group(1).strip() if m_open else "").strip("\"'")
            # Normalize natural Office app phrases ("Word documents", "Excel sheet", "PowerPoint slides")
            _OFFICE_APP_ALIASES = {
                "word document": "Microsoft Word",
                "word documents": "Microsoft Word",
                "word doc": "Microsoft Word",
                "word docs": "Microsoft Word",
                "microsoft word document": "Microsoft Word",
                "excel sheet": "Microsoft Excel",
                "excel spreadsheet": "Microsoft Excel",
                "powerpoint presentation": "Microsoft PowerPoint",
                "powerpoint slides": "Microsoft PowerPoint",
            }
            if cand.lower() in _OFFICE_APP_ALIASES:
                cand = _OFFICE_APP_ALIASES[cand.lower()]
            explicit_open = bool(_re.match(r"^(?:open|launch|start|run|go\s+to|visit)\b", clean_cmd, _re.I))
            if cand and len(cand.split()) <= 4 and (explicit_open or "." in cand or cand.lower() in (
                "google chrome", "chrome", "youtube", "google", "google maps", "maps", "notepad", "calculator", "spotify",
                "discord", "steam", "epic games", "antigravity", "vs code", "vscode", "edge",
                "settings", "sound settings", "display settings", "terminal", "file explorer", "explorer",
                "whatsapp", "gmail", "github", "chatgpt", "gemini", "tradingview", "human benchmark",
                "word", "microsoft word", "excel", "microsoft excel", "powerpoint", "microsoft powerpoint", "outlook", "teams",
            )):
                from .win_helpers import _DOMAIN_RE, find_installed_app

                cl = cand.lower()
                is_known = (
                    bool(_DOMAIN_RE.match(cand))
                    or cl.startswith(("http://", "https://", "chrome://", "ms-settings:", "tel:", "ms-phone:"))
                    or await asyncio.to_thread(find_installed_app, cand)
                )
                if is_known:
                    if not live:
                        self.on_step(f'Would open "{cand}" (dry-run)', "done", 0.05)
                        self.on_state("done", "Done")
                        self.on_task_done("done", f'Would open "{cand}"')
                        self._busy = False
                        return
                    ok_open, _kind, opened_lbl = await asyncio.to_thread(open_target, cand)
                    if ok_open:
                        msg = f'Opened {opened_lbl}.'
                        self._record_recent(norm_task, msg)
                        self.on_step(f'Opened "{opened_lbl}"', "done", 0.15)
                        self.on_say(msg)
                        self.on_state("done", "Done")
                        self.on_task_done("done", msg)
                        self._busy = False
                        return

            try:
                fast_res = await asyncio.to_thread(
                    try_fast_uia_task,
                    clean_cmd,
                    fallback_hwnd=target_hwnd,
                    dry_run=not live,
                )
            except Exception:
                fast_res = None
            if fast_res is not None:
                tx, ty = float(fast_res["x"]), float(fast_res["y"])
                cx, cy = cursor_position()
                if abs(tx - cx) + abs(ty - cy) > 20:
                    self.on_draw("trail", {"x1": cx, "y1": cy, "x2": tx, "y2": ty})
                self.on_fly(tx, ty, fast_res["step"][:28])
                self.on_step(fast_res["step"], "done", 0.25)
                self._record_recent(norm_task, fast_res["summary"])
                self.on_state("done", "Done")
                self.on_task_done("done", fast_res["summary"])
                self._busy = False
                return

        if self.settings.provider.startswith("ollama:"):
            ok = await asyncio.to_thread(ensure_ollama_running, 12.0)
            if not ok:
                self._busy = False
                self.on_state("error", "Ollama not running")
                self.on_task_done("error", "Ollama is not running on http://127.0.0.1:11434.")
                return

            # TURBO LOCAL PATH: bypasses FreeDive's 2,200-token Brain prompt + Capturer thread setup
            # and streams directly from Ollama /api/chat with ~180-token KV-cached prompt!
            import re as _re

            instant_query = _re.sub(
                r"^(?:(?:okay|ok|alright|so|well|now|um|uh|hey|hi|please|freefall|freedive)[,\s]+|"
                r"(?:can\s+you|could\s+you|i\s+want\s+(?:you\s+)?to|just)\s+|"
                r"i\s+(?=(?:open|play|click|press|scroll|search|zoom|type)\b))+",
                "",
                norm_task,
                flags=_re.I,
            ).rstrip("?.!").strip()

            clock = SessionClock()
            killswitch = KillSwitch()
            self._current_kill = killswitch
            decider = get_decider("local", load_config(None, {"provider": self.settings.provider, "decider": "local"}))
            uia_elements: dict[int, UIElementInfo] = {}
            exec_backend = make_input_backend(live)
            executor = WindowsDesktopExecutor(
                exec_backend,
                clock,
                killswitch,
                live=live,
                background=background,
                guide=guide,
                target_hwnd=target_hwnd,
                uia_elements=uia_elements,
                on_fly=self.on_fly,
                on_draw=self.on_draw,
                on_say=self.on_say,
                on_step=self.on_step,
            )

            async def fast_gui_confirm(cmd: Command, verdict: Verdict) -> bool:
                fut: asyncio.Future[bool] = self._loop.create_future()
                action_str = _friendly_step(cmd)
                self.on_state("paused", f"Confirm: {action_str}")

                def _done(allowed: bool) -> None:
                    if not fut.done():
                        self._loop.call_soon_threadsafe(fut.set_result, allowed)

                self.on_confirm_request(action_str, verdict.reason, _done)
                try:
                    allowed = await asyncio.wait_for(fut, timeout=35.0)
                except Exception:
                    allowed = False
                if allowed:
                    self.on_state("working", action_str)
                else:
                    self.on_step(f"Cancelled: {action_str}", "error", 0.0)
                return allowed

            gate = SafetyGate(
                decider,
                confirm=fast_gui_confirm,
                live=live,
                confirmations=self.settings.confirmations,
            )

            # Check FreeDive's built-in instant grammar FIRST (<50ms, zero Ollama call!) — skipped for multi-step tasks
            intent = None if (guide or complex_task) else instant.match(
                instant_query,
                platform="windows",
                last_scroll=self._last_scroll,
                now=time.monotonic(),
            )
            if intent is not None:
                try:
                    frame, _jpg, _disp = await asyncio.to_thread(
                        self._fast_planner._grabber.grab, self.settings.max_edge, 65, target_hwnd
                    )
                    ptr = None
                    try:
                        gx, gy = cursor_position()
                        ptr = Mapping.for_frame(frame).to_shot(gx, gy)
                    except Exception:
                        ptr = None
                    lines = instant.plan(intent, frame.width, frame.height, pointer=ptr)
                    if intent.kind == "scroll":
                        self._last_scroll = (
                            time.monotonic(),
                            intent.dx,
                            intent.dy or int(intent.pages * frame.height * 0.85),
                        )
                    err_msg = None
                    for raw_line in lines:
                        parsed = parse_line(raw_line)
                        if not isinstance(parsed, Command):
                            continue
                        v = await gate.check(parsed, frame)
                        v = await gate.finalize(parsed, v)
                        if v.action == "deny":
                            err_msg = v.reason
                            self.on_step(f"Blocked: {v.reason}", "error", 0.0)
                            break
                        exec_res = await executor.execute(parsed, frame)
                        if exec_res.error:
                            err_msg = exec_res.error
                            break
                    if err_msg:
                        self.on_state("error", err_msg[:34])
                        self.on_task_done("error", err_msg)
                    else:
                        self.on_state("done", "Done")
                        self.on_task_done("done", f"Ran: {task_text}")
                except Exception as exc:
                    self.on_state("error", str(exc)[:34])
                    self.on_task_done("error", str(exc))
                finally:
                    executor.release_all()
                    self._current_kill = None
                    self._busy = False
                return

            async def _get_fast_elements(frame: Frame, disp, cur_hwnd: int = 0):
                try:
                    table, infos, win, ctx = await asyncio.to_thread(
                        snapshot_elements_with_context,
                        fallback_hwnd=cur_hwnd or target_hwnd,
                        frame_seq=frame.seq,
                        frame_w=frame.width,
                        frame_h=frame.height,
                        disp_x=disp.x,
                        disp_y=disp.y,
                        disp_w=disp.width_pt,
                        disp_h=disp.height_pt,
                        limit=64,
                        budget_s=0.70,
                    )
                    win_title = ctx.window_title
                    win_hwnd = 0
                    if win is not None:
                        try:
                            win_hwnd = int(win.NativeWindowHandle or 0)
                        except Exception:
                            pass
                    if table is not None and infos:
                        uia_elements.clear()
                        uia_elements.update(infos)
                        return table, win_title, win_hwnd, ctx
                    return None, win_title, win_hwnd, ctx
                except Exception:
                    pass
                return None, "", 0, ScreenContext()

            async def _confirm_high_stakes(action_desc: str, reason: str) -> bool:
                fut: asyncio.Future[bool] = self._loop.create_future()
                self.on_state("paused", f"Confirm: {action_desc[:26]}")
                self.on_say(f"Confirm before I proceed: {reason}. Say yes or press Enter.")

                def _done(allowed: bool) -> None:
                    if not fut.done():
                        self._loop.call_soon_threadsafe(fut.set_result, allowed)

                self.on_confirm_request(action_desc, reason, _done)
                try:
                    allowed = await asyncio.wait_for(fut, timeout=35.0)
                except Exception:
                    allowed = False
                if allowed:
                    self.on_state("working", "Approved — continuing…")
                else:
                    self.on_step(f"Cancelled: {action_desc[:34]}", "error", 0.0)
                return allowed

            executor.cursor_speed = self.settings.cursor_speed
            model_name = self.settings.provider.split(":", 1)[1].strip()
            recent_ctx = self._get_recent_context(norm_task)
            recent_act = (
                self._watcher.recent_activity(limit=4)
                if _re.search(r"\b(?:recent|earlier|before|previous|last\s+window|back\s+to|other\s+window)\b", norm_task, _re.I)
                else []
            )
            spoke_during_run = False

            def _tracked_say(txt: str) -> None:
                nonlocal spoke_during_run
                spoke_during_run = True
                self.on_say(txt)

            executor.on_say = _tracked_say

            # Instant Human Override Watcher: yields control immediately on physical input!
            override_watcher: PhysicalInputOverride | None = None
            if live and self.settings.human_override:
                def _on_human_override(why: str) -> None:
                    if not killswitch.stopped:
                        killswitch.trigger(f"human override ({why})")
                        self.on_step(f"Paused — you took over ({why})", "done", 0.0)
                        self.on_state("paused", "Paused (you took over)")

                # In Drive mode watch mouse + keyboard; in Background mode keep user's mouse free!
                override_watcher = PhysicalInputOverride(
                    on_override=_on_human_override,
                    watch_mouse=not background,
                    watch_keys=not background,
                ).start()

            try:
                status, summary = await self._fast_planner.run(
                    model=model_name,
                    task_text=norm_task,
                    executor=executor,
                    gate=gate,
                    killswitch=killswitch,
                    max_edge=self.settings.max_edge,
                    guide=guide,
                    get_elements=_get_fast_elements,
                    target_hwnd=target_hwnd,
                    language=self.settings.stt_language,
                    recent_context=recent_ctx,
                    recent_activity=recent_act,
                    on_state=self.on_state,
                    on_step=self.on_step,
                    on_thought=self.on_thought,
                    pull_steering=self.pull_steering,
                    on_confirm_high_stakes=_confirm_high_stakes,
                    high_stakes_guard=self.settings.high_stakes_guard,
                )
                if status == "done":
                    self._record_recent(norm_task, summary)
                    if not spoke_during_run and summary and summary.strip().lower() not in ("ok", "done", "completed", "answered"):
                        self.on_say(summary)
                    self.on_state("done", "Done")
                    self.on_task_done("done", summary)
                elif status == "incomplete":
                    self._record_recent(norm_task, f"FAILED / incomplete: {summary}")
                    if not spoke_during_run and summary:
                        self.on_say(summary)
                    self.on_state("paused", "Needs help")
                    self.on_task_done("done", summary)
                elif status == "stopped":
                    self.on_state("paused", "Stopped")
                    self.on_task_done("stopped", summary)
                else:
                    self.on_state("error", summary[:34])
                    self.on_task_done("error", summary)
            except asyncio.CancelledError:
                self.on_state("paused", "Stopped")
                self.on_task_done("stopped", "Cancelled")
            except Exception as exc:
                self.on_state("error", str(exc)[:34])
                self.on_task_done("error", str(exc))
            finally:
                if override_watcher is not None:
                    override_watcher.stop()
                executor.release_all()
                self._current_kill = None
                self._busy = False
            return

        cfg = load_config(
            None,
            {
                "provider": self.settings.provider,
                "decider": self.settings.decider,
                "stt": self.settings.stt,
                "stt_language": "" if self.settings.stt_language == "auto" else self.settings.stt_language,
            },
        )
        cfg.max_edge = self.settings.max_edge
        cfg.confirmations = self.settings.confirmations

        clock = SessionClock()
        tele = Telemetry(cfg.runs_dir, clock)
        # Use a fresh per-run in-memory TaskStore so old finished/failed tasks
        # never clutter the local vision model's context window.
        tasks = TaskStore()
        killswitch = KillSwitch()
        self._current_kill = killswitch

        try:
            provider = get_provider(cfg.provider, cfg)
            decider = get_decider(cfg.decider or "local", cfg)
            display = pick_display(cfg.display)
            cap_backend = make_backend("auto", cfg.exclude_bundle_ids)
        except Exception as exc:
            tele.close()
            tasks.close()
            self._busy = False
            self.on_state("error", "Setup error")
            self.on_task_done("error", str(exc))
            return

        uia_elements: dict[int, UIElementInfo] = {}
        element_store: ElementStore | None = None
        if not guide:
            element_store = ElementStore()

        exec_backend = make_input_backend(live)
        executor = WindowsDesktopExecutor(
            exec_backend,
            clock,
            killswitch,
            live=live,
            background=background,
            guide=guide,
            target_hwnd=target_hwnd,
            uia_elements=uia_elements,
            on_fly=self.on_fly,
            on_draw=self.on_draw,
            on_say=self.on_say,
            on_step=self.on_step,
        )

        ring = FrameRing(cfg.ring_size)
        capturer = Capturer(
            cap_backend,
            display,
            clock,
            ring,
            fps=cfg.fps,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
            on_capture_lost=lambda: killswitch.trigger("screen capture failed"),
        )
        capturer.start()

        async def gui_confirm(cmd: Command, verdict: Verdict) -> bool:
            fut: asyncio.Future[bool] = self._loop.create_future()
            action_str = _friendly_step(cmd)
            self.on_state("paused", f"Confirm: {action_str}")

            def _done(allowed: bool) -> None:
                if not fut.done():
                    self._loop.call_soon_threadsafe(fut.set_result, allowed)

            self.on_confirm_request(action_str, verdict.reason, _done)
            try:
                allowed = await asyncio.wait_for(fut, timeout=35.0)
            except Exception:
                allowed = False
            if allowed:
                self.on_state("working", action_str)
            else:
                self.on_step(f"Cancelled: {action_str}", "error", 0.0)
            return allowed

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode=cfg.risk_check,
            confirm=gui_confirm,
            live=live,
            confirmations=self.settings.confirmations,
            fast_path=cfg.risk_fast_path,
        )

        def log_line(msg: str) -> None:
            self.on_log(msg)

        brain = Brain(
            provider=provider,
            decider=decider,
            ring=ring,
            executor=executor,
            gate=gate,
            clock=clock,
            telemetry=tele,
            tasks=tasks,
            killswitch=killswitch,
            printer=log_line,
            cursor=cursor_position,
            ax_chain=None,
            elements=element_store,
            front_app=make_front_app() if (live and not background) else None,
            config=BrainConfig(
                max_turns=cfg.turns_for("drive" if live else "dry-run"),
                max_seconds=cfg.max_seconds,
                max_tokens=max(cfg.max_tokens, 1600) if cfg.provider.startswith("ollama:") else cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                replan_check=False if cfg.provider.startswith("ollama:") else None,
                coordinate_space=cfg.coordinate_space,
                language="" if self.settings.stt_language == "auto" else self.settings.stt_language,
                dry_run=not live,
                # Keep Background execution in WindowsDesktopExecutor (own coral cursor,
                # physical mouse untouched) while allowing the vision model to ALSO click
                # visual targets like YouTube video players directly when not in the toolbar UIA tree!
                background=False,
                guide=guide,
                app_client=True,
                draw=True,
                platform="windows",
                show_events=False,
            ),
        )

        monitor = None
        run_started_t = time.monotonic()
        try:
            def _on_user_input(kind: str, _keycode: int | None = None) -> None:
                # In Background mode the user keeps using their own mouse & keyboard freely!
                if not live or background:
                    return
                if time.monotonic() - run_started_t < 1.2:
                    return
                if kind == "mouse_move":
                    return
                self._loop.call_soon_threadsafe(self.on_state, "paused", "Paused (you took over)")
                brain.pause(f"user {kind}")

            monitor = UserInputMonitor(
                killswitch,
                on_user_input=_on_user_input if (live and not background) else None,
                on_kill=lambda: self._loop.call_soon_threadsafe(self.on_state, "paused", "Stopped (Esc ×2)"),
            ).start()
            if monitor.error:
                self.on_log(f"Input monitor note: {monitor.error}")
            else:
                brain.user_idle = monitor.idle_for
        except Exception as exc:
            self.on_log(f"Input monitor skipped: {exc}")

        try:
            req = tasks.add(task_text, activate=True)
            brain.note_task_id = req.id
            # Guide the planner to handle natural, imperfect human speech & stop cleanly once done
            brain.private_hints.append(
                "The user spoke casually; speech-to-text may contain phonetic/homophone slips "
                "(e.g. 'often'->'open', 'auto dot'->'auto dub'/audio track, 'I play'->'play'). "
                "Infer their real intent from the visible page/app controls (settings gear, audio track, "
                "video thumbnails, player buttons) instead of typing misheard words into a search box "
                "unless they explicitly asked to search. Once the action visibly succeeds, write `done` "
                "immediately—never click the same spot repeatedly."
            )

            # Fast path: FreeDive's instant command grammar (strip casual speech fillers + trailing ?/.!)
            import re as _re

            instant_query = _re.sub(
                r"^(?:(?:okay|ok|alright|so|well|now|um|uh|hey|hi|please|freefall|freedive)[,\s]+|"
                r"(?:can\s+you|could\s+you|i\s+want\s+(?:you\s+)?to|just)\s+|"
                r"i\s+(?=(?:open|play|click|press|scroll|search|zoom|type)\b))+",
                "",
                norm_task,
                flags=_re.I,
            ).rstrip("?.!").strip()
            intent = None if guide else instant.match(
                instant_query,
                platform="windows",
                last_scroll=self._last_scroll,
                now=time.monotonic(),
            )
            if intent is not None:
                frame = None
                for _ in range(20):
                    latest = ring.latest()
                    if latest:
                        frame = latest[-1] if isinstance(latest, list) else latest
                        break
                    await asyncio.sleep(0.025)
                w = frame.width if frame else int(display.width_pt)
                h = frame.height if frame else int(display.height_pt)
                ptr = None
                try:
                    gx, gy = cursor_position()
                    if frame is not None:
                        ptr = Mapping.for_frame(frame).to_shot(gx, gy)
                except Exception:
                    ptr = None
                lines = instant.plan(intent, w, h, pointer=ptr)
                if intent.kind == "scroll":
                    self._last_scroll = (time.monotonic(), intent.dx, intent.dy or int(intent.pages * h * 0.85))
                err_msg = None
                for raw_line in lines:
                    parsed = parse_line(raw_line)
                    if not isinstance(parsed, Command):
                        continue
                    v = await gate.check(parsed, frame)
                    v = await gate.finalize(parsed, v)
                    if v.action == "deny":
                        err_msg = v.reason
                        self.on_step(f"Blocked: {v.reason}", "error", 0.0)
                        break
                    exec_res = await executor.execute(parsed, frame)
                    if exec_res.error:
                        err_msg = exec_res.error
                        break
                if err_msg:
                    self.on_state("error", err_msg[:34])
                    self.on_task_done("error", err_msg)
                else:
                    self.on_state("done", "Done")
                    self.on_task_done("done", f"Ran instant command: {task_text}")
                return

            # Populate live Windows UI Automation element table (#1, #2, #3...) so the AI model
            # targets exact buttons/links/fields instead of guessing random pixels!
            if element_store is not None:
                first_frame = None
                for _ in range(15):
                    latest = ring.latest()
                    if latest:
                        first_frame = latest[-1] if isinstance(latest, list) else latest
                        break
                    await asyncio.sleep(0.025)
                if first_frame is not None:
                    try:
                        table, infos, _win = await asyncio.to_thread(
                            snapshot_elements,
                            fallback_hwnd=target_hwnd,
                            frame_seq=first_frame.seq,
                            frame_w=first_frame.width,
                            frame_h=first_frame.height,
                            disp_x=display.x,
                            disp_y=display.y,
                            disp_w=display.width_pt,
                            disp_h=display.height_pt,
                            limit=20,
                            budget_s=0.40,
                        )
                        if table is not None and infos:
                            uia_elements.clear()
                            uia_elements.update(infos)
                            element_store.put(table)
                    except Exception as exc:
                        self.on_log(f"UIA snapshot skipped: {exc}")

            result = await brain.run(task_text)
            if result.status == "done":
                summary = result.summary or "Done"
                self.on_state("done", "Done")
                self.on_task_done("done", summary)
            elif result.status == "stopped":
                self.on_state("paused", "Stopped")
                self.on_task_done("stopped", result.error or "Stopped")
            elif result.status in ("unverified", "asked", "max_turns"):
                msg = result.summary or result.error or result.status
                self.on_state("done", "Done")
                self.on_task_done(result.status, msg)
            else:
                err = result.error or result.summary or f"Stopped ({result.status})"
                self.on_state("error", err[:34])
                self.on_task_done("error", err)
        except asyncio.CancelledError:
            self.on_state("paused", "Stopped")
            self.on_task_done("stopped", "Cancelled")
        except Exception as exc:
            self.on_state("error", str(exc)[:34])
            self.on_task_done("error", str(exc))
        finally:
            executor.release_all()
            capturer.stop()
            if monitor:
                try:
                    monitor.stop()
                except Exception:
                    pass
            try:
                await aclose_all()
            except Exception:
                pass
            tele.close()
            tasks.close()
            self._current_kill = None
            self._busy = False
