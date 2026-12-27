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
from .uia_bridge import (
    bg_scroll_point,
    close_all_browser_tabs,
    close_window_or_tab,
    focus_window_by_name,
    list_open_windows,
    snapshot_elements,
)
from .win_helpers import (
    copy_to_clipboard,
    focus_hwnd,
    get_foreground_hwnd,
    open_target,
    open_url_in_chrome,
    resolve_youtube_first_video,
)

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


def _language_hint(_code: str = "en") -> str:
    return ""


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


_TEACH_INTENT_RE = re.compile(
    r"^(?:(?:please|can\s+you|could\s+you|would\s+you)\s+)*"
    r"(?:show\s+me\s+(?:where|how\s+to)|where\s+is\s+(?:the|my)|point\s+(?:out|to|at)\b|"
    r"highlight\s+(?:the|where)\b|circle\s+(?:the|where)\b|teach\s+me\s+(?:how|where)\b|guide\s+me\s+to\b)",
    re.I,
)


def is_teach_request(task_text: str) -> bool:
    """Detect natural Teach/Show-Me requests ('show me where X is', 'highlight the Save button')."""
    return bool(_TEACH_INTENT_RE.search((task_text or "").strip()))


_HIGH_STAKES_SEND_RE = re.compile(
    r"\b(?:send(?:\s+(?:message|email|mail|now|reply))?|post(?:\s+(?:now|comment|reply))?|publish|reply\s+all)\b",
    re.I,
)
_HIGH_STAKES_PAY_RE = re.compile(
    r"\b(?:buy\s+now|place\s+(?:your\s+)?order|complete\s+purchase|pay\s+now|checkout|"
    r"confirm\s+(?:order|payment|purchase)|submit\s+(?:order|payment|application|form))\b",
    re.I,
)
_HIGH_STAKES_DEL_RE = re.compile(
    r"\b(?:delete\s+permanently|permanently\s+delete|empty\s+recycle|delete\s+account|"
    r"erase\s+all|remove\s+permanently|delete\s+forever|delete\s+all)\b",
    re.I,
)
_MAIL_CHAT_WIN_RE = re.compile(r"\b(?:outlook|gmail|mail|whatsapp|discord|teams|slack|telegram|messages)\b", re.I)


def detect_high_stakes_action(cmd: Command, el_name: str = "", window_title: str = "") -> str | None:
    """Return a plain-English risk reason if `cmd` is high-stakes (send/buy/submit/permanent delete), else None."""
    v = cmd.verb
    a = cmd.args or {}
    el_low = (el_name or "").strip().lower()
    win_low = (window_title or "").strip().lower()

    if v == "el_press" and el_low:
        if _HIGH_STAKES_DEL_RE.search(el_low):
            return f'Permanently deleting via "{el_name[:40]}"'
        if _HIGH_STAKES_PAY_RE.search(el_low):
            return f'Submitting purchase or form via "{el_name[:40]}"'
        if _HIGH_STAKES_SEND_RE.search(el_low) and (_MAIL_CHAT_WIN_RE.search(win_low) or "send" in el_low):
            return f'Sending email or message via "{el_name[:40]}"'

    if v == "press":
        keys = "+".join(str(k).lower() for k in (a.get("keys") or []))
        if keys in ("shift+delete", "shift+del"):
            return "Permanently deleting selected file(s) (Shift+Delete)"
        if keys in ("ctrl+return", "ctrl+enter") and _MAIL_CHAT_WIN_RE.search(win_low):
            return f'Sending message/email in "{window_title[:36]}" (Ctrl+Enter)'

    return None


# --- Task Complexity Detector ---
_SEQ_RE = re.compile(
    r"\b(?:and\s+then|after\s+that|then|next\s+step|finally|followed\s+by|once\s+it|when\s+it|before\s+you)\b",
    re.I,
)
_ACTION_VERB_RE = re.compile(
    r"\b(?:open|launch|start|go\s+to|navigate|search|find|look\s+for|look\s+up|watch|browse|pick|"
    r"click|press|select|play|pause|type|write|draft|save|copy|paste|download|upload|close|switch|"
    r"scroll|compare|summarize|create|make|send|reply|fill|rename|delete|move|check|turn\s+on|turn\s+off|"
    r"enable|disable|export|have|put|add|keep|schedule|set|change|listen)\b",
    re.I,
)
_COMPLEX_KEYWORD_RE = re.compile(
    r"\b(?:compare|summarize|research|step\s+by\s+step|workflow|multi[- ]step|and\s+save|"
    r"and\s+send|and\s+play|and\s+open|and\s+click|and\s+search|and\s+look\s+for|and\s+find|"
    r"and\s+watch|and\s+type|and\s+write|and\s+copy|and\s+summarize|and\s+tell\s+me|"
    r"and\s+(?:have|put|keep|add|show|set)\b|"
    r"(?:two|three|multiple|both|separate|different)\s+tabs?|"
    r"(?:play|watch|listen\s+to|put\s+on)\b.+\b(?:on\s+youtube|youtube|video|song|music|episode)|"
    r"(?:add|schedule)\s+(?:a|an|the|my)\b|"
    r"write\s+a\b|draft\s+a\b|fill\s+out|set\s+up|change\s+(?:the\s+)?settings?|settings?\s+(?:of|in|for)|"
    r"make\s+(?:the\s+)?default|set\s+.+\s+as\s+default|default\s+search\s+engine|configure)\b",
    re.I,
)


def is_complex_task(task_text: str) -> bool:
    """Return True when a request requires multi-step planning instead of a single 1-shot shortcut."""
    t = (task_text or "").strip()
    if not t:
        return False
    if _SEQ_RE.search(t) or _COMPLEX_KEYWORD_RE.search(t):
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


