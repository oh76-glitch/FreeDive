"""FreeDive Agentic Multi-Step Planner (Plan-and-Execute + Hybrid UIA/Vision + Hard Anti-Repeat Guard).

Three speeds, one unified engine:
- Simple tasks: 0.4-1.2s text-only UIA pass, zero planning overhead.
- Complex multi-step tasks: ~0.5s text-only Task Decomposer creates a compact roadmap,
  then executes 1 verified action per turn (up to 10 turns) across apps with:
  * Hard Python-enforced action deduplication (never re-opens the same app, never re-types
    the same text, never repeats the same click/shortcut in a loop).
  * Explicit "Already completed (DO NOT REPEAT)" history instead of stale step pointers.
  * Active foreground window retargeting after `open` / `focus`.
  * Per-turn UIA-first (~0.8s) -> 1-turn Vision escalation (~4.5s) -> auto-return to UIA.
  * 16x16 perceptual frame-diff stuck detection + structured trace log (~/.freedive/trace.log).
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx
import mss
from PIL import Image

from freefall.commands import Command, parse_line
from freefall.elements import ElementTable
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry, Frame

from .config_store import LANGUAGE_NAMES
from .uia_bridge import focus_window_by_name, list_open_windows
from .win_helpers import get_foreground_hwnd

TRACE_PATH = Path.home() / ".freedive" / "trace.log"


def _language_hint(code: str) -> str:
    c = (code or "auto").strip().lower()
    if c in ("", "auto"):
        return (
            "Language: auto (user may speak English, Arabic, or another language). "
            "Translate intent to matching Windows/browser UI labels and reply in the user's language."
        )
    if c == "en":
        return "Language: English (en)."
    name = LANGUAGE_NAMES.get(c, c.upper())
    return (
        f"Language: {name} ({c}). User commands may be in {name} or mixed {name}+English while Windows/browser UI "
        f"labels are often in English. Translate user intent to the matching UI controls, and write say \"...\" replies in {name}."
    )


def _trace(msg: str) -> None:
    try:
        TRACE_PATH.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%H:%M:%S")
        with TRACE_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def _hwnd_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 256)
        return buf.value.strip()
    except Exception:
        return ""


def _is_own_window(hwnd: int) -> bool:
    t = _hwnd_title(hwnd).lower()
    return t in ("freedive", "freefall", "tk")


# --- Task Complexity Detector ---
_SEQ_RE = re.compile(
    r"\b(?:and\s+then|after\s+that|then|next|finally|followed\s+by|once\s+it|when\s+it|before\s+you)\b",
    re.I,
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:open|launch|go\s+to|navigate|search|find|look\s+up|click|press|select|play|pause|"
    r"type|write|draft|save|copy|paste|download|upload|close|switch|scroll|compare|summarize|"
    r"create|make|send|reply|fill|rename|delete|move|check|turn\s+on|turn\s+off|enable|disable|export)\b",
    re.I,
)
_COMPLEX_KEYWORD_RE = re.compile(
    r"\b(?:compare|summarize|research|step\s+by\s+step|workflow|multi[- ]step|and\s+save|"
    r"and\s+send|and\s+play|and\s+open|and\s+click|and\s+search|and\s+type|and\s+write|"
    r"and\s+copy|and\s+summarize|and\s+tell\s+me|write\s+a\b|draft\s+a\b|fill\s+out|set\s+up)\b",
    re.I,
)


_AR_MULTI_RE = re.compile(
    r"(?:ثم|وبعدين|بعدين|بعدها|واكتب|واحفظ|وابحث|وشغل|وافتح|واقفل|وانسخ)"
)


def is_complex_task(task_text: str) -> bool:
    """Return True when a request requires multi-step planning instead of a single 1-shot shortcut."""
    t = (task_text or "").strip()
    if not t:
        return False
    if _SEQ_RE.search(t) or _COMPLEX_KEYWORD_RE.search(t) or _AR_MULTI_RE.search(t):
        return True
    if ";" in t or ("," in t and len(t.split()) >= 7):
        verbs = set(m.group(0).lower() for m in _ACTION_VERB_RE.finditer(t))
        if len(verbs) >= 2:
            return True
    if re.search(r"\band\b", t, re.I):
        verbs = set(m.group(0).lower() for m in _ACTION_VERB_RE.finditer(t))
        if len(verbs) >= 2:
            return True
    return False


# --- Prompts (constant prefixes -> 100% Ollama KV-cache hits!) ---

DECOMPOSER_SYSTEM_PROMPT = """Break a Windows task into 2 to 5 short numbered steps (1. ..., 2. ...). No markdown or prose.
Rules:
- Only include steps the user actually asked for (never add extra steps like closing apps unless asked).
- Write "Open <app or https://url>" directly (never "Press Win+S" or Start Menu search)."""

UIA_SYSTEM_PROMPT = """You control a Windows PC one verified step at a time using the live UI list.
Reply ONLY with ONE command (or `type #N "text"` followed by `press return`). No markdown or prose.
Commands:
press #N           (click element #N ONLY if its exact quoted name in UI matches your target)
type #N "text"     (type into field #N)
type "text"        (type into the currently focused editor/field)
press KEY          (return, tab, escape, space, ctrl+t, ctrl+w, ctrl+l, ctrl+s, ctrl+a, ctrl+c, ctrl+v, alt+f4, backspace)
open "AppOrURL"    (launch a Windows app, folder, or https:// URL)
focus "WindowName" (switch to an already-open window in Open windows)
scroll 500 500 0 360   (positive=down, negative=up)
wait 1000          (wait ms for loading)
note "fact"        (save a fact to Memory)
say "answer"       (answer a question)
need_vision        (output ONLY this word if the target is NOT clearly listed in UI, e.g. video thumbnail, icon, image, canvas, or visual check)
done "summary"     (emit this IMMEDIATELY once all parts of the Task are finished)

Critical rules:
- NEVER repeat any action listed in "Already completed". Move straight to the NEXT unfinished step, or emit `done "ok"` if finished!
- Output ONLY the SINGLE next action for the current screen — NEVER chain `open` and `type` in the same turn.
- NEVER guess a random `#N` element. If the button/link/video you need is not in `UI:`, output ONLY: need_vision
- If the user asks a question answered by Window/UI, reply with: say "..." then done "ok"."""

VISION_SYSTEM_PROMPT = """You control a Windows PC one verified step at a time using the screenshot (0-1000 coordinate grid: 0,0 top-left, 1000,1000 bottom-right).
Reply ONLY with ONE command (or `type "text"` then `press return`). No markdown or prose.
Commands:
click X Y
double X Y
rightclick X Y
scroll X Y 0 DY    (DY=360 down, DY=-360 up)
type "text"
press KEY          (return, tab, escape, space, ctrl+t, ctrl+w, ctrl+l, ctrl+s, ctrl+a, ctrl+c, ctrl+v, alt+f4, backspace)
press #N           (click numbered UI element #N)
type #N "text"     (type into #N)
open "AppOrURL"    (open Windows app, folder, or https:// URL)
focus "WindowName" (switch to an open window)
wait 1000
note "fact"
say "answer"
done "summary"

Critical rules:
- NEVER repeat any action listed in "Already completed". Move to the NEXT unfinished step, or emit `done "ok"` if finished!
- Output ONLY the SINGLE next action visible on THIS screenshot.
- If the user asks a question (what/who/where/describe/tell me/read), reply ONLY with: say "short factual answer" then done "ok". Do NOT click or type.
- Click visible targets directly (videos, thumbnails, buttons, links) rather than searching."""

_GUIDE_SYSTEM_PROMPT = """You guide a user on Windows without clicking. Reply ONLY with command lines on a 0-1000 grid:
point X Y "label"
circle X Y R
arrow X1 Y1 X2 Y2
highlight X Y W H
say "short explanation"
done "ok"
Never emit click, type, or press."""


def _frame_signature(img: Image.Image) -> bytes:
    small = img.convert("L").resize((16, 16), Image.Resampling.BILINEAR)
    return small.tobytes()


def _sig_diff(a: bytes | None, b: bytes | None) -> float:
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _cmd_dedup_key(cmd: Command) -> tuple[str, str]:
    """Return (scope, key) for hard anti-repeat enforcement.

    scope == 'task': never repeat anywhere in the same task (e.g. open same app, type exact same text).
    scope == 'consecutive': never repeat twice in a row (e.g. click same spot, press same shortcut).
    scope == 'repeatable': allowed to repeat (scroll, wait, say, done).
    """
    v, a = cmd.verb, cmd.args
    if v == "open":
        tgt = str(a.get("text") or a.get("target") or "").strip().lower()
        return ("task", f"open:{tgt}")
    if v in ("type", "el_type"):
        txt = str(a.get("text") or "").strip().lower()
        return ("task", f"type:{txt}")
    if v in ("click", "double"):
        # Bucket coordinates within 12px so jittery re-clicks on the exact same pixel are caught too
        bx = int(a.get("x", 0)) // 12
        by = int(a.get("y", 0)) // 12
        return ("consecutive", f"{v}:{bx},{by}")
    if v in ("el_press", "el_focus"):
        return ("consecutive", f"{v}:{a.get('el')}")
    if v == "press":
        keys = "+".join(str(k).lower() for k in (a.get("keys") or []))
        # Navigation keys like tab/down/backspace can repeat, but shortcuts/return shouldn't loop blindly
        if keys in ("tab", "down", "up", "left", "right", "backspace"):
            return ("repeatable", f"press:{keys}")
        return ("consecutive", f"press:{keys}")
    return ("repeatable", cmd.raw.lower())


class FastScreenGrabber:
    """Low-latency (~12ms) multi-monitor screen grabber returning Frame, JPEG, DisplayGeometry, and 16x16 diff signature."""

    def __init__(self) -> None:
        self._seq = 0

    @staticmethod
    def _pick_monitor(monitors: list[dict[str, int]], target_hwnd: int = 0) -> tuple[int, dict[str, int]]:
        if len(monitors) <= 2:
            return 1, monitors[1]
        tx = ty = None
        if target_hwnd:
            try:
                from ctypes import wintypes

                rect = wintypes.RECT()
                if ctypes.windll.user32.GetWindowRect(wintypes.HWND(target_hwnd), ctypes.byref(rect)):
                    w = rect.right - rect.left
                    h = rect.bottom - rect.top
                    if w > 80 and h > 80:
                        tx = (rect.left + rect.right) // 2
                        ty = (rect.top + rect.bottom) // 2
            except Exception:
                pass
        if tx is None:
            try:
                from ctypes import wintypes

                pt = wintypes.POINT()
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                    tx, ty = pt.x, pt.y
            except Exception:
                pass
        if tx is not None and ty is not None:
            for idx, mon in enumerate(monitors[1:], start=1):
                if (
                    mon["left"] <= tx < mon["left"] + mon["width"]
                    and mon["top"] <= ty < mon["top"] + mon["height"]
                ):
                    return idx, mon
        return 1, monitors[1]

    def grab(
        self, max_edge: int = 512, jpeg_quality: int = 65, target_hwnd: int = 0
    ) -> tuple[Frame, bytes, DisplayGeometry]:
        frame, jpeg, disp, _sig = self.grab_with_sig(max_edge, jpeg_quality, target_hwnd)
        return frame, jpeg, disp

    def grab_with_sig(
        self, max_edge: int = 512, jpeg_quality: int = 65, target_hwnd: int = 0
    ) -> tuple[Frame, bytes, DisplayGeometry, bytes]:
        with mss.MSS() as sct:
            mon_idx, mon = self._pick_monitor(sct.monitors, target_hwnd=target_hwnd)
            raw = sct.grab(mon)
            img = Image.frombytes("RGB", raw.size, raw.rgb)
            disp = DisplayGeometry(
                display_id=mon_idx,
                x=float(mon["left"]),
                y=float(mon["top"]),
                width_pt=float(mon["width"]),
                height_pt=float(mon["height"]),
                scale=1.0,
                is_main=(mon["left"] == 0 and mon["top"] == 0),
            )
        img.thumbnail((max_edge, max_edge), Image.Resampling.BILINEAR)
        sig = _frame_signature(img)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=jpeg_quality)
        jpeg = buf.getvalue()
        self._seq += 1
        frame = Frame(
            jpeg=jpeg,
            width=img.width,
            height=img.height,
            t=time.monotonic(),
            seq=self._seq,
            display=disp,
        )
        return frame, jpeg, disp, sig


def _parse_int_tok(tok: str) -> int | None:
    cleaned = tok.strip("(),[]")
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return None


def _is_need_vision(raw: str) -> bool:
    s = raw.strip().strip("`\"'").lower()
    return s in ("need_vision", "need vision", "use_vision", "vision")


def _parse_meta_directive(raw: str) -> tuple[str, Any] | None:
    line = raw.strip().strip("`").lstrip("-*• ").strip()
    if not line:
        return None
    low = line.lower()
    if low in ("step_done", "step done", "next_step", "next step"):
        return ("step_done", None)
    m_note = re.match(r'^note\s+["\'](.+)["\']$', line, re.I)
    if m_note:
        return ("note", m_note.group(1).strip()[:160])
    m_focus = re.match(r'^focus\s+["\'](.+)["\']$', line, re.I)
    if m_focus:
        return ("focus", m_focus.group(1).strip()[:80])
    m_wait = re.match(r"^(?:wait|sleep)\s+(\d+)(?:\s*ms)?$", line, re.I)
    if m_wait:
        ms = max(100, min(4000, int(m_wait.group(1))))
        return ("wait", ms)
    return None


def _normalize_line(raw: str, frame_w: int, frame_h: int, table: ElementTable | None) -> Command | None:
    line = raw.strip().strip("`").lstrip("-*• ").strip()
    if not line:
        return None
    # Fix `type "Ctrl+S"` / `type "Alt+F4"` emitted by small models -> `press ctrl+s`
    m_type_key = re.match(r'^type\s+["\']((?:ctrl|alt|shift|win)\+[a-z0-9]+|enter|return|escape|tab)["\']$', line, re.I)
    if m_type_key:
        line = f"press {m_type_key.group(1).lower()}"
    # Fix swapped `type "text" #N` emitted by smaller models -> `type #N "text"`
    m_swap = re.match(r'^type\s+(".*?"|\'.*?\')\s+(#\d+)$', line, re.I)
    if m_swap:
        line = f"type {m_swap.group(2)} {m_swap.group(1)}"
    # Strip wrapping `cmd(a, b)` parentheses on coordinate verbs
    m_call = re.match(r"^([A-Za-z_]+)\s*\(([^)]+)\)$", line)
    if m_call and m_call.group(1).lower() in (
        "click", "double", "rightclick", "move", "scroll", "point", "circle", "arrow", "highlight"
    ):
        line = f"{m_call.group(1)} {m_call.group(2).replace(',', ' ')}"
    # Handle `rightclick X Y` convenience alias
    m_rc = re.match(r"^rightclick\s+(\d+)[,\s]+(\d+)$", line, re.I)
    if m_rc:
        line = f"click {m_rc.group(1)} {m_rc.group(2)} right"
    parts = line.split()
    verb = parts[0].lower()
    if verb in ("click", "double", "move", "point") and len(parts) >= 3:
        gx, gy = _parse_int_tok(parts[1]), _parse_int_tok(parts[2])
        if gx is not None and gy is not None:
            px = max(0, min(frame_w - 1, int(gx * frame_w / 1000)))
            py = max(0, min(frame_h - 1, int(gy * frame_h / 1000)))
            rest = " ".join(parts[3:])
            line = f"{verb} {px} {py}" + (f" {rest}" if rest else "")
    elif verb == "scroll" and len(parts) >= 5:
        gx, gy = _parse_int_tok(parts[1]), _parse_int_tok(parts[2])
        if gx is not None and gy is not None:
            px = max(0, min(frame_w - 1, int(gx * frame_w / 1000)))
            py = max(0, min(frame_h - 1, int(gy * frame_h / 1000)))
            line = f"scroll {px} {py} {parts[3].strip(',')} {parts[4].strip(',')}"
    elif verb == "circle" and len(parts) >= 4:
        gx, gy, gr = _parse_int_tok(parts[1]), _parse_int_tok(parts[2]), _parse_int_tok(parts[3])
        if gx is not None and gy is not None and gr is not None:
            px = max(0, min(frame_w - 1, int(gx * frame_w / 1000)))
            py = max(0, min(frame_h - 1, int(gy * frame_h / 1000)))
            pr = max(12, int(gr * min(frame_w, frame_h) / 1000))
            line = f"circle {px} {py} {pr}"
    elif verb in ("arrow", "highlight") and len(parts) >= 5:
        n1, n2, n3, n4 = (_parse_int_tok(parts[i]) for i in (1, 2, 3, 4))
        if None not in (n1, n2, n3, n4):
            x1 = max(0, min(frame_w - 1, int(n1 * frame_w / 1000)))
            y1 = max(0, min(frame_h - 1, int(n2 * frame_h / 1000)))
            x2 = max(1, min(frame_w - 1, int(n3 * frame_w / 1000)))
            y2 = max(1, min(frame_h - 1, int(n4 * frame_h / 1000)))
            line = f"{verb} {x1} {y1} {x2} {y2}"
    elif verb == "press" and len(parts) == 2 and parts[1].lower() == "enter":
        line = "press return"

    parsed = parse_line(line, width=frame_w, height=frame_h, elements=table)
    return parsed if isinstance(parsed, Command) else None


def _compact_ui_lines(table: ElementTable, limit: int = 36) -> str:
    out: list[str] = []
    for n, el in list(table.elements.items())[:limit]:
        role = str(el.get("role") or "el")
        title = str(el.get("title") or "").strip()[:55]
        val = str(el.get("value") or "").strip()[:28]
        if val and val != title:
            out.append(f'#{n} {role} "{title}" val="{val}"')
        else:
            out.append(f'#{n} {role} "{title}"')
    return "\n".join(out)


async def _wait_for_opened_window(old_hwnd: int, hint: str, timeout_s: float = 2.0) -> int:
    deadline = time.monotonic() + timeout_s
    clean_hint = re.sub(r"^https?://(?:www\.)?", "", hint.strip(), flags=re.I).split("/")[0].split(".")[0]
    while time.monotonic() < deadline:
        fg = get_foreground_hwnd()
        if fg and fg != old_hwnd and not _is_own_window(fg):
            return fg
        if clean_hint:
            ok, hwnd, _title = await asyncio.to_thread(focus_window_by_name, clean_hint)
            if ok and hwnd and hwnd != old_hwnd and not _is_own_window(hwnd):
                return hwnd
        await asyncio.sleep(0.18)
    fg = get_foreground_hwnd()
    return fg if (fg and not _is_own_window(fg)) else old_hwnd


class FastOllamaPlanner:
    """Agentic 2-stage streaming Ollama planner with Plan-and-Execute, hard deduplication, and self-correction."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._grabber = FastScreenGrabber()
        self.last_metrics: dict[str, Any] = {}
        self.last_plan: list[str] = []

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                base_url="http://127.0.0.1:11434",
                timeout=httpx.Timeout(connect=5.0, read=60.0, write=15.0, pool=5.0),
                limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _decompose_task(
        self,
        *,
        client: httpx.AsyncClient,
        model: str,
        task_text: str,
        language: str = "en",
    ) -> list[str]:
        lang_line = f"{_language_hint(language)}\n" if language not in ("", "en") else ""
        payload = {
            "model": model,
            "stream": False,
            "keep_alive": "30m",
            "options": {"temperature": 0.0, "num_predict": 90},
            "messages": [
                {"role": "system", "content": DECOMPOSER_SYSTEM_PROMPT},
                {"role": "user", "content": f"{lang_line}Task: {task_text}"},
            ],
        }
        try:
            resp = await client.post("/api/chat", json=payload)
            if resp.status_code != 200:
                return []
            raw = ((resp.json().get("message") or {}).get("content") or "").strip()
            steps: list[str] = []
            for ln in raw.splitlines():
                m = re.match(r"^\s*(?:\d+[.)]|[-*•])\s*(.+)$", ln)
                if m:
                    s = m.group(1).strip().strip("`")
                    if s:
                        steps.append(s[:110])
            return steps[:5] if len(steps) >= 2 else []
        except Exception:
            return []

    async def _stream_turn(
        self,
        *,
        client: httpx.AsyncClient,
        model: str,
        sys_prompt: str,
        user_prompt: str,
        b64_img: str | None,
        stage: str,
        turn: int,
        t_turn: float,
        frame: Frame,
        table: ElementTable | None,
        executor,
        gate,
        killswitch: KillSwitch,
        history: list[str],
        notes: list[str],
        seen_task_keys: set[str],
        last_turn_keys: set[str],
        live: bool,
        cur_target_hwnd: int,
        on_step: Callable[[str, str, float], None] | None,
    ) -> dict[str, Any]:
        user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
        if b64_img is not None:
            user_msg["images"] = [b64_img]

        payload = {
            "model": model,
            "stream": True,
            "keep_alive": "30m",
            "options": {
                "temperature": 0.0 if b64_img is None else 0.1,
                "num_predict": 60 if b64_img is None else 85,
            },
            "messages": [
                {"role": "system", "content": sys_prompt},
                user_msg,
            ],
        }

        buf = ""
        raw_lines: list[str] = []
        turn_cmds: list[str] = []
        turn_keys: set[str] = set()
        duplicate_blocked: list[str] = []
        saw_done = False
        saw_say_only = False
        acted = False
        last_verb = ""
        need_vision = False
        retarget_hwnd = 0
        last_summary = ""
        blocked_reason = ""
        t_req = time.perf_counter()
        ttft_s: float | None = None

        async def _handle_line(raw_line: str) -> bool:
            nonlocal need_vision, saw_done, saw_say_only, acted, last_verb
            nonlocal retarget_hwnd, last_summary, blocked_reason
            clean_raw = raw_line.strip()
            if clean_raw:
                raw_lines.append(clean_raw)
            if b64_img is None and _is_need_vision(raw_line):
                need_vision = True
                return True

            meta = _parse_meta_directive(raw_line)
            if meta is not None:
                kind, val = meta
                if kind == "step_done":
                    return acted
                if kind == "note":
                    notes.append(str(val))
                    history.append(f'Turn {turn}: note "{val}"')
                    if on_step:
                        on_step(f'Noted: "{str(val)[:34]}"', "done", 0.0)
                    return False
                if kind == "focus":
                    if acted:
                        return True
                    fkey = f"focus:{str(val).lower()}"
                    if fkey in last_turn_keys:
                        duplicate_blocked.append(f'focus "{val}"')
                        return False
                    t_f = time.perf_counter()
                    if live:
                        ok, new_hwnd, title = await asyncio.to_thread(focus_window_by_name, str(val))
                    else:
                        ok, new_hwnd, title = True, 0, str(val)
                    if ok:
                        if new_hwnd:
                            retarget_hwnd = new_hwnd
                        acted = True
                        last_verb = "focus"
                        turn_cmds.append(f'focus "{title}"')
                        turn_keys.add(fkey)
                        history.append(f'Turn {turn}: focus "{title}" (ok)')
                        if on_step:
                            lbl = f'Switched to "{title[:30]}"' + ("" if live else " (dry-run)")
                            on_step(lbl, "done", time.perf_counter() - t_f)
                        return True
                    history.append(f'Turn {turn}: focus "{val}" (err: {title})')
                    return False
                if kind == "wait":
                    ms = int(val)
                    await asyncio.sleep(ms / 1000.0 if live else min(0.12, ms / 1000.0))
                    turn_cmds.append(f"wait {ms}")
                    history.append(f"Turn {turn}: wait {ms}ms")
                    if on_step:
                        on_step(f"Waited {ms / 1000:.1f}s", "done", ms / 1000.0)
                    return True

            cmd = _normalize_line(raw_line, frame.width, frame.height, table)
            if cmd is None:
                return False
            if cmd.verb == "done":
                last_summary = str(cmd.args.get("summary") or cmd.args.get("text") or "Done")
                saw_done = True
                return True

            # HARD PYTHON DEDUPLICATION GUARD (never lets a 4B model redo completed steps!)
            scope, dkey = _cmd_dedup_key(cmd)
            if scope == "task" and dkey in seen_task_keys:
                duplicate_blocked.append(cmd.raw)
                return False
            if scope == "consecutive" and dkey in last_turn_keys:
                duplicate_blocked.append(cmd.raw)
                return False

            # STRICT 1-ACTION-PER-TURN GUARD:
            # Only allow chaining `press return` right after `type`/`el_type`, or `say` after anything.
            if acted and cmd.verb != "say":
                is_submit_enter = (
                    last_verb in ("type", "el_type")
                    and cmd.verb == "press"
                    and cmd.args.get("keys") == ["return"]
                )
                if not is_submit_enter:
                    return True

            v = await gate.check(cmd, frame)
            v = await gate.finalize(cmd, v)
            if v.action == "deny":
                blocked_reason = v.reason
                return True

            res = await executor.execute(cmd, frame)
            turn_cmds.append(cmd.raw)
            history.append(f"Turn {turn}: {cmd.raw} ({'err: ' + res.error if res.error else 'ok'})")
            if not res.error:
                if scope == "task":
                    seen_task_keys.add(dkey)
                if scope in ("task", "consecutive"):
                    turn_keys.add(dkey)

            if cmd.verb == "open" and not res.error:
                acted = True
                last_verb = "open"
                if live:
                    target_str = str(cmd.args.get("text") or cmd.args.get("target") or "")
                    new_fg = await _wait_for_opened_window(cur_target_hwnd, target_str, timeout_s=2.2)
                    if new_fg:
                        retarget_hwnd = new_fg
                return True  # Always re-observe newly opened app/URL!

            if cmd.verb == "say":
                saw_say_only = not acted
                last_summary = str(cmd.args.get("text") or last_summary)
                return False

            acted = True
            last_verb = cmd.verb
            saw_say_only = False
            return False

        async with client.stream("POST", "/api/chat", json=payload) as resp:
            if resp.status_code != 200:
                err_body = (await resp.aread()).decode("utf-8", errors="replace")[:200]
                return {"error": f"Ollama HTTP {resp.status_code}: {err_body}"}

            lines_iter = resp.aiter_lines()
            try:
                async for raw_chunk in lines_iter:
                    if killswitch.stopped:
                        return {"stopped": True}
                    if not raw_chunk.strip():
                        continue
                    try:
                        ev = json.loads(raw_chunk)
                    except Exception:
                        continue
                    token = (ev.get("message") or {}).get("content") or ""
                    if token:
                        if ttft_s is None:
                            ttft_s = round(time.perf_counter() - t_req, 3)
                        buf += token
                    if ev.get("done"):
                        self.last_metrics = {
                            "stage": stage,
                            "turn": turn,
                            "ttft_s": ttft_s,
                            "turn_s": round(time.perf_counter() - t_turn, 3),
                            "prompt_tokens": ev.get("prompt_eval_count"),
                            "eval_tokens": ev.get("eval_count"),
                            "prompt_eval_s": round((ev.get("prompt_eval_duration") or 0) / 1e9, 3),
                            "eval_s": round((ev.get("eval_duration") or 0) / 1e9, 3),
                        }
                    stop_now = False
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if await _handle_line(line):
                            stop_now = True
                            break
                    if stop_now or need_vision or saw_done or blocked_reason or ev.get("done"):
                        break
            finally:
                await lines_iter.aclose()

        if not need_vision and not saw_done and not blocked_reason and buf.strip() and not killswitch.stopped:
            if not (acted and last_verb in ("open", "focus")):
                await _handle_line(buf)

        if not self.last_metrics or self.last_metrics.get("turn") != turn or self.last_metrics.get("stage") != stage:
            self.last_metrics = {
                "stage": stage,
                "turn": turn,
                "ttft_s": ttft_s,
                "turn_s": round(time.perf_counter() - t_turn, 3),
            }

        _trace(
            f"turn={turn} stage={stage} ttft={ttft_s}s raw={raw_lines!r} ran={turn_cmds!r} "
            f"dup_blocked={duplicate_blocked!r} need_vision={need_vision} done={saw_done}"
        )

        return {
            "turn_cmds": turn_cmds,
            "turn_keys": turn_keys,
            "duplicate_blocked": duplicate_blocked,
            "saw_done": saw_done,
            "saw_say_only": saw_say_only,
            "acted": acted,
            "need_vision": need_vision,
            "retarget_hwnd": retarget_hwnd,
            "last_summary": last_summary,
            "blocked_reason": blocked_reason,
        }

    async def run(
        self,
        *,
        model: str,
        task_text: str,
        executor,
        gate,
        killswitch: KillSwitch,
        max_edge: int,
        guide: bool,
        get_elements: Callable[[Frame, DisplayGeometry, int], Any],
        target_hwnd: int = 0,
        language: str = "en",
        max_turns: int | None = None,
        on_state: Callable[[str, str], None] | None = None,
        on_step: Callable[[str, str, float], None] | None = None,
    ) -> tuple[str, str]:
        """Run an adaptive agentic loop: fast 1-step for simple requests, Plan-and-Execute for complex workflows."""
        client = await self._http()
        complex_mode = (not guide) and is_complex_task(task_text)
        turn_limit = max_turns if max_turns is not None else (10 if complex_mode else 4)
        vision_edge = min(max_edge, 512)
        live = bool(getattr(executor, "live", True))
        lang_hint = _language_hint(language)

        if _is_own_window(target_hwnd):
            target_hwnd = 0

        _trace(f"=== START model={model} lang={language} complex={complex_mode} live={live} task={task_text!r} ===")

        history: list[str] = []
        notes: list[str] = []
        plan: list[str] = []
        seen_task_keys: set[str] = set()
        last_turn_keys: set[str] = set()
        last_summary = ""
        prev_sig: bytes | None = None
        prev_win_title = ""
        stuck_count = 0
        dup_block_streak = 0
        stuck_hint = ""
        self.last_metrics = {}
        self.last_plan = []

        # --- Fast Text-Only Decomposition (~0.4s) for Complex Multi-Step Tasks ---
        if complex_mode:
            if on_state:
                on_state("thinking", "Planning steps…")
            plan = await self._decompose_task(client=client, model=model, task_text=task_text, language=language)
            self.last_plan = list(plan)
            _trace(f"plan={plan!r}")
            if plan and on_step:
                preview = " → ".join(s[:24] for s in plan[:4]) + ("…" if len(plan) > 4 else "")
                on_step(f"Plan ({len(plan)} steps): {preview}", "done", 0.0)

        for turn in range(1, turn_limit + 1):
            if killswitch.stopped:
                return "stopped", "Stopped"

            if plan and on_state:
                on_state("working", f"Step {min(turn, len(plan))}/{len(plan)}…")

            t_turn = time.perf_counter()
            frame, jpeg, disp, cur_sig = await asyncio.to_thread(
                self._grabber.grab_with_sig, vision_edge, 65, target_hwnd
            )
            el_res = await get_elements(frame, disp, target_hwnd)
            if isinstance(el_res, tuple):
                table, win_title, win_hwnd = el_res
            else:
                table, win_title, win_hwnd = el_res, "", 0

            # Follow target window across monitors automatically
            if win_hwnd and win_hwnd != target_hwnd and not _is_own_window(win_hwnd):
                target_hwnd = win_hwnd
                executor.target_hwnd = target_hwnd
                frame2, jpeg2, disp2, sig2 = await asyncio.to_thread(
                    self._grabber.grab_with_sig, vision_edge, 65, target_hwnd
                )
                if disp2.display_id != disp.display_id:
                    frame, jpeg, disp, cur_sig = frame2, jpeg2, disp2, sig2
                    el_res = await get_elements(frame, disp, target_hwnd)
                    if isinstance(el_res, tuple):
                        table, win_title, win_hwnd = el_res

            # --- Visual Change Verification (in live mode) ---
            use_vision_this_turn = guide
            if turn > 1 and prev_sig is not None and live and last_turn_keys:
                diff = _sig_diff(prev_sig, cur_sig)
                same_window = (win_title == prev_win_title)
                if diff < 1.2 and same_window:
                    stuck_count += 1
                    if stuck_count == 1:
                        use_vision_this_turn = True
                        stuck_hint = (
                            "HINT: Your previous action had NO visible effect on screen. "
                            "Inspect the screenshot and try a DIFFERENT button/coordinate/shortcut, or emit `done \"ok\"` if the task is already complete."
                        )
                    else:
                        _trace("=== END stuck_stop ===")
                        return "done", last_summary or "Done"
                else:
                    stuck_count = 0

            open_wins = await asyncio.to_thread(list_open_windows, 6) if complex_mode else []

            def _build_ctx(ui_limit: int, include_turn: bool = False) -> str:
                parts: list[str] = []
                if language not in ("", "en"):
                    parts.append(lang_hint)
                if win_title:
                    parts.append(f"Window: {win_title[:90]}")
                if open_wins:
                    parts.append("Open windows: " + ", ".join(t[:32] for _h, t in open_wins))
                parts.append(f"Task: {task_text}")
                if plan:
                    parts.append("Plan: " + " -> ".join(f"{i + 1}. {s}" for i, s in enumerate(plan)))
                if history:
                    parts.append("Already completed (DO NOT REPEAT):\n- " + "\n- ".join(history[-8:]))
                if notes:
                    parts.append("Memory: " + " | ".join(notes[-5:]))
                if table is not None and len(table) > 0 and not guide:
                    parts.append("UI:\n" + _compact_ui_lines(table, limit=ui_limit))
                if stuck_hint:
                    parts.append(stuck_hint)
                if include_turn:
                    parts.append(f"Turn {turn}/{turn_limit}. Emit the SINGLE next remaining step from Plan; emit `done \"ok\"` ONLY after every step is done.")
                else:
                    parts.append("Emit the SINGLE next remaining step from Plan; emit `done \"ok\"` ONLY after every step is done.")
                return "\n".join(parts)

            outcome: dict[str, Any] | None = None

            # --- STAGE 1: Ultra-Fast Text-Only UIA Pass (~0.4-1.2s, ZERO vision encoding!) ---
            if not use_vision_this_turn and table is not None and len(table) > 0:
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=UIA_SYSTEM_PROMPT,
                    user_prompt=_build_ctx(ui_limit=36),
                    b64_img=None,
                    stage="uia_text",
                    turn=turn,
                    t_turn=t_turn,
                    frame=frame,
                    table=table,
                    executor=executor,
                    gate=gate,
                    killswitch=killswitch,
                    history=history,
                    notes=notes,
                    seen_task_keys=seen_task_keys,
                    last_turn_keys=last_turn_keys,
                    live=live,
                    cur_target_hwnd=target_hwnd,
                    on_step=on_step,
                )
                if outcome.get("stopped"):
                    return "stopped", "Stopped"
                if outcome.get("error"):
                    return "error", outcome["error"]
                if outcome.get("blocked_reason"):
                    return "stopped", f"Blocked: {outcome['blocked_reason']}"

                if outcome.get("need_vision"):
                    outcome = None

            # --- STAGE 2: Fast Streaming Vision Pass (~4.5s on 512px JPEG) ---
            if outcome is None:
                sys_prompt = _GUIDE_SYSTEM_PROMPT if guide else VISION_SYSTEM_PROMPT
                b64_img = base64.b64encode(jpeg).decode("ascii")
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=sys_prompt,
                    user_prompt=_build_ctx(ui_limit=18, include_turn=True),
                    b64_img=b64_img,
                    stage="vision",
                    turn=turn,
                    t_turn=t_turn,
                    frame=frame,
                    table=table,
                    executor=executor,
                    gate=gate,
                    killswitch=killswitch,
                    history=history,
                    notes=notes,
                    seen_task_keys=seen_task_keys,
                    last_turn_keys=last_turn_keys,
                    live=live,
                    cur_target_hwnd=target_hwnd,
                    on_step=on_step,
                )
                if outcome.get("stopped"):
                    return "stopped", "Stopped"
                if outcome.get("error"):
                    return "error", outcome["error"]
                if outcome.get("blocked_reason"):
                    return "stopped", f"Blocked: {outcome['blocked_reason']}"

            # Follow newly opened/focused windows across apps
            retarget = int(outcome.get("retarget_hwnd") or 0)
            if retarget and not _is_own_window(retarget):
                target_hwnd = retarget
                executor.target_hwnd = target_hwnd
            elif outcome.get("acted") and live:
                fg = get_foreground_hwnd()
                if fg and fg != target_hwnd and not _is_own_window(fg):
                    target_hwnd = fg
                    executor.target_hwnd = target_hwnd

            if outcome.get("last_summary"):
                last_summary = outcome["last_summary"]

            turn_cmds = outcome.get("turn_cmds") or []
            dup_blocked = outcome.get("duplicate_blocked") or []
            prev_sig = cur_sig
            prev_win_title = win_title

            # Trust `done` immediately — NEVER override it into looping!
            if outcome.get("saw_done") or guide or outcome.get("saw_say_only"):
                _trace(f"=== END done summary={last_summary!r} ===")
                return "done", last_summary or "Done"

            # If a duplicate action was hard-blocked and nothing new ran:
            if dup_blocked and not turn_cmds:
                dup_block_streak += 1
                if dup_block_streak >= 2:
                    _trace(f"=== END dup_block_stop blocked={dup_blocked!r} ===")
                    return "done", last_summary or "Done"
                stuck_hint = (
                    f"BLOCKED DUPLICATE: `{dup_blocked[0]}` was ALREADY executed earlier! "
                    "Do NOT emit it again — emit ONLY the NEXT unfinished command, or `done \"ok\"` if finished."
                )
            elif not turn_cmds:
                _trace("=== END no_cmd ===")
                return "done", last_summary or "Done"
            else:
                dup_block_streak = 0
                stuck_hint = ""
                last_turn_keys = set(outcome.get("turn_keys") or set())

            await asyncio.sleep(0.35 if live else 0.08)

        _trace(f"=== END turn_limit summary={last_summary!r} ===")
        return "done", last_summary or "Completed"
