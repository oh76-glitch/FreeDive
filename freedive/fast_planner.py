"""FreeDive Agentic Multi-Step Planner (Human-Aware Thought + Hybrid UIA/Vision + Anti-Repeat Guard).

Combines ultra-fast local speed with human-natural reasoning:
- Tier 0 (in engine.py): 0.15-0.3s instant single-app/site launch, media controls, and direct UIA.
- Tier 1 (UIA-first, ~0.5-1.1s): compact 1-line `think:` reasoning (~80ms on GPU) + 1 verified action
  from the live Windows UI tree (zero screenshot encoding!).
- Tier 2 (1-turn Vision fallback, ~4.5s): escalates only when visual inspection is genuinely needed,
  then returns automatically to 0.8s UIA on the next step.
- Complex multi-step tasks: ~0.4s text-only Task Decomposer + cross-request short-term memory +
  hard Python action deduplication + active window following + trace logging (~/.freedive/trace.log).
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from urllib.parse import quote_plus

import httpx
import mss
from PIL import Image

from freefall.commands import Command, parse_line
from freefall.elements import ElementTable
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry, Frame

from .app_finder import APP_FINDER
from .config_store import LANGUAGE_NAMES
from .gemini_bridge import ask_gemini_app
from .office_tools import add_calendar_event, create_excel_spreadsheet, create_word_document
from .uia_bridge import bg_scroll_point, focus_window_by_name, list_open_windows, snapshot_elements
from .win_helpers import copy_to_clipboard, focus_hwnd, get_foreground_hwnd, open_target

_DANGEROUS_PS_RE = re.compile(
    r"\b(?:rm\s+-rf|remove-item\b.*-recurse|format-|clear-disk|stop-computer|restart-computer|"
    r"shutdown\b|reg\s+delete|invoke-expression|\biex\b|downloadstring|net\s+user|bcdedit|"
    r"diskpart|cipher\s+/w|del\s+/[sqf])\b",
    re.I,
)
_RETRY_COMPLAINT_RE = re.compile(
    r"\b(?:didn'?t\s+(?:do|work|skip|open|click)|did\s+not\s+(?:do|work|skip|open|click)|"
    r"try\s+again|still\s+didn'?t|nothing\s+happened|wrong\s+one)\b",
    re.I,
)


def _run_safe_powershell(cmd: str) -> tuple[bool, str]:
    """Run a bounded, safety-checked PowerShell command for Skydive-style OS discovery & automation."""
    clean = (cmd or "").strip()
    if not clean:
        return False, "empty command"
    if _DANGEROUS_PS_RE.search(clean):
        return False, "blocked potentially destructive command"
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", clean],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=10,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        combined = out if out else err
        if len(combined) > 700:
            combined = combined[:700] + "…"
        return proc.returncode == 0, combined or "(no output)"
    except subprocess.TimeoutExpired:
        return False, "command timed out (10s limit)"
    except Exception as exc:
        return False, str(exc)

TRACE_PATH = Path.home() / ".freedive" / "trace.log"


def _trace(msg: str) -> None:
    try:
        TRACE_PATH.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%H:%M:%S")
        with TRACE_PATH.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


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
        f"labels are often in English. Translate intent to the matching UI controls, and write say \"...\" replies in {name}."
    )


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
    r"\b(?:open|launch|start|go\s+to|navigate|search|find|look\s+for|look\s+up|watch|browse|pick|"
    r"click|press|select|play|pause|type|write|draft|save|copy|paste|download|upload|close|switch|"
    r"scroll|compare|summarize|create|make|send|reply|fill|rename|delete|move|check|turn\s+on|turn\s+off|"
    r"enable|disable|export)\b",
    re.I,
)
_COMPLEX_KEYWORD_RE = re.compile(
    r"\b(?:compare|summarize|research|step\s+by\s+step|workflow|multi[- ]step|and\s+save|"
    r"and\s+send|and\s+play|and\s+open|and\s+click|and\s+search|and\s+look\s+for|and\s+find|"
    r"and\s+watch|and\s+type|and\s+write|and\s+copy|and\s+summarize|and\s+tell\s+me|"
    r"write\s+a\b|draft\s+a\b|fill\s+out|set\s+up|change\s+(?:the\s+)?settings?|settings?\s+(?:of|in|for)|"
    r"make\s+(?:the\s+)?default|set\s+.+\s+as\s+default|default\s+search\s+engine|configure)\b",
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

DECOMPOSER_SYSTEM_PROMPT = """Break a Windows task into 2 to 4 short numbered steps (1. ..., 2. ...). No markdown or prose.
Rules:
- Read Current Screen Context (Window, URL/File, Open tabs, Visible text) FIRST to understand what the user is looking at!
- For Chrome settings, ALWAYS make Step 1: `Open chrome://settings/search` (for search engine) or `Open chrome://settings` (NEVER "Click three-dot menu").
- For Windows settings, make Step 1: `Open ms-settings:<page>`.
- For creating rich Word documents, Excel spreadsheets, or Calendar events, use `gemini_doc`, `gemini_excel`, `gemini_write`, or `add_calendar` directly in Step 1 (NEVER open Word/Excel manually!).
- For searching YouTube or Google, write "Search YouTube for <query>" or "Search Google for <query>" in 1 step.
- Only include steps the user actually asked for."""

UIA_SYSTEM_PROMPT = """You are FreeDive — a sharp, witty, confident Windows AI co-pilot (like JARVIS + Skydive). You ALWAYS read what is currently on screen (Window, Current URL/File, Open tabs, Visible on screen, UI) to understand what the user is trying to do.
Voice & personality: crisp, natural, friendly, proactive, never robotic; own any hiccup honestly and fix it fast.
Always start with ONE concise `think:` line (max 14 words) explaining what you see on screen and what the user wants, then emit 1 command (or an atomic focus->type->enter chain or same-window keyboard sequence). No markdown.