_POST_OPEN_INTENT_RE = re.compile(
    r"\b(?:play|watch|listen|put\s+on|tabs?|two|both|separate|different|add|schedule|create|make|"
    r"write|draft|budget|spreadsheet|excel|word\s+doc|change|set|default|settings?\s+of|click|close)\b",
    re.I,
)


def _is_pure_launch_or_search(task_text: str, first_cmd: str) -> bool:
    """Strict opt-in gate for Turn-1 `simple_done`: NEVER short-circuit playback, multi-tab, or post-open tasks."""
    t = (task_text or "").strip()
    cmd_low = (first_cmd or "").strip().lower()
    if cmd_low.startswith("youtube_play "):
        return True
    if cmd_low.startswith(("youtube_search ", "web_search ")):
        # Only stop after search if the user actually wanted to search/look up — NOT play/watch/start a video!
        if re.search(r"\b(?:play|watch|listen|start|put\s+on|song|music|episode)\b", t, re.I):
            return False
        return bool(re.search(r"\b(?:search|look\s+(?:up|for)|find)\b", t, re.I))
    if cmd_low.startswith("open "):
        if _POST_OPEN_INTENT_RE.search(t) or re.search(r"\band\b", t, re.I):
            return False
        return True
    return False


# --- Prompts (constant prefixes -> 100% Ollama KV-cache hits!) ---

DECOMPOSER_SYSTEM_PROMPT = """Break a Windows task into 2 to 4 short numbered steps (1. ..., 2. ...). No markdown or prose.
Rules:
- Read Current Screen Context (Window, URL/File, Open tabs, Visible text) FIRST to understand what the user is looking at!
- For Chrome settings, ALWAYS make Step 1: `Open chrome://settings/search` (for search engine) or `Open chrome://settings` (NEVER "Click three-dot menu").
- For Windows settings, make Step 1: `Open ms-settings:<page>`.
- For playing a specific song/video on YouTube, use `youtube_play "<query>"` directly in Step 1.
- For creating rich Word documents, Excel spreadsheets, or Calendar events, use `gemini_doc`, `gemini_excel`, `gemini_write`, or `add_calendar` directly in Step 1 (NEVER open Word/Excel manually!).
- For searching YouTube or Google, write "Search YouTube for <query>" or "Search Google for <query>" in 1 step.
- Only include steps the user actually asked for."""

UIA_SYSTEM_PROMPT = """You are FreeDive — a sharp, witty, confident Windows AI co-pilot (like JARVIS + Skydive). Always read Screen Context (Window, Current URL/File, Open tabs, Visible on screen, UI) first.
Always start with ONE concise `think:` line (max 14 words), then emit 1 command on its own line (no trailing `(ok)` or chained commands on one line). No markdown.

Commands:
think: what's on screen + what user wants (max 14 words)
press #N              (click UI element #N — NO extra words after #N)
type #N "text"        (type into page field #N; NEVER type YouTube searches into Chrome's address bar!)
type "text"           (type into currently focused editor/field)
press KEY             (return, tab, escape, space, k, f, m, c, l, j, left, right, up, down, volumeup, volumedown, mute, win+up, win+down, ctrl+t, ctrl+w, ctrl+l, ctrl+s, ctrl+a, ctrl+c, ctrl+v, alt+left, alt+right, f5, alt+f4)
repeat N press KEY    (repeat key N times, max 25 — e.g. `repeat 12 press l` skips +2 min on YouTube)
open "AppFileOrURL"   (launches ANY Windows app, file, folder, https:// URL, chrome://settings/search, or ms-settings:sound)
youtube_play "q"      (finds and directly plays the top YouTube video for "q" in Chrome in 1 step!)
youtube_search "q"    (opens YouTube search results for "q" in Chrome)
web_search "q"        (opens Google search results for "q" in Chrome)
scroll_find "text"    (scroll down until "text" appears)
focus "WindowOrTab"   (switches to an open browser tab OR app window)
close "AppOrTab"      (cleanly closes a matching app window or browser tab)
close_all_tabs        (closes all Google Chrome windows/tabs cleanly)
run_ps "command"      (safe PowerShell to read files/paths, inspect disk/system, create folders; output returns next turn; NEVER use for audio volume — use `press volumeup`/`volumedown`/`mute`!)
ask_gemini "prompt"   (asks Google Gemini for smarter answers/research and speaks the reply)
gemini_write "prompt" (asks Google Gemini to write rich text and pastes it into active editor)
gemini_doc "Title" "prompt"    (Gemini writes a formatted Word .docx on Desktop and opens it)
gemini_excel "Title" "prompt"  (Gemini builds an Excel .xlsx with formulas on Desktop and opens it)
create_doc "Title" "Body with \\n paragraphs"
create_excel "Title" "Item,Amount | Rent,1200 | Food,400 | Total,=SUM(B2:B3)"
add_calendar "Title" "YYYY-MM-DD HH:MM" 60
scroll 500 500 0 360  (X Y DX DY: center=500 500; DY>0 down, DY<0 up)
wait 1000
note "fact"
say "reply"
need_vision           (use when you must SEE pixels: video thumbnails, PDF pages, images, unlabelled icons)
done "brief feedback" (emit ONLY after goal is completed!)

Rules:
- Put EACH command on its own line (NEVER write `type "x" press return` on one line, and NEVER emit bare `press` or bare `scroll` without arguments!).
- For playing a song/video on YouTube, prefer `youtube_play "query"`!
- For Chrome search engine settings, use `open "chrome://settings/search"`. For Windows sound/display settings, use `open "ms-settings:sound"` / `open "ms-settings:display"`.
- NEVER use `gemini_write` on YouTube or web pages unless the user is inside an active text editor (Notepad, Word, Docs, email compose)! To summarize or answer a question, use `ask_gemini` or `say`.
- For canvas/board games (like Chess), NEVER type algebraic moves like `type "Qe2"` — emit `need_vision` and click the piece square then the destination square!
- Before acting, check `Open tabs:` and `Already completed:`. If every requested tab/page/app is ALREADY open or completed, emit `done "..."` immediately — NEVER call `focus` just to verify already-open tabs.
- If the user is just chatting/asking a question, reply ONLY with `say "..."` then `done "ok"`. Do NOT click or type.
- NEVER repeat anything in `Already completed`. Move to the next unfinished step or emit `done "..."`."""

VISION_ADDENDUM = (
    "SCREENSHOT ATTACHED (0-1000 grid: 0,0 top-left, 1000,1000 bottom-right). "
    "You may also emit `click X Y`, `double X Y`, `rightclick X Y` on visible targets (thumbnails, icons, buttons). "
    "Click the exact visual center of the target."
)

_TEACH_UIA_PROMPT = """You are FreeDive in TEACH / ANNOTATE mode (Skydive visual co-pilot). NEVER click, type, or modify anything — ONLY draw visual annotations pointing out targets on screen!
Always start with ONE concise `think:` line, then emit 1–2 annotation commands bound to UIA element `#N` (or `need_vision` if the target is not listed in UI), plus a short `say "..."` explanation and `done "ok"`.

Annotation Commands (UIA-exact bounding boxes):
think: what target on screen to highlight
highlight #N "short label"   (draws a crisp highlight box around element #N with a label!)
circle #N "short label"      (draws a glowing circle around element #N!)
arrow #N "short label"       (draws an arrow pointing directly at element #N!)
show_note #N "helpful tip"   (pins a dismissible floating note card next to element #N!)
clear_annotations            (clears all on-screen annotations and note cards)
need_vision                  (escalate to screenshot if the target isn't in the UI list)
say "brief explanation"
done "ok"

Rules:
- NEVER emit click, press, type, or open in Teach mode.
- Prefer `highlight #N "label"` or `arrow #N "label"` + `show_note #N "tip"` for exact UIA alignment!"""

_GUIDE_SYSTEM_PROMPT = """You are FreeDive in TEACH / ANNOTATE mode on a 0-1000 screenshot grid (0,0 top-left, 1000,1000 bottom-right). NEVER click, type, or press anything.
Emit 1-2 annotation commands + a short `say "..."` + `done "ok"`:
point X Y "label"
circle X Y R "label"
arrow X1 Y1 X2 Y2 "label"
highlight X Y W H "label"
show_note X Y "helpful note"
clear_annotations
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
        # Deduplicate using original 0-1000 grid coords when available so scaling never hides duplicates!
        src = getattr(cmd, "source", "") or cmd.raw
        m_src = re.match(r"^(?:click|double|rightclick)\s+(\d+)\s+(\d+)", src, re.I)
        if m_src:
            bx = int(m_src.group(1)) // 25
            by = int(m_src.group(2)) // 25
        else:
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


def _normalize_quotes(s: str) -> str:
    return (
        (s or "")
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )


def _strip_status_echo(line: str) -> str:
    """Strip echoed history status tags like `press #1 (ok)` or `(done)`."""
    return re.sub(r"\s*\((?:ok|done|err:[^)]*)\)\s*$", "", line, flags=re.I).strip()


def _split_inline_commands(raw_line: str) -> list[str]:
    """Split accidental single-line chained commands like `type \"youtube.com\" press return` or `press #1 \"Win\" alt+f4`."""
    line = _strip_status_echo(_normalize_quotes(raw_line.strip().strip("`").lstrip("-*• ").strip()))
    if not line:
        return []
    low = line.lower()
    if low.startswith(("think:", "thought:", "reasoning:", "say ", "done ", "note ", "run_ps ", "ask_gemini ", "gemini_write ", "gemini_doc ", "gemini_excel ", "create_doc ", "create_excel ", "add_calendar ")):
        return [line]
    # 1. `type [#N] "text" press return|enter|<key>` -> split cleanly into two commands!
    m_tc = re.match(
        r'^(type(?:\s+#\d+)?\s+(?:"[^"]*"|\'[^\']*\'))\s+(press\s+\S+|(?:ctrl|alt|shift|win)\+[a-z0-9]+|return|enter|wait\s+\d+)$',
        line,
        re.I,
    )
    if m_tc:
        second = m_tc.group(2).strip()
        if not second.lower().startswith(("press ", "wait ")):
            second = f"press {second}"
        return [m_tc.group(1).strip(), second]
    # 2. `press|click|focus #N "optional label" <trailing press/combo>` -> split cleanly!
    m_ec = re.match(
        r'^(press|click|focus)\s+(#\d+)(?:\s+(?:"[^"]*"|\'[^\']*\'))?\s+(press\s+\S+|(?:ctrl|alt|shift|win)\+[a-z0-9]+|return|enter|wait\s+\d+)$',
        line,
        re.I,
    )
    if m_ec:
        second = m_ec.group(3).strip()
        if not second.lower().startswith(("press ", "wait ")):
            second = f"press {second}"
        return [f"{m_ec.group(1).lower()} {m_ec.group(2)}", second]
    return [line]


def _extract_quoted_args(rest: str) -> list[str]:
    """Extract matched-quote strings so apostrophes inside double quotes (e.g. \"AI's Future\") never break parsing."""
    args: list[str] = []
    for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'', rest):
        args.append(m.group(1) if m.group(1) is not None else (m.group(2) or ""))
    return args