Commands:
think: what's on screen + what user wants (max 14 words)
press #N              (click element #N ONLY if its exact quoted name in UI matches — NO extra words after #N)
type #N "text"        (type into a page text field #N; NEVER type YouTube searches into Chrome's "Address and search bar" — use `youtube_search`!)
type "text"           (type into currently focused editor/field)
press KEY             (return, tab, escape, space, k, f, m, c, l, j, left, right, up, down, win+up, win+down, ctrl+t, ctrl+w, ctrl+l, ctrl+s, ctrl+a, ctrl+c, ctrl+v, alt+left, alt+right, f5, alt+f4)
repeat N press KEY    (repeat key N times, max 25 — e.g. `repeat 12 press l` skips +2 minutes on YouTube!)
open "AppFileOrURL"   (autonomously launches ANY Windows app, file, folder, https:// URL, chrome://settings/search, or ms-settings: page!)
youtube_search "q"    (jump directly to YouTube search results in Chrome in 1 step — ALWAYS prefer this over Chrome's address bar!)
web_search "q"        (jump directly to Google search results in Chrome in 1 step!)
scroll_find "text"    (scroll down until "text" appears)
focus "WindowName"    (switch to an open window)
run_ps "command"      (run a safe PowerShell command to read files/paths, inspect system, create files/folders, control volume; output returns next turn!)
ask_gemini "prompt"   (asks the user's Google Gemini app for smarter answers/research/ideas and speaks the reply!)
gemini_write "prompt" (asks Google Gemini to write rich text, switches back to the active Word/Notepad/editor window, and pastes it cleanly!)
gemini_doc "Title" "prompt"    (asks Google Gemini to write a full formatted Word .docx on Desktop and opens it in Word!)
gemini_excel "Title" "prompt"  (asks Google Gemini to build a clean Excel .xlsx table with formulas on Desktop and opens it in Excel!)
create_doc "Title" "Body text with \\n paragraphs"   (quick local Word .docx on Desktop)
create_excel "Title" "Col1,Col2 | val1,val2 | Total,=SUM(B2:B2)"  (quick local Excel .xlsx on Desktop)
add_calendar "Title" "YYYY-MM-DD HH:MM" 60  (saves .ics event and opens pre-filled Google Calendar event in Chrome!)
scroll 500 500 0 360  (positive=down, negative=up)
wait 1000             (wait ms)
note "fact"           (save fact to Memory)
say "reply"           (speak/answer user naturally)
need_vision           (use when you must SEE the pixels: video thumbnails, PDF pages, images, icons, visual questions)
done "brief feedback" (emit ONLY after you actually completed the goal — NEVER claim done if a previous attempt FAILED!)

Key Windows, Chrome & YouTube shortcuts you know:
- Chrome settings: `open "chrome://settings/search"` (default search engine), `open "chrome://settings"` (general settings), `open "chrome://extensions"`, `open "chrome://downloads"`.
- Windows settings: `open "ms-settings:display"`, `open "ms-settings:sound"`, `open "ms-settings:defaultapps"`, `open "ms-settings:bluetooth"`.
- YouTube/video: `f` = fullscreen, `k` = play/pause, `l` = +10s (`repeat 12 press l` = +2 min!), `j` = -10s, `m` = mute, `c` = captions.
- Windows: `win+up` = maximize window, `alt+f4` = close window, `ctrl+l` = browser URL bar.

Rules:
- When the user asks to write an essay, summary, report, email, Word document, Excel sheet, or deep research question (or says "ask Gemini" / "use Gemini"): prefer `gemini_write` (if inside Word/Notepad/email), `gemini_doc` (new Word doc), `gemini_excel` (new Excel), or `ask_gemini` (questions/research) for Gemini-quality output!
- For Chrome search engine settings, ALWAYS use `open "chrome://settings/search"` (and `add_calendar` for calendar events).
- ALWAYS use Window, Current URL/File, Open tabs, and Visible on screen to understand ambiguous pronouns ("this", "it", "that file", "switch to YouTube", "summarize this") and repair slight voice-transcription slips!
- If the user asks about a PDF, image, video, or page content not fully shown in Visible on screen, emit `need_vision` (or `run_ps` to read a local file!) so you actually inspect it instead of guessing.
- If the user says you didn't do something or a previous step FAILED, DO NOT claim "already done" — actually perform the action now!
- NEVER repeat anything in "Already completed". Move to the next unfinished step or emit `done "..."`."""

VISION_SYSTEM_PROMPT = """You are FreeDive — a sharp, friendly, confident Windows AI co-pilot using the screenshot (0-1000 grid: 0,0 top-left, 1000,1000 bottom-right).
Start with ONE short `think:` line (max 14 words), then output ONE command (or `click X Y` -> `type "text"` -> `press return`). No markdown.

Commands:
think: short reason
click X Y
double X Y
rightclick X Y
scroll X Y 0 DY    (DY=360 down, DY=-360 up)
type "text"
press KEY          (return, tab, escape, space, ctrl+t, ctrl+w, ctrl+l, ctrl+s, ctrl+a, ctrl+c, ctrl+v, alt+f4, backspace)
press #N           (click numbered UI element #N — no extra words after #N)
type #N "text"
open "AppOrURL"
focus "WindowName"
wait 1000
note "fact"
say "reply"
done "summary"

Rules:
- If the user is chatting or asking a question about the screen, reply ONLY with `say "short factual answer"` then `done "ok"`. Do NOT click or type.
- NEVER repeat anything in "Already completed". Move to the next unfinished step or emit `done "ok"`.
- Click visible targets directly (videos, thumbnails, buttons, links)."""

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
    v, a = cmd.verb, cmd.args
    if v == "open":
        tgt = str(a.get("text") or a.get("target") or "").strip().lower()
        return ("task", f"open:{tgt}")
    if v in ("type", "el_type"):
        txt = str(a.get("text") or "").strip().lower()
        return ("task", f"type:{txt}")
    if v in ("click", "double"):
        bx = int(a.get("x", 0)) // 12
        by = int(a.get("y", 0)) // 12
        return ("consecutive", f"{v}:{bx},{by}")
    if v in ("el_press", "el_focus"):
        return ("consecutive", f"{v}:{a.get('el')}")
    if v == "press":
        keys = "+".join(str(k).lower() for k in (a.get("keys") or []))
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
    if low.startswith(("think:", "thought:", "reasoning:")):
        return ("think", line.split(":", 1)[1].strip()[:180])
    if low in ("step_done", "step done", "next_step", "next step"):
        return ("step_done", None)
    m_note = re.match(r'^note\s+["\'](.+)["\']$', line, re.I)
    if m_note:
        return ("note", m_note.group(1).strip()[:160])
    m_focus = re.match(r'^focus\s+["\'](.+)["\']$', line, re.I)
    if m_focus:
        return ("focus", m_focus.group(1).strip()[:80])
    m_yt = re.match(r'^youtube_search\s+["\'](.+)["\']$', line, re.I)
    if m_yt:
        return ("youtube_search", m_yt.group(1).strip()[:120])
    m_ws = re.match(r'^web_search\s+["\'](.+)["\']$', line, re.I)
    if m_ws:
        return ("web_search", m_ws.group(1).strip()[:120])
    m_sf = re.match(r'^scroll_find\s+["\'](.+)["\']$', line, re.I)
    if m_sf:
        return ("scroll_find", m_sf.group(1).strip()[:80])
    m_rep = re.match(r"^repeat\s+(\d{1,2})\s+(.+)$", line, re.I)
    if m_rep:
        cnt = max(1, min(25, int(m_rep.group(1))))
        return ("repeat", (cnt, m_rep.group(2).strip()))
    m_ps = re.match(r'^run_ps\s+["\'](.+)["\']$', line, re.I)
    if m_ps:
        return ("run_ps", m_ps.group(1).strip()[:300])
    m_ag = re.match(r'^ask_gemini\s+["\'](.+)["\']$', line, re.I)
    if m_ag:
        return ("ask_gemini", m_ag.group(1).strip())
    m_gw = re.match(r'^gemini_write\s+["\'](.+)["\']$', line, re.I)
    if m_gw:
        return ("gemini_write", m_gw.group(1).strip())
    m_gd = re.match(r'^gemini_doc\s+["\']([^"\']+)["\'](?:\s+["\'](.+)["\'])?$', line, re.I)
    if m_gd:
        t_val = m_gd.group(1).strip()
        p_val = (m_gd.group(2) or t_val).strip()
        return ("gemini_doc", (t_val[:60], p_val))
    m_gx = re.match(r'^gemini_excel\s+["\']([^"\']+)["\'](?:\s+["\'](.+)["\'])?$', line, re.I)
    if m_gx:
        t_val = m_gx.group(1).strip()
        p_val = (m_gx.group(2) or t_val).strip()
        return ("gemini_excel", (t_val[:60], p_val))
    m_doc = re.match(r'^create_doc\s+["\']([^"\']+)["\'](?:\s+["\'](.*)["\'])?$', line, re.I)
    if m_doc:
        return ("create_doc", (m_doc.group(1).strip(), (m_doc.group(2) or "").strip()))
    m_xls = re.match(r'^create_excel\s+["\']([^"\']+)["\'](?:\s+["\'](.*)["\'])?$', line, re.I)
    if m_xls:
        return ("create_excel", (m_xls.group(1).strip(), (m_xls.group(2) or "").strip()))
    m_cal = re.match(r'^add_calendar\s+["\']([^"\']+)["\']\s+["\']([^"\']+)["\'](?:\s+(\d+))?(?:\s+["\']([^"\']*)["\'])?$', line, re.I)
    if m_cal:
        mins = int(m_cal.group(3)) if m_cal.group(3) else 60
        return ("add_calendar", (m_cal.group(1).strip(), m_cal.group(2).strip(), mins, (m_cal.group(4) or "").strip()))
    m_wait = re.match(r"^(?:wait|sleep)\s+(\d+)(?:\s*ms)?$", line, re.I)
    if m_wait:
        ms = max(100, min(4000, int(m_wait.group(1))))
        return ("wait", ms)
    return None


def _normalize_line(
    raw: str, frame_w: int, frame_h: int, table: ElementTable | None, *, last_verb: str = ""
) -> Command | None:
    line = raw.strip().strip("`").lstrip("-*• ").strip()
    if not line:
        return None
    # Normalize curly/smart quotes from 8B models so parse_line never rejects valid text
    line = line.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')

    # 0. Navigation shorthand aliases (`back`, `forward`, `refresh`, `new_tab`, `close_tab`)
    nav_map = {
        "back": "press alt+left",
        "forward": "press alt+right",
        "refresh": "press f5",
        "reload": "press f5",
        "new_tab": "press ctrl+t",
        "close_tab": "press ctrl+w",
        "switch_tab": "press ctrl+tab",
    }
    if line.lower() in nav_map:
        line = nav_map[line.lower()]

    # 1. Strip trailing quoted label after `press #25 "Home"` or `click #8 "Address bar"` (real 4B failure mode!)
    m_el_lbl = re.match(r"^(press|click|focus)\s+(#\d+)\s+[\"'].*[\"']$", line, re.I)
    if m_el_lbl:
        line = f"{m_el_lbl.group(1).lower()} {m_el_lbl.group(2)}"

    # 2. Fix bare `press` right after `type` -> `press return`
    if line.lower() == "press" and last_verb in ("type", "el_type"):
        line = "press return"

    # 3. Fix `press 511 287` (two ints) -> `click 511 287`
    m_press_xy = re.match(r"^press\s+(\d+)[,\s]+(\d+)$", line, re.I)
    if m_press_xy:
        line = f"click {m_press_xy.group(1)} {m_press_xy.group(2)}"

    # 4. Fix `press 9` (missing `#` when #9 exists in live UI table!) -> `press #9`
    m_bare_el = re.match(r"^(press|click)\s+(\d{1,3})$", line, re.I)
    if m_bare_el and table is not None and int(m_bare_el.group(2)) in table.elements:
        line = f"press #{m_bare_el.group(2)}"

    # 5. Fix `press ctrl + shift + esc` (spaces around `+`) -> `press ctrl+shift+esc`
    if line.lower().startswith("press ") and "+" in line:
        key_part = re.sub(r"\s*\+\s*", "+", line[6:].strip())
        line = f"press {key_part}"

    # 6. Fix `type "Ctrl+S"` / `type "Alt+F4"` emitted by small models -> `press ctrl+s`
    m_type_key = re.match(r'^type\s+["\']((?:ctrl|alt|shift|win)\+[a-z0-9]+|enter|return|escape|tab)["\']$', line, re.I)
    if m_type_key:
        line = f"press {m_type_key.group(1).lower()}"

    # 6b. Fix malformed `type "Search box" "actual text"` (two quoted strings) -> `type "actual text"`
    m_two_q = re.match(r'^type\s+["\'][^"\']+["\']\s+(["\'].+["\'])$', line, re.I)
    if m_two_q:
        line = f"type {m_two_q.group(1)}"

    # 7. Fix swapped `type "text" #N` emitted by smaller models -> `type #N "text"`
    m_swap = re.match(r'^type\s+(".*?"|\'.*?\')\s+(#\d+)$', line, re.I)
    if m_swap:
        line = f"type {m_swap.group(2)} {m_swap.group(1)}"

    # 8. Strip wrapping `cmd(a, b)` parentheses on coordinate verbs
    m_call = re.match(r"^([A-Za-z_]+)\s*\(([^)]+)\)$", line)
    if m_call and m_call.group(1).lower() in (
        "click", "double", "rightclick", "move", "scroll", "point", "circle", "arrow", "highlight"
    ):
        line = f"{m_call.group(1)} {m_call.group(2).replace(',', ' ')}"

    # 9. Handle `rightclick X Y` convenience alias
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
    """Human-aware 2-stage streaming Ollama planner with 1-line thought, memory, and anti-repeat guard."""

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
        screen_summary: str = "",
        recent_context: list[str] | None = None,
    ) -> list[str]:
        parts: list[str] = []
        if language not in ("", "en"):
            parts.append(_language_hint(language))
        if screen_summary:
            parts.append(screen_summary)
        if recent_context:
            parts.append("Recent conversation:\n" + "\n".join(recent_context[-2:]))
        parts.append(f"Task: {task_text}")
        payload = {
            "model": model,
            "stream": False,
            "keep_alive": "60m",
            "options": {"temperature": 0.0, "num_predict": 95},
            "messages": [
                {"role": "system", "content": DECOMPOSER_SYSTEM_PROMPT},
                {"role": "user", "content": "\n".join(parts)},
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
        on_thought: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
        if b64_img is not None:
            user_msg["images"] = [b64_img]

        payload = {
            "model": model,
            "stream": True,
            "keep_alive": "60m",
            "options": {
                "temperature": 0.0 if b64_img is None else 0.1,
                "num_predict": 260 if b64_img is None else 160,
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
        thought_text = ""
        saw_done = False
        saw_say_only = False
        acted = False
        last_verb = ""
        last_had_error = False
        need_vision = False
        retarget_hwnd = 0
        last_summary = ""
        blocked_reason = ""
        t_req = time.perf_counter()
        ttft_s: float | None = None

        async def _handle_line(raw_line: str) -> bool:
            nonlocal need_vision, saw_done, saw_say_only, acted, last_verb, last_had_error
            nonlocal retarget_hwnd, last_summary, blocked_reason, thought_text
            clean_raw = raw_line.strip()
            if clean_raw:
                raw_lines.append(clean_raw)
            if b64_img is None and _is_need_vision(raw_line):
                need_vision = True
                return True

            meta = _parse_meta_directive(raw_line)
            if meta is not None:
                kind, val = meta
                if kind == "think":
                    thought_text = str(val)
                    if on_thought and thought_text:
                        on_thought(thought_text)
                    return False
                if kind == "step_done":
                    return acted
                if kind == "note":
                    notes.append(str(val))
                    history.append(f'Turn {turn}: note "{val}"')
                    if on_step:
                        on_step(f'Noted: "{str(val)[:34]}"', "done", 0.0)
                    return False
                if kind in ("youtube_search", "web_search"):
                    if acted:
                        return True
                    q = str(val)
                    skey = f"{kind}:{q.lower()}"
                    if skey in seen_task_keys:
                        duplicate_blocked.append(f'{kind} "{q}"')
                        return False
                    url = (
                        f"https://www.youtube.com/results?search_query={quote_plus(q)}"
                        if kind == "youtube_search"
                        else f"https://www.google.com/search?q={quote_plus(q)}"
                    )
                    t_s = time.perf_counter()
                    if live:
                        ok_u, _k, _lbl = await asyncio.to_thread(open_target, url)
                        if ok_u:
                            new_fg = await _wait_for_opened_window(cur_target_hwnd, "chrome", timeout_s=2.0)
                            if new_fg:
                                retarget_hwnd = new_fg
                    else:
                        ok_u = True
                    if ok_u:
                        acted = True
                        last_verb = "open"
                        seen_task_keys.add(skey)
                        turn_keys.add(skey)
                        turn_cmds.append(f'{kind} "{q}"')
                        history.append(f'Turn {turn}: {kind} "{q}" (ok)')
                        if on_step:
                            where = "YouTube" if kind == "youtube_search" else "Google"
                            lbl = f'Searched {where} for "{q[:26]}"' + ("" if live else " (dry-run)")
                            on_step(lbl, "done", time.perf_counter() - t_s)
                        return True
                    return False
                if kind == "scroll_find":
                    if acted:
                        return True
                    needle = str(val).lower()
                    t_sf = time.perf_counter()
                    found_name = ""
                    if live:
                        cx = (frame.display.x + frame.display.width_pt * 0.5) if frame.display else 960.0
                        cy = (frame.display.y + frame.display.height_pt * 0.5) if frame.display else 540.0
                        for _attempt in range(4):
                            await asyncio.to_thread(bg_scroll_point, cx, cy, 420)
                            await asyncio.sleep(0.35)
                            _t2, infos2, _w2 = await asyncio.to_thread(
                                snapshot_elements,
                                fallback_hwnd=cur_target_hwnd,
                                limit=36,
                                budget_s=0.30,
                            )
                            for inf in infos2.values():
                                if needle in (inf.name or "").lower():
                                    found_name = inf.name
                                    break
                            if found_name:
                                break
                    acted = True
                    last_verb = "scroll"
                    turn_cmds.append(f'scroll_find "{val}"')
                    status_str = f'found "{found_name[:35]}"' if found_name else "scrolled down"
                    history.append(f'Turn {turn}: scroll_find "{val}" ({status_str})')
                    if on_step:
                        on_step(f'Scrolled for "{str(val)[:24]}" ({status_str})', "done", time.perf_counter() - t_sf)
                    return True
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
                if kind == "repeat":
                    cnt, inner_raw = val
                    inner_cmd = _normalize_line(inner_raw, frame.width, frame.height, table)
                    if inner_cmd is None or inner_cmd.verb not in ("press", "scroll"):
                        return False
                    rkey = f"repeat:{cnt}:{inner_cmd.raw.lower()}"
                    if rkey in last_turn_keys:
                        duplicate_blocked.append(f"repeat {cnt} {inner_cmd.raw}")
                        return False
                    t_r = time.perf_counter()
                    v = await gate.check(inner_cmd, frame)
                    v = await gate.finalize(inner_cmd, v)
                    if v.action == "deny":
                        blocked_reason = v.reason
                        return True
                    for _i in range(cnt):
                        if killswitch.stopped:
                            return True
                        await executor.execute(inner_cmd, frame)
                        await asyncio.sleep(0.025 if live else 0.0)
                    acted = True
                    last_verb = "press"
                    turn_keys.add(rkey)
                    turn_cmds.append(f"repeat {cnt} {inner_cmd.raw}")
                    history.append(f"Turn {turn}: repeat {cnt} {inner_cmd.raw} (ok)")
                    if on_step:
                        on_step(f"Repeated {inner_cmd.raw} ×{cnt}", "done", time.perf_counter() - t_r)
                    return False
                if kind == "run_ps":
                    if acted:
                        return True
                    ps_cmd = str(val)
                    pkey = f"run_ps:{ps_cmd.lower()}"
                    if pkey in seen_task_keys:
                        duplicate_blocked.append(f'run_ps "{ps_cmd[:40]}"')
                        return False
                    t_p = time.perf_counter()
                    if live:
                        ok_ps, ps_out = await asyncio.to_thread(_run_safe_powershell, ps_cmd)
                    else:
                        ok_ps, ps_out = True, "(dry-run skipped PowerShell)"
                    seen_task_keys.add(pkey)
                    turn_keys.add(pkey)
                    acted = True
                    last_verb = "run_ps"
                    turn_cmds.append(f'run_ps "{ps_cmd[:40]}"')
                    notes.append(f"PS({ps_cmd[:30]}): {ps_out[:240]}")
                    history.append(f'Turn {turn}: run_ps ({("ok" if ok_ps else "err")}: {ps_out[:90]})')
                    if on_step:
                        on_step(f"Ran system tool ({'ok' if ok_ps else 'blocked'})", "done" if ok_ps else "error", time.perf_counter() - t_p)
                    return True
                if kind in ("ask_gemini", "gemini_write", "gemini_doc", "gemini_excel"):
                    if acted:
                        return True
                    t_g = time.perf_counter()
                    if on_step:
                        on_step("Asking Google Gemini…", "working", 0.0)
                    if kind == "ask_gemini":
                        g_prompt = str(val)
                        if live:
                            ok_g, g_reply = await asyncio.to_thread(
                                ask_gemini_app,
                                f"{g_prompt}\n(Give a clear, concise answer with no preamble.)",
                                return_to_hwnd=cur_target_hwnd,
                            )
                        else:
                            ok_g, g_reply = True, f"(dry-run Gemini reply for: {g_prompt[:40]})"
                        acted = True
                        last_verb = "ask_gemini"
                        turn_cmds.append(f'ask_gemini "{g_prompt[:40]}"')
                        if ok_g:
                            notes.append(f"Gemini: {g_reply[:300]}")
                            last_summary = g_reply[:420]
                            if on_step:
                                on_step("Got answer from Gemini", "done", time.perf_counter() - t_g)
                            executor.on_say(g_reply[:420])
                            saw_done = True
                        else:
                            last_summary = g_reply
                            if on_step:
                                on_step(f"Gemini error: {g_reply[:36]}", "error", time.perf_counter() - t_g)
                        return True

                    if kind == "gemini_write":
                        g_prompt = str(val)
                        if live:
                            ok_g, g_reply = await asyncio.to_thread(
                                ask_gemini_app,
                                f"{g_prompt}\n(Output ONLY the final clean text ready to paste into a document — no intro, no 'Sure!', no markdown fences.)",
                                return_to_hwnd=cur_target_hwnd,
                            )
                        else:
                            ok_g, g_reply = True, f"(dry-run Gemini essay for: {g_prompt[:40]})"
                        acted = True
                        last_verb = "gemini_write"
                        turn_cmds.append(f'gemini_write "{g_prompt[:40]}"')
                        if ok_g:
                            if live:
                                if cur_target_hwnd:
                                    focus_hwnd(cur_target_hwnd)
                                    await asyncio.sleep(0.15)
                                type_cmd = Command("type", {"text": g_reply}, f'type "{g_reply[:40]}..."', 0)
                                await executor.execute(type_cmd, frame)
                            last_summary = "Done — drafted with Gemini and pasted right into your document."
                            if on_step:
                                on_step("Drafted with Gemini & pasted", "done", time.perf_counter() - t_g)
                            saw_done = True
                        else:
                            last_summary = g_reply
                            if on_step:
                                on_step(f"Gemini error: {g_reply[:36]}", "error", time.perf_counter() - t_g)
                        return True

                    if kind == "gemini_doc":
                        doc_title, g_prompt = val
                        if live:
                            ok_g, g_reply = await asyncio.to_thread(
                                ask_gemini_app,
                                f"Write a well-structured document titled '{doc_title}' about: {g_prompt}. Use # for section headings and clean paragraphs. Output ONLY the document text (no intro).",
                                return_to_hwnd=cur_target_hwnd,
                            )
                            if ok_g:
                                ok_d, path_or_err, fname = await asyncio.to_thread(
                                    create_word_document, doc_title, g_reply, open_after=True
                                )
                            else:
                                ok_d, path_or_err, fname = False, g_reply, doc_title
                        else:
                            ok_d, path_or_err, fname = True, f"Desktop/{doc_title}.docx", f"{doc_title}.docx"
                        acted = True
                        last_verb = "gemini_doc"
                        turn_cmds.append(f'gemini_doc "{doc_title}"')
                        if ok_d:
                            last_summary = f'Drafted with Gemini and saved "{fname}" on your Desktop.'
                            if on_step:
                                on_step(f'Gemini Word doc "{fname}"', "done", time.perf_counter() - t_g)
                            saw_done = True
                        else:
                            last_summary = path_or_err
                            if on_step:
                                on_step(f"Gemini doc error: {path_or_err[:34]}", "error", time.perf_counter() - t_g)
                        return True

                    if kind == "gemini_excel":
                        x_title, g_prompt = val
                        if live:
                            ok_g, g_reply = await asyncio.to_thread(
                                ask_gemini_app,
                                f"Create a spreadsheet for '{x_title}': {g_prompt}. Reply ONLY with plain comma-separated rows separated by newlines (first row headers, numeric values without currency symbols, Excel formulas like =SUM(B2:B5) where helpful). No markdown, no explanations.",
                                return_to_hwnd=cur_target_hwnd,
                            )
                            if ok_g:
                                ok_x, path_or_err, fname = await asyncio.to_thread(
                                    create_excel_spreadsheet, x_title, g_reply, open_after=True
                                )
                            else:
                                ok_x, path_or_err, fname = False, g_reply, x_title
                        else:
                            ok_x, path_or_err, fname = True, f"Desktop/{x_title}.xlsx", f"{x_title}.xlsx"
                        acted = True
                        last_verb = "gemini_excel"
                        turn_cmds.append(f'gemini_excel "{x_title}"')
                        if ok_x:
                            last_summary = f'Built with Gemini and saved "{fname}" on your Desktop.'
                            if on_step:
                                on_step(f'Gemini Excel "{fname}"', "done", time.perf_counter() - t_g)
                            saw_done = True
                        else:
                            last_summary = path_or_err
                            if on_step:
                                on_step(f"Gemini Excel error: {path_or_err[:34]}", "error", time.perf_counter() - t_g)
                        return True

                if kind == "create_doc":
                    if acted:
                        return True
                    doc_title, doc_body = val
                    t_d = time.perf_counter()
                    if live:
                        ok_d, path_or_err, fname = await asyncio.to_thread(create_word_document, doc_title, doc_body, open_after=True)
                    else:
                        ok_d, path_or_err, fname = True, f"Desktop/{doc_title}.docx", f"{doc_title}.docx"
                    acted = True
                    last_verb = "create_doc"
                    turn_cmds.append(f'create_doc "{doc_title}"')
                    history.append(f'Turn {turn}: create_doc "{fname}" ({("ok" if ok_d else path_or_err)})')
                    if ok_d:
                        last_summary = f'Created Word document "{fname}" on your Desktop.'
                        if on_step:
                            on_step(f'Created Word doc "{fname}"' + ("" if live else " (dry-run)"), "done", time.perf_counter() - t_d)
                        saw_done = True
                    elif on_step:
                        on_step(f"Doc error: {path_or_err[:36]}", "error", time.perf_counter() - t_d)
                    return True
                if kind == "create_excel":
                    if acted:
                        return True
                    x_title, x_rows = val
                    t_x = time.perf_counter()
                    if live:
                        ok_x, path_or_err, fname = await asyncio.to_thread(create_excel_spreadsheet, x_title, x_rows, open_after=True)
                    else:
                        ok_x, path_or_err, fname = True, f"Desktop/{x_title}.xlsx", f"{x_title}.xlsx"
                    acted = True
                    last_verb = "create_excel"
                    turn_cmds.append(f'create_excel "{x_title}"')
                    history.append(f'Turn {turn}: create_excel "{fname}" ({("ok" if ok_x else path_or_err)})')
                    if ok_x:
                        last_summary = f'Created Excel spreadsheet "{fname}" on your Desktop.'
                        if on_step:
                            on_step(f'Created Excel "{fname}"' + ("" if live else " (dry-run)"), "done", time.perf_counter() - t_x)
                        saw_done = True
                    elif on_step:
                        on_step(f"Excel error: {path_or_err[:36]}", "error", time.perf_counter() - t_x)
                    return True
                if kind == "add_calendar":
                    if acted:
                        return True
                    c_title, c_start, c_mins, c_det = val
                    t_c = time.perf_counter()
                    if live:
                        ok_c, path_or_err, lbl = await asyncio.to_thread(add_calendar_event, c_title, c_start, c_mins, c_det, open_after=True)
                    else:
                        ok_c, path_or_err, lbl = True, "(dry-run)", f"{c_title} ({c_start})"
                    acted = True
                    last_verb = "add_calendar"
                    turn_cmds.append(f'add_calendar "{c_title}"')
                    history.append(f'Turn {turn}: add_calendar "{lbl}" ({("ok" if ok_c else path_or_err)})')
                    if ok_c:
                        last_summary = f'Scheduled "{lbl}" in your calendar.'
                        if on_step:
                            on_step(f'Added event "{lbl[:32]}"' + ("" if live else " (dry-run)"), "done", time.perf_counter() - t_c)
                        saw_done = True
                    elif on_step:
                        on_step(f"Calendar error: {path_or_err[:36]}", "error", time.perf_counter() - t_c)
                    return True
                if kind == "wait":
                    ms = int(val)
                    await asyncio.sleep(ms / 1000.0 if live else min(0.12, ms / 1000.0))
                    turn_cmds.append(f"wait {ms}")
                    history.append(f"Turn {turn}: wait {ms}ms")
                    if on_step:
                        on_step(f"Waited {ms / 1000:.1f}s", "done", ms / 1000.0)
                    return True

            cmd = _normalize_line(raw_line, frame.width, frame.height, table, last_verb=last_verb)
            if cmd is None:
                return False
            if cmd.verb == "done":
                last_summary = str(cmd.args.get("summary") or cmd.args.get("text") or "Done")
                saw_done = True
                return True

            # ROLE SAFETY GUARD: if `type #N "..."` targets a non-text element (e.g. Word page/ribbon button),
            # DON'T throw away the user's text! Convert it to direct `type "..."` into the active document/field
            # when it's prose/content (>20 chars or inside Word/Notepad/Docs), otherwise escalate to Vision.
            if cmd.verb == "el_type" and table is not None:
                el_info = table.elements.get(cmd.args.get("el"))
                role = str(el_info.get("role") or "").lower() if isinstance(el_info, dict) else ""
                if role not in ("field", "document", "combobox", "edit", "searchfield"):
                    txt_val = str(cmd.args.get("text") or "")
                    if len(txt_val) >= 16 or any(
                        w in _hwnd_title(cur_target_hwnd).lower() for w in ("word", "notepad", "docs", "code", "writer")
                    ):
                        cmd = Command("type", {"text": txt_val}, f'type "{txt_val}"', cmd.index)
                    elif b64_img is None:
                        need_vision = True
                        return True
                    else:
                        cmd = Command("type", {"text": txt_val}, f'type "{txt_val}"', cmd.index)

            # HARD PYTHON DEDUPLICATION GUARD
            scope, dkey = _cmd_dedup_key(cmd)
            if scope == "task" and dkey in seen_task_keys:
                duplicate_blocked.append(cmd.raw)
                return False
            if scope == "consecutive" and dkey in last_turn_keys:
                duplicate_blocked.append(cmd.raw)
                return False

            # Allow natural atomic chains in 1 turn:
            # 1. `click`/`press #N`/`ctrl+l` -> `type "..."` -> `press return` (focus input + type + submit!)
            # 2. Same-window keyboard shortcut sequences (`press f`, `press k`, `repeat 12 press l`)
            # Still stop before speculative actions after `open` or `focus` or a 2nd unrelated `click`!
            if acted and cmd.verb != "say":
                is_submit_enter = (
                    last_verb in ("type", "el_type")
                    and cmd.verb == "press"
                    and cmd.args.get("keys") == ["return"]
                )
                is_type_after_focus = (
                    last_verb in ("click", "el_press", "el_focus", "press")
                    and cmd.verb == "type"
                    and len(turn_cmds) < 3
                )
                is_safe_key_chain = (
                    last_verb == "press"
                    and cmd.verb == "press"
                    and len(turn_cmds) < 4
                )
                if not (is_submit_enter or is_type_after_focus or is_safe_key_chain):
                    return True

            v = await gate.check(cmd, frame)
            v = await gate.finalize(cmd, v)
            if v.action == "deny":
                blocked_reason = v.reason
                return True

            res = await executor.execute(cmd, frame)
            last_had_error = bool(res.error)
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
                    new_fg = await _wait_for_opened_window(cur_target_hwnd, target_str, timeout_s=2.0)
                    if new_fg:
                        retarget_hwnd = new_fg
                return True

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
            f"turn={turn} stage={stage} ttft={ttft_s}s think={thought_text!r} raw={raw_lines!r} "
            f"ran={turn_cmds!r} dup_blocked={duplicate_blocked!r} need_vision={need_vision} done={saw_done}"
        )

        return {
            "turn_cmds": turn_cmds,
            "turn_keys": turn_keys,
            "duplicate_blocked": duplicate_blocked,
            "saw_done": saw_done,
            "saw_say_only": saw_say_only,
            "acted": acted,
            "had_error": last_had_error,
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
        recent_context: list[str] | None = None,
        recent_activity: list[str] | None = None,
        max_turns: int | None = None,
        on_state: Callable[[str, str], None] | None = None,
        on_step: Callable[[str, str, float], None] | None = None,
        on_thought: Callable[[str], None] | None = None,
    ) -> tuple[str, str]:
        """Run an adaptive human-aware loop: 1-step fast lane for simple tasks, Plan-and-Execute for complex ones."""
        client = await self._http()
        complex_mode = (not guide) and is_complex_task(task_text)
        turn_limit = max_turns if max_turns is not None else (12 if complex_mode else 6)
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

        # Grab initial live screen context BEFORE decomposing so the planner sees URL, tabs, and visible text!
        init_frame, init_jpeg, init_disp, init_sig = await asyncio.to_thread(
            self._grabber.grab_with_sig, vision_edge, 65, target_hwnd
        )
        init_el = await get_elements(init_frame, init_disp, target_hwnd)
        if isinstance(init_el, tuple) and len(init_el) == 4:
            init_table, init_win_title, init_win_hwnd, init_ctx = init_el
        elif isinstance(init_el, tuple) and len(init_el) == 3:
            init_table, init_win_title, init_win_hwnd = init_el
            init_ctx = None
        else:
            init_table, init_win_title, init_win_hwnd, init_ctx = init_el, "", 0, None

        # --- Fast Text-Only Decomposition (~0.4s) with Live Screen Context ---
        if complex_mode:
            if on_state:
                on_state("thinking", "Planning steps…")
            scr_sum = init_ctx.format_compact() if init_ctx is not None else (f"Window: {init_win_title}" if init_win_title else "")
            plan = await self._decompose_task(
                client=client,
                model=model,
                task_text=task_text,
                language=language,
                screen_summary=scr_sum,
                recent_context=recent_context,
            )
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
            if turn == 1:
                # Reuse the fresh Turn 1 capture we just took (saves ~350ms!)
                frame, jpeg, disp, cur_sig = init_frame, init_jpeg, init_disp, init_sig
                table, win_title, win_hwnd, screen_ctx = init_table, init_win_title, init_win_hwnd, init_ctx
            else:
                frame, jpeg, disp, cur_sig = await asyncio.to_thread(
                    self._grabber.grab_with_sig, vision_edge, 65, target_hwnd
                )
                el_res = await get_elements(frame, disp, target_hwnd)
                if isinstance(el_res, tuple) and len(el_res) == 4:
                    table, win_title, win_hwnd, screen_ctx = el_res
                elif isinstance(el_res, tuple) and len(el_res) == 3:
                    table, win_title, win_hwnd = el_res
                    screen_ctx = None
                else:
                    table, win_title, win_hwnd, screen_ctx = el_res, "", 0, None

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
                    if isinstance(el_res, tuple) and len(el_res) == 4:
                        table, win_title, win_hwnd, screen_ctx = el_res
                    elif isinstance(el_res, tuple) and len(el_res) == 3:
                        table, win_title, win_hwnd = el_res

            # --- Visual Change Verification (in live mode) ---
            use_vision_this_turn = guide or (turn == 1 and bool(_RETRY_COMPLAINT_RE.search(task_text)))
            if turn > 1 and prev_sig is not None and live and last_turn_keys:
                diff = _sig_diff(prev_sig, cur_sig)
                same_window = (win_title == prev_win_title)
                if diff < 1.2 and same_window:
                    stuck_count += 1
                    if stuck_count == 1:
                        use_vision_this_turn = True
                        stuck_hint = (
                            "HINT: Your previous action had NO visible effect on screen. "
                            "Inspect the screenshot and try a DIFFERENT button/coordinate/shortcut (e.g. YouTube f/k/l, win+up), or tell the user honestly what blocked you."
                        )
                    else:
                        _trace("=== END stuck_stop ===")
                        return "incomplete", "I tried twice but the screen didn't respond — tell me what to adjust."
                else:
                    stuck_count = 0

            open_wins = await asyncio.to_thread(list_open_windows, 6) if complex_mode else []

            def _build_ctx(ui_limit: int, include_turn: bool = False) -> str:
                parts: list[str] = [f"Now: {datetime.now().strftime('%Y-%m-%d %H:%M (%A)')}"]
                if language not in ("", "en"):
                    parts.append(lang_hint)
                if screen_ctx is not None:
                    sc_txt = screen_ctx.format_compact()
                    if sc_txt:
                        parts.append(sc_txt)
                elif win_title:
                    parts.append(f"Window: {win_title[:90]}")
                if open_wins:
                    parts.append("Open windows: " + ", ".join(t[:32] for _h, t in open_wins))
                if recent_context:
                    parts.append("Recent conversation:\n" + "\n".join(recent_context[-2:]))
                if recent_activity:
                    parts.append("Recent screen activity: " + " -> ".join(recent_activity[-4:]))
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
                    parts.append(f"Turn {turn}/{turn_limit}. Start with `think:`, then emit ONE next command (or `done \"ok\"` if finished).")
                else:
                    parts.append("Start with `think:`, then emit ONE next command (or `say`+`done` if conversational / finished).")
                return "\n".join(parts)

            outcome: dict[str, Any] | None = None

            # --- STAGE 1: Ultra-Fast Text-Only UIA Pass (~0.4-1.2s, ZERO vision encoding!) ---
            if not use_vision_this_turn and table is not None and len(table) > 0:
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=UIA_SYSTEM_PROMPT,
                    user_prompt=_build_ctx(ui_limit=48),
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
                    on_thought=on_thought,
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
                    on_thought=on_thought,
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

            if outcome.get("saw_done") or guide or outcome.get("saw_say_only"):
                _trace(f"=== END done summary={last_summary!r} ===")
                return "done", last_summary or "Done"

            # Simple 1-step open/search commands are ALREADY complete after Turn 1 (ONLY if they succeeded without error!)
            if (
                not complex_mode
                and turn == 1
                and not outcome.get("had_error")
                and turn_cmds
                and turn_cmds[0].startswith(("open ", "youtube_search ", "web_search "))
            ):
                summary_done = last_summary or f"Done: {turn_cmds[0]}"
                _trace(f"=== END simple_done summary={summary_done!r} ===")
                return "done", summary_done

            if dup_blocked and not turn_cmds:
                dup_block_streak += 1
                if dup_block_streak >= 2:
                    _trace(f"=== END dup_block_stop blocked={dup_blocked!r} ===")
                    return ("done", last_summary) if last_summary else ("incomplete", "I got stuck repeating the same step — please try rephrasing.")
                stuck_hint = (
                    f"BLOCKED DUPLICATE: `{dup_blocked[0]}` was ALREADY executed earlier! "
                    "Do NOT emit it again — emit ONLY the NEXT unfinished command, or `done \"summary\"` if finished."
                )
            elif not turn_cmds:
                _trace("=== END no_cmd ===")
                return ("done", last_summary) if last_summary else ("incomplete", "I couldn't figure out the next click on this screen.")
            else:
                dup_block_streak = 0
                stuck_hint = ""
                last_turn_keys = set(outcome.get("turn_keys") or set())

            await asyncio.sleep(0.35 if live else 0.08)

        _trace(f"=== END turn_limit summary={last_summary!r} ===")
        return "done", last_summary or "Completed"