def _parse_meta_directive(raw: str) -> tuple[str, Any] | None:
    line = _strip_status_echo(_normalize_quotes(raw.strip().strip("`").lstrip("-*• ").strip()))
    if not line:
        return None
    low = line.lower()
    if low.startswith(("think:", "thought:", "reasoning:")):
        return ("think", line.split(":", 1)[1].strip()[:180])
    if low in ("step_done", "step done", "next_step", "next step"):
        return ("step_done", None)
    if low in ("close_all_tabs", "close all tabs"):
        return ("close_all_tabs", "chrome")
    if low in ("clear_annotations", "clear annotations", "clear_ink", "clear ink"):
        return ("clear_annotations", None)
    # UIA-bound Skydive teaching annotations: `highlight #N "label"`, `circle #N "label"`, `arrow #N "label"`, `show_note #N "text"`
    m_ui_ann = re.match(r"^(highlight|circle|arrow|show_note)\s+#(\d+)(?:\s+(.+))?$", line, re.I)
    if m_ui_ann:
        ann_verb = m_ui_ann.group(1).lower()
        el_id = int(m_ui_ann.group(2))
        qa = _extract_quoted_args(m_ui_ann.group(3) or "")
        lbl = qa[0].strip() if qa else (m_ui_ann.group(3) or "").strip().strip("\"'")
        return (f"ui_{ann_verb}", (el_id, lbl[:220]))
    # Coordinate-based `show_note X Y "text"` (0-1000 grid)
    m_xy_note = re.match(r"^show_note\s+(\d+)[,\s]+(\d+)\s+(.+)$", line, re.I)
    if m_xy_note:
        qa = _extract_quoted_args(m_xy_note.group(3))
        txt = qa[0].strip() if qa else m_xy_note.group(3).strip().strip("\"'")
        if txt:
            return ("xy_show_note", (int(m_xy_note.group(1)), int(m_xy_note.group(2)), txt[:220]))
    m_note = re.match(r'^note\s+(.+)$', line, re.I)
    if m_note:
        qa = _extract_quoted_args(m_note.group(1))
        if qa:
            return ("note", qa[0].strip()[:160])
    m_focus = re.match(r'^focus\s+(.+?)(?:\s+(?:tab|window|app))?$', line, re.I)
    if m_focus:
        qa = _extract_quoted_args(m_focus.group(1))
        if qa:
            return ("focus", qa[0].strip()[:80])
    m_close = re.match(r'^close\s+(.+?)(?:\s+(?:tab|window|app))?$', line, re.I)
    if m_close:
        qa = _extract_quoted_args(m_close.group(1))
        if qa:
            return ("close", qa[0].strip()[:80])
    m_yp = re.match(r'^youtube_play\s+(.+)$', line, re.I)
    if m_yp:
        qa = _extract_quoted_args(m_yp.group(1))
        if qa:
            return ("youtube_play", qa[0].strip()[:120])
    m_yt = re.match(r'^youtube_search\s+(.+)$', line, re.I)
    if m_yt:
        qa = _extract_quoted_args(m_yt.group(1))
        if qa:
            return ("youtube_search", qa[0].strip()[:120])
    m_ws = re.match(r'^web_search\s+(.+)$', line, re.I)
    if m_ws:
        qa = _extract_quoted_args(m_ws.group(1))
        if qa:
            return ("web_search", qa[0].strip()[:120])
    m_sf = re.match(r'^scroll_find\s+(.+)$', line, re.I)
    if m_sf:
        qa = _extract_quoted_args(m_sf.group(1))
        if qa:
            return ("scroll_find", qa[0].strip()[:80])
    m_rep = re.match(r"^repeat\s+(\d{1,2})\s+(.+)$", line, re.I)
    if m_rep:
        cnt = max(1, min(25, int(m_rep.group(1))))
        return ("repeat", (cnt, m_rep.group(2).strip()))
    m_ps = re.match(r'^run_ps\s+(.+)$', line, re.I)
    if m_ps:
        qa = _extract_quoted_args(m_ps.group(1))
        if qa:
            return ("run_ps", qa[0].strip()[:300])
    m_ag = re.match(r'^ask_gemini\s+(.+)$', line, re.I)
    if m_ag:
        qa = _extract_quoted_args(m_ag.group(1))
        if qa:
            return ("ask_gemini", qa[0].strip())
    m_gw = re.match(r'^gemini_write\s+(.+)$', line, re.I)
    if m_gw:
        qa = _extract_quoted_args(m_gw.group(1))
        if qa:
            return ("gemini_write", qa[0].strip())
    m_gd = re.match(r'^gemini_doc\s+(.+)$', line, re.I)
    if m_gd:
        qa = _extract_quoted_args(m_gd.group(1))
        if qa:
            t_val = qa[0].strip()
            p_val = (qa[1] if len(qa) >= 2 and qa[1].strip() else t_val).strip()
            return ("gemini_doc", (t_val[:60], p_val))
    m_gx = re.match(r'^gemini_excel\s+(.+)$', line, re.I)
    if m_gx:
        qa = _extract_quoted_args(m_gx.group(1))
        if qa:
            t_val = qa[0].strip()
            p_val = (qa[1] if len(qa) >= 2 and qa[1].strip() else t_val).strip()
            return ("gemini_excel", (t_val[:60], p_val))
    m_doc = re.match(r'^create_doc\s+(.+)$', line, re.I)
    if m_doc:
        qa = _extract_quoted_args(m_doc.group(1))
        if qa:
            return ("create_doc", (qa[0].strip(), (qa[1] if len(qa) >= 2 else "").strip()))
    m_xls = re.match(r'^create_excel\s+(.+)$', line, re.I)
    if m_xls:
        qa = _extract_quoted_args(m_xls.group(1))
        if qa:
            return ("create_excel", (qa[0].strip(), (qa[1] if len(qa) >= 2 else "").strip()))
    m_cal = re.match(r'^add_calendar\s+(.+)$', line, re.I)
    if m_cal:
        rest_cal = m_cal.group(1)
        qa = _extract_quoted_args(rest_cal)
        if len(qa) >= 2:
            m_dur = re.search(r'(?:["\'])\s+(\d{1,3})(?:\s|$)', rest_cal)
            mins = int(m_dur.group(1)) if m_dur else 60
            details = qa[2].strip() if len(qa) >= 3 else ""
            return ("add_calendar", (qa[0].strip(), qa[1].strip(), mins, details))
    m_wait = re.match(r"^(?:wait|sleep)\s+(\d+)(?:\s*ms)?$", line, re.I)
    if m_wait:
        ms = max(100, min(4000, int(m_wait.group(1))))
        return ("wait", ms)
    return None


def _normalize_line(
    raw: str, frame_w: int, frame_h: int, table: ElementTable | None, *, last_verb: str = ""
) -> Command | None:
    line = _strip_status_echo(_normalize_quotes(raw.strip().strip("`").lstrip("-*• ").strip()))
    if not line:
        return None

    # 0. Native Windows/Chrome URI schemes & drive paths in `open "..."`
    # Bypass freefall.open_links.link_error(), which refuses non-http(s)/mailto schemes!
    m_open_uri = re.match(r'^open\s+(?:"([^"]+)"|\'([^\']+)\')$', line, re.I)
    if m_open_uri:
        target_uri = (m_open_uri.group(1) or m_open_uri.group(2) or "").strip()
        tl = target_uri.lower()
        if (
            tl.startswith((
                "chrome://", "edge://", "ms-settings:", "ms-phone:", "ms-clock:",
                "ms-screenclip:", "ms-windows-store:", "tel:", "spotify:", "discord:", "steam:", "whatsapp:",
            ))
            or re.match(r"^[a-z]:[\\/]", tl)
        ):
            return Command("open", {"text": target_uri}, f'open "{target_uri}"', 0)

    # 0b. Navigation shorthand aliases (`back`, `forward`, `refresh`, `new_tab`, `close_tab`)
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

    # 1. Strip ANY trailing label or commentary after `press #25 "Home"` or `click #30 link "Human Benchmark" to navigate...`
    # (Real inline chained commands like `press #5 "..." press return` were already split by `_split_inline_commands`!)
    m_el_lbl = re.match(r"^(press|click|focus)\s+(#\d+)\s+\S.*$", line, re.I)
    if m_el_lbl:
        line = f"{m_el_lbl.group(1).lower()} {m_el_lbl.group(2)}"

    # 1b. Fix literal placeholder `press KEY up 500` -> `press up`
    line = re.sub(r"^press\s+key\s+", "press ", line, flags=re.I)
    m_press_num_tail = re.match(r"^press\s+([a-z0-9_+]+)\s+\d{2,5}$", line, re.I)
    if m_press_num_tail:
        line = f"press {m_press_num_tail.group(1).lower()}"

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

    orig_grid_line = line
    parts = line.split()
    verb = parts[0].lower()
    if verb in ("click", "double", "move", "point") and len(parts) >= 3:
        gx, gy = _parse_int_tok(parts[1]), _parse_int_tok(parts[2])
        if gx is not None and gy is not None:
            px = max(0, min(frame_w - 1, round(gx * frame_w / 1000)))
            py = max(0, min(frame_h - 1, round(gy * frame_h / 1000)))
            rest = " ".join(parts[3:])
            line = f"{verb} {px} {py}" + (f" {rest}" if rest else "")
    elif verb == "scroll" and len(parts) >= 5:
        gx, gy = _parse_int_tok(parts[1]), _parse_int_tok(parts[2])
        dx = _parse_int_tok(parts[3])
        dy = _parse_int_tok(parts[4])
        if gx is not None and gy is not None and dx is not None and dy is not None:
            # Handle malformed negative coords like `scroll -500 0 0 360` -> center of frame, scroll up!
            if gx < 0 or gy < 0 or gx > 1000 or gy > 1000:
                if gx < 0 and dy > 0:
                    dy = -abs(dy)
                px, py = frame_w // 2, frame_h // 2
            else:
                px = max(0, min(frame_w - 1, round(gx * frame_w / 1000)))
                py = max(0, min(frame_h - 1, round(gy * frame_h / 1000)))
            line = f"scroll {px} {py} {dx} {dy}"
    elif verb == "circle" and len(parts) >= 4:
        gx, gy, gr = _parse_int_tok(parts[1]), _parse_int_tok(parts[2]), _parse_int_tok(parts[3])
        if gx is not None and gy is not None and gr is not None:
            px = max(0, min(frame_w - 1, round(gx * frame_w / 1000)))
            py = max(0, min(frame_h - 1, round(gy * frame_h / 1000)))
            pr = max(12, round(gr * min(frame_w, frame_h) / 1000))
            line = f"circle {px} {py} {pr}"
    elif verb in ("arrow", "highlight") and len(parts) >= 5:
        n1, n2, n3, n4 = (_parse_int_tok(parts[i]) for i in (1, 2, 3, 4))
        if None not in (n1, n2, n3, n4):
            x1 = max(0, min(frame_w - 1, round(n1 * frame_w / 1000)))
            y1 = max(0, min(frame_h - 1, round(n2 * frame_h / 1000)))
            x2 = max(1, min(frame_w - 1, round(n3 * frame_w / 1000)))
            y2 = max(1, min(frame_h - 1, round(n4 * frame_h / 1000)))
            line = f"{verb} {x1} {y1} {x2} {y2}"
    elif verb == "press" and len(parts) == 2 and parts[1].lower() == "enter":
        line = "press return"

    parsed = parse_line(line, width=frame_w, height=frame_h, elements=table)
    if isinstance(parsed, Command):
        if orig_grid_line != line:
            try:
                parsed.source = orig_grid_line
            except Exception:
                pass
        return parsed
    # Chromium/WhatsApp Web ARIA buttons often report IsEnabled=False even when clickable;
    # if `press #N` / `click #N` was rejected only because `enabled=False`, still allow clicking #N!
    m_el_fb = re.match(r"^(?:press|click)\s+#(\d+)$", line, re.I)
    if m_el_fb and table is not None:
        el_id = int(m_el_fb.group(1))
        el_entry = table.elements.get(el_id)
        if isinstance(el_entry, dict):
            return Command("el_press", {"el": el_id, "element": el_entry, "table": table.table}, f"press #{el_id}", 0)
    if parsed is not None and hasattr(parsed, "reason"):
        _trace(f"parse_rejected line={line!r} reason={getattr(parsed, 'reason', '')!r}")
    return None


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
            "options": {"temperature": 0.0, "num_predict": 95, "num_ctx": 3072},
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
        on_confirm_high_stakes: Callable[[str, str], Any] | None = None,
        high_stakes_guard: bool = True,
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
                "num_predict": 240 if b64_img is None else 120,
                "num_ctx": 3072,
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
                if kind == "youtube_play":
                    if acted:
                        return True
                    q = str(val).strip()
                    ypkey = f"youtube_play:{q.lower()}"
                    if ypkey in seen_task_keys:
                        duplicate_blocked.append(f'youtube_play "{q}"')
                        return False
                    t_yp = time.perf_counter()
                    if live:
                        watch_url = await asyncio.to_thread(resolve_youtube_first_video, q)
                        await asyncio.to_thread(open_url_in_chrome, watch_url)
                        new_fg = await _wait_for_opened_window(cur_target_hwnd, "YouTube", timeout_s=2.0)
                        if new_fg:
                            retarget_hwnd = new_fg
                    acted = True
                    last_verb = "open"
                    last_summary = f'Playing "{q}" on YouTube.'
                    turn_cmds.append(f'youtube_play "{q}"')
                    seen_task_keys.add(ypkey)
                    turn_keys.add(ypkey)
                    history.append(f'Turn {turn}: youtube_play "{q}" (ok)')
                    if on_step:
                        on_step(f'Playing "{q[:30]}" on YouTube' + ("" if live else " (dry-run)"), "done", time.perf_counter() - t_yp)
                    return True
                if kind == "close":
                    if acted:
                        return True
                    ckey = f"close:{str(val).lower()}"
                    if ckey in seen_task_keys:
                        duplicate_blocked.append(f'close "{val}"')
                        return False
                    t_cl = time.perf_counter()
                    if live:
                        ok_cl, msg_cl = await asyncio.to_thread(close_window_or_tab, str(val))
                    else:
                        ok_cl, msg_cl = True, f'Would close "{val}" (dry-run)'
                    if ok_cl:
                        acted = True
                        last_verb = "close"
                        last_summary = msg_cl
                        turn_cmds.append(f'close "{val}"')
                        seen_task_keys.add(ckey)
                        turn_keys.add(ckey)
                        history.append(f'Turn {turn}: close "{val}" (ok)')
                        if on_step:
                            on_step(msg_cl[:44], "done", time.perf_counter() - t_cl)
                        return True
                    history.append(f'Turn {turn}: close "{val}" (err: {msg_cl})')
                    last_had_error = True
                    return False
                if kind == "close_all_tabs":
                    if acted:
                        return True
                    t_ca = time.perf_counter()
                    if live:
                        ok_ca, msg_ca = await asyncio.to_thread(close_all_browser_tabs, str(val))
                    else:
                        ok_ca, msg_ca = True, "Would close all Chrome tabs (dry-run)"
                    acted = True
                    last_verb = "close"
                    last_summary = msg_ca
                    turn_cmds.append("close_all_tabs")
                    history.append(f"Turn {turn}: close_all_tabs ({'ok' if ok_ca else 'err: ' + msg_ca})")
                    if on_step:
                        on_step(msg_ca[:44], "done" if ok_ca else "error", time.perf_counter() - t_ca)
                    return True
                if kind == "focus":
                    if acted:
                        return True
                    fkey = f"focus:{str(val).lower()}"
                    if fkey in last_turn_keys or fkey in seen_task_keys:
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
                        seen_task_keys.add(fkey)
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
                            executor.on_draw("show_card", {"title": "Gemini Answer", "text": g_reply[:1400]})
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
                            cur_title_low = _hwnd_title(cur_target_hwnd).lower() if cur_target_hwnd else ""
                            if "youtube" in cur_title_low:
                                # Never paste text onto YouTube — show a clean Skydive+ Floating Card + speak instead!
                                executor.on_draw("show_card", {"title": "Gemini Summary", "text": g_reply[:1400]})
                                executor.on_say(g_reply[:380])
                                last_summary = g_reply[:420]
                                if on_step:
                                    on_step("Displayed Gemini summary card", "done", time.perf_counter() - t_g)
                            else:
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
                if kind == "clear_annotations":
                    executor.on_draw("clear", {})
                    turn_cmds.append("clear_annotations")
                    if on_step:
                        on_step("Cleared screen annotations", "done", 0.0)
                    return False
                if kind in ("ui_highlight", "ui_circle", "ui_arrow", "ui_show_note"):
                    el_id, lbl = val
                    uia_map = getattr(executor, "uia_elements", {}) or {}
                    info = uia_map.get(el_id)
                    if info is not None:
                        cx, cy = info.center
                        disp_lbl = lbl or info.name[:32]
                        executor.on_fly(cx, cy, disp_lbl[:28])
                        if kind == "ui_highlight":
                            executor.on_draw(
                                "highlight",
                                {
                                    "x": float(info.screen_x),
                                    "y": float(info.screen_y),
                                    "w": float(info.screen_w),
                                    "h": float(info.screen_h),
                                    "label": disp_lbl,
                                },
                            )
                        elif kind == "ui_circle":
                            rad = max(22.0, min(90.0, max(info.screen_w, info.screen_h) * 0.55))
                            executor.on_draw("circle", {"x": cx, "y": cy, "r": rad, "label": disp_lbl})
                        elif kind == "ui_arrow":
                            executor.on_draw(
                                "arrow",
                                {"x1": cx - 110.0, "y1": max(20.0, cy - 85.0), "x2": cx, "y2": cy, "label": disp_lbl},
                            )
                        elif kind == "ui_show_note":
                            executor.on_draw("note", {"x": cx, "y": cy, "text": disp_lbl})
                        acted = True
                        turn_cmds.append(f'{kind[3:]} #{el_id} "{disp_lbl[:24]}"')
                        history.append(f'Turn {turn}: {kind[3:]} #{el_id} "{disp_lbl[:24]}" (ok)')
                        if on_step:
                            on_step(f'Annotated "{disp_lbl[:32]}"', "done", 0.05)
                    return False
                if kind == "xy_show_note":
                    gx, gy, txt = val
                    sx, sy = executor._map_xy(round(gx * frame.width / 1000), round(gy * frame.height / 1000), frame)
                    executor.on_fly(sx, sy, "Note")
                    executor.on_draw("note", {"x": sx, "y": sy, "text": txt})
                    acted = True
                    turn_cmds.append(f'show_note "{txt[:24]}"')
                    if on_step:
                        on_step(f'Pinned note: "{txt[:30]}"', "done", 0.05)
                    return False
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

            # Never allow blind coordinate clicks in text-only Stage 1 (prevents double-scaled phantom clicks!)
            if b64_img is None and cmd.verb in ("click", "double", "move"):
                need_vision = True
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

            # High-Stakes Action Safeguard (pause & confirm before sending, buying, submitting, or permanent delete!)
            if high_stakes_guard and live and on_confirm_high_stakes is not None:
                uia_map = getattr(executor, "uia_elements", {}) or {}
                el_info_hs = uia_map.get(cmd.args.get("el")) if cmd.verb == "el_press" else None
                el_nm_hs = getattr(el_info_hs, "name", "") if el_info_hs is not None else ""
                risk_reason = detect_high_stakes_action(cmd, el_nm_hs, _hwnd_title(cur_target_hwnd))
                if risk_reason:
                    approved = await on_confirm_high_stakes(
                        f'{cmd.verb}: "{el_nm_hs or cmd.raw}"',
                        risk_reason,
                    )
                    if not approved:
                        blocked_reason = f"Cancelled high-stakes action ({risk_reason})"
                        return True

            v = await gate.check(cmd, frame)
            v = await gate.finalize(cmd, v)
            if v.action == "deny":
                blocked_reason = v.reason
                return True

            res = await executor.execute(cmd, frame)
            last_had_error = bool(res.error)
            hist_cmd = getattr(cmd, "source", "") or cmd.raw
            turn_cmds.append(cmd.raw)
            history.append(f"Turn {turn}: {hist_cmd} ({'err: ' + res.error if res.error else 'ok'})")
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
                        for sub_line in _split_inline_commands(line):
                            if await _handle_line(sub_line):
                                stop_now = True
                                break
                        if stop_now:
                            break
                    if stop_now or need_vision or saw_done or blocked_reason or ev.get("done"):
                        break
            finally:
                await lines_iter.aclose()

        if not need_vision and not saw_done and not blocked_reason and buf.strip() and not killswitch.stopped:
            if not (acted and last_verb in ("open", "focus")):
                for sub_line in _split_inline_commands(buf):
                    if await _handle_line(sub_line):
                        break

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
        pull_steering: Callable[[], list[str]] | None = None,
        on_confirm_high_stakes: Callable[[str, str], Any] | None = None,
        high_stakes_guard: bool = True,
    ) -> tuple[str, str]:
        """Run an adaptive human-aware loop: 1-step fast lane, Teach/Annotate mode, or steerable Plan-and-Execute."""
        client = await self._http()
        complex_mode = (not guide) and is_complex_task(task_text)
        turn_limit = max_turns if max_turns is not None else (12 if complex_mode else 6)
        vision_edge = min(max_edge, 384)
        live = bool(getattr(executor, "live", True))

        if _is_own_window(target_hwnd):
            target_hwnd = 0

        _trace(f"=== START model={model} lang=en guide={guide} complex={complex_mode} live={live} task={task_text!r} ===")

        history: list[str] = []
        notes: list[str] = []
        plan: list[str] = []
        steering_updates: list[str] = []
        seen_task_keys: set[str] = set()
        last_turn_keys: set[str] = set()
        last_summary = ""
        prev_sig: bytes | None = None
        prev_ui_fp: tuple | None = None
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

        # --- Chunked/Streamed Intent Dispatch: skip blocking decomposer on short unambiguous tasks (<=14 words) ---
        if complex_mode and len(task_text.split()) > 14:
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

            # Pull any mid-task user steering updates ("No, the other file") without restarting!
            if pull_steering is not None:
                fresh_steers = pull_steering()
                if fresh_steers:
                    for st_msg in fresh_steers:
                        steering_updates.append(st_msg)
                        _trace(f"steer={st_msg!r}")
                    # Reset stuck/duplicate streaks so the agent immediately adapts to the new steering!
                    stuck_count = 0
                    dup_block_streak = 0
                    stuck_hint = ""
                    last_turn_keys.clear()
                    if on_state:
                        on_state("working", f'Adjusting: "{fresh_steers[-1][:24]}"')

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

            # Compute lightweight UIA state fingerprint so uniform-color pages whose text/inputs changed
            # (e.g. dialogs, forms, web apps) never falsely trigger stuck_count + slow vision escalation!
            cur_ui_fp = (
                getattr(screen_ctx, "url", "") if screen_ctx is not None else "",
                tuple((getattr(screen_ctx, "visible_text", None) or [])[:8]) if screen_ctx is not None else (),
                tuple(
                    (str(el.get("role") or ""), str(el.get("title") or "")[:36])
                    for el in list(table.elements.values())[:20]
                )
                if table is not None
                else (),
            )

            # --- Visual + UIA Change Verification (in live mode) ---
            # In Teach/Guide mode, try Stage 1 UIA-bound annotations FIRST when UI elements exist (~0.8s, DPI-exact!)
            use_vision_this_turn = (
                (guide and (table is None or len(table) == 0))
                or (turn == 1 and bool(_RETRY_COMPLAINT_RE.search(task_text)))
            )
            non_visual_last = bool(last_turn_keys) and all(
                k.startswith(("focus:", "press:ctrl+a", "press:ctrl+c")) for k in last_turn_keys
            )
            if turn > 1 and prev_sig is not None and live and last_turn_keys and not non_visual_last:
                diff = _sig_diff(prev_sig, cur_sig)
                same_window = (win_title == prev_win_title)
                same_uia = (prev_ui_fp is not None and cur_ui_fp == prev_ui_fp)
                if diff < 1.2 and same_window and same_uia:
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

            def _build_ctx(ui_limit: int, include_turn: bool = False, vision_mode: bool = False) -> str:
                parts: list[str] = []
                if screen_ctx is not None:
                    sc_txt = screen_ctx.format_compact()
                    if sc_txt:
                        parts.append(sc_txt)
                elif win_title:
                    parts.append(f"Window: {win_title[:90]}")
                if open_wins:
                    parts.append("Open windows: " + ", ".join(t[:32] for _h, t in open_wins))
                if recent_context:
                    parts.append("Prior turn reference ONLY (never re-run or close prior items):\n" + "\n".join(recent_context[-2:]))
                if recent_activity:
                    parts.append("Recent screen activity: " + " -> ".join(recent_activity[-4:]))
                parts.append(f"Task: {task_text}")
                if steering_updates:
                    parts.append(
                        "LIVE USER STEERING UPDATE (adjust your remaining steps immediately — do NOT restart from scratch!):\n- "
                        + "\n- ".join(steering_updates[-4:])
                    )
                if plan:
                    parts.append("Plan: " + " -> ".join(f"{i + 1}. {s}" for i, s in enumerate(plan)))
                if history:
                    parts.append("Already completed (DO NOT REPEAT):\n- " + "\n- ".join(history[-8:]))
                if notes:
                    parts.append("Memory: " + " | ".join(notes[-5:]))
                if table is not None and len(table) > 0:
                    parts.append("UI:\n" + _compact_ui_lines(table, limit=ui_limit))
                elif not guide:
                    parts.append("UI: (none — use open/focus/youtube_play/shortcuts/say or emit need_vision)")
                if vision_mode and not guide:
                    parts.append(VISION_ADDENDUM)
                if stuck_hint:
                    parts.append(stuck_hint)
                # Keep dynamic timestamp near the end so the prompt prefix stays KV-cached!
                parts.append(f"Now: {datetime.now().strftime('%Y-%m-%d %H:%M (%A)')}")
                if include_turn:
                    parts.append(f"Turn {turn}/{turn_limit}. Start with `think:`, then emit ONE next command (or `done \"ok\"` if finished).")
                else:
                    parts.append("Start with `think:`, then emit ONE next command (or `say`+`done` if conversational / finished).")
                return "\n".join(parts)

            outcome: dict[str, Any] | None = None

            # --- STAGE 1: Ultra-Fast Text-Only UIA Pass (~0.4-1.2s, ZERO vision encoding — UIA-bound Teach OR Do!) ---
            if not use_vision_this_turn:
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=_TEACH_UIA_PROMPT if guide else UIA_SYSTEM_PROMPT,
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
                    on_confirm_high_stakes=on_confirm_high_stakes,
                    high_stakes_guard=high_stakes_guard,
                )
                if outcome.get("stopped"):
                    return "stopped", "Stopped"
                if outcome.get("error"):
                    return "error", outcome["error"]
                if outcome.get("blocked_reason"):
                    return "stopped", f"Blocked: {outcome['blocked_reason']}"

                if outcome.get("need_vision"):
                    outcome = None

            # --- STAGE 2: Fast Streaming Vision Pass (shares UIA_SYSTEM_PROMPT prefix for Ollama KV-cache reuse!) ---
            if outcome is None:
                sys_prompt = _GUIDE_SYSTEM_PROMPT if guide else UIA_SYSTEM_PROMPT
                b64_img = base64.b64encode(jpeg).decode("ascii")
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=sys_prompt,
                    user_prompt=_build_ctx(ui_limit=18, include_turn=True, vision_mode=True),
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
                    on_confirm_high_stakes=on_confirm_high_stakes,
                    high_stakes_guard=high_stakes_guard,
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
            prev_ui_fp = cur_ui_fp
            prev_win_title = win_title

            if outcome.get("saw_done") or guide or outcome.get("saw_say_only"):
                _trace(f"=== END done summary={last_summary!r} ===")
                return "done", last_summary or "Done"

            # Strict opt-in Turn-1 completion: ONLY for pure single-destination opens/searches/youtube_play!
            if (
                not complex_mode
                and turn == 1
                and not outcome.get("had_error")
                and turn_cmds
                and _is_pure_launch_or_search(task_text, turn_cmds[0])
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

            # Lightweight live perceptual screen-diff polling (0.4ms diff every 70ms up to 350ms):
            # advances IMMEDIATELY as soon as the click changes the screen (zero blind waiting!).
            if live:
                poll_deadline = time.monotonic() + 0.35
                while time.monotonic() < poll_deadline:
                    if killswitch.stopped:
                        break
                    if pull_steering is not None:
                        # If steering arrived, stop waiting and let next turn pick it up immediately
                        await asyncio.sleep(0.05)
                    else:
                        await asyncio.sleep(0.07)
                    try:
                        _, _, _, probe_sig = await asyncio.to_thread(
                            self._grabber.grab_with_sig, 160, 40, target_hwnd
                        )
                        if _sig_diff(cur_sig, probe_sig) >= 1.2:
                            break
                    except Exception:
                        break
            else:
                await asyncio.sleep(0.05)

        _trace(f"=== END turn_limit summary={last_summary!r} ===")
        return "done", last_summary or "Completed"
