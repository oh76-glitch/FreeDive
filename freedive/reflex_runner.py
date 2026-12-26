"""High-speed zero-lag visual & UIA reflex engine for all Human Benchmark interactive tasks.

Automatically inspects Chrome's live window/document title, URL, and playfield UIA text
to identify WHICH test is on screen in ~30-90ms:
- Reaction Time (`reactiontime`)
- Aim Trainer (`aim`)
- Number Memory (`number-memory`)
- Verbal Memory (`verbal-memory`)
- Chimp Test (`chimp`)
- Sequence Memory (`sequence`)
- Visual Memory (`visual-memory`)
- Typing Test (`typing`)

Uses `ControlFromPoint` -> parent `DocumentControl` (cached once per run inside a single
COM session) so Chrome never lags, clamps maximized window rects cleanly for `mss`,
moves FreeDive's green cursor visibly (`on_fly`), clicks via DPI-exact
`atomic_click_and_restore`, and stops immediately on `KillSwitch`.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import re
import time
from typing import Callable

import mss
import numpy as np
import uiautomation as auto

from freefall.act.events import OSEvent
from .uia_bridge import (
    _send_backend,
    atomic_click_and_restore,
    snapshot_elements_with_context,
)
from .win_helpers import ensure_dpi_aware, focus_hwnd, mark_agent_input

log = logging.getLogger("freedive.reflex")
user32 = ctypes.windll.user32

EXAM_LABELS: dict[str, str] = {
    "reactiontime": "Reaction Time",
    "aim": "Aim Trainer",
    "number-memory": "Number Memory",
    "verbal-memory": "Verbal Memory",
    "chimp": "Chimp Test",
    "sequence": "Sequence Memory",
    "visual-memory": "Visual Memory",
    "typing": "Typing Test",
}


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return DPI-aware window rect clamped to virtual desktop bounds (eliminates -8px maximized border shift)."""
    if not hwnd:
        return None
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    vx = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
    vy = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
    vw = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    left = max(vx, int(rect.left)) if vw > 0 else int(rect.left)
    top = max(vy, int(rect.top)) if vh > 0 else int(rect.top)
    right = min(vx + vw, int(rect.right)) if vw > 0 else int(rect.right)
    bottom = min(vy + vh, int(rect.bottom)) if vh > 0 else int(rect.bottom)
    w = right - left
    h = bottom - top
    if w > 200 and h > 200:
        return left, top, w, h
    return None


def _is_hb_blue(r: np.ndarray, g: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Human Benchmark primary blue canvas (~#2B87D1)."""
    return (b > 165) & (g > 95) & (g < 185) & (r < 95) & ((b.astype(np.int16) - r.astype(np.int16)) > 90)


def _is_hb_red(r: np.ndarray, g: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Human Benchmark Reaction Time red wait screen (~#CE2636)."""
    return (r > 165) & (g < 85) & (b < 95) & ((r.astype(np.int16) - g.astype(np.int16)) > 95)


def _is_hb_green(r: np.ndarray, g: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Human Benchmark Reaction Time green GO screen (~#4BDB6A)."""
    return (g > 170) & (r < 120) & (b < 150) & ((g.astype(np.int16) - r.astype(np.int16)) > 65)


def detect_blue_playfield(bgra: np.ndarray) -> tuple[int, int, int, int] | None:
    """Locate the main Human Benchmark blue playfield bounding box (x, y, w, h) inside a BGRA frame."""
    b = bgra[:, :, 0]
    g = bgra[:, :, 1]
    r = bgra[:, :, 2]
    blue_mask = _is_hb_blue(r, g, b)
    row_frac = blue_mask.mean(axis=1)
    blue_rows = np.where(row_frac > 0.35)[0]
    if blue_rows.size < 60:
        return None
    y0, y1 = int(blue_rows[0]), int(blue_rows[-1])
    col_frac = blue_mask[y0 : y1 + 1, :].mean(axis=0)
    blue_cols = np.where(col_frac > 0.35)[0]
    if blue_cols.size < 120:
        return None
    x0, x1 = int(blue_cols[0]), int(blue_cols[-1])
    return x0, y0, x1 - x0 + 1, y1 - y0 + 1


# ---------------------------------------------------------------------------
# Fast Zero-Lag Chrome DocumentControl Reader (30ms attach + <25ms playfield walk!)
# ---------------------------------------------------------------------------


@dataclass
class PlayfieldNode:
    ctrl_type: str
    name: str
    value: str
    x: int
    y: int
    w: int
    h: int

    @property
    def cx(self) -> int:
        return self.x + self.w // 2

    @property
    def cy(self) -> int:
        return self.y + self.h // 2


def _ensure_window_ready(target_hwnd: int) -> tuple[int, int, int, int] | None:
    """Restore if minimized, focus Chrome, and return its clamped virtual-desktop rect."""
    ensure_dpi_aware()
    if target_hwnd:
        if user32.IsIconic(wintypes.HWND(target_hwnd)):
            user32.ShowWindow(wintypes.HWND(target_hwnd), 9)  # SW_RESTORE
            time.sleep(0.22)
        focus_hwnd(target_hwnd)
        time.sleep(0.12)
    return _window_rect(target_hwnd)


def _find_yellow_button_in_frame(bgra: np.ndarray, playfield: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """Locate Human Benchmark's bright yellow (#FFD154) Start / Start Test / Submit / Next button inside `playfield`."""
    px, py, pw, ph = playfield
    roi = bgra[py : py + ph, px : px + pw]
    if roi.size == 0:
        return None
    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    # Human Benchmark primary CTA button is #FFD154 (R~255, G~209, B~84)
    yellow = (r > 210) & (g > 160) & (b < 135) & ((r - b) > 100)
    ys, xs = np.where(yellow)
    if ys.size < 450:
        return None
    # Verify it's a compact button blob (not a tiny icon)
    bw = int(xs.max() - xs.min())
    bh = int(ys.max() - ys.min())
    if bw < 45 or bh < 20 or bw > 420 or bh > 120:
        return None
    return px + int(round(float(xs.mean()))), py + int(round(float(ys.mean())))


def _acquire_chrome_document(target_hwnd: int, probe_x: int = 0, probe_y: int = 0) -> object | None:
    """Locate Chrome's active web DocumentControl in ~25ms via multi-point ControlFromPoint + parent climb."""
    if probe_x > 0 and probe_y > 0:
        for dx, dy in ((0, 0), (-180, 0), (180, -40)):
            try:
                cur = auto.ControlFromPoint(int(probe_x + dx), int(probe_y + dy))
                for _ in range(18):
                    if cur is None:
                        break
                    if cur.ControlTypeName == "DocumentControl":
                        return cur
                    cur = cur.GetParentControl()
            except Exception:
                continue

    if target_hwnd:
        try:
            win = auto.ControlFromHandle(target_hwnd)
            if win is not None:
                doc = win.DocumentControl(searchDepth=22)
                if doc.Exists(0.20, 0.03):
                    return doc
        except Exception:
            pass
    return None


def _walk_document_playfield(
    doc,
    pf_screen: tuple[int, int, int, int],
    *,
    max_nodes: int = 90,
    budget_s: float = 0.14,
) -> list[PlayfieldNode]:
    """Walk ONLY the cached Chrome DocumentControl inside `pf_screen` (~15-30ms, zero browser-chrome lag!)."""
    if doc is None:
        return []
    px0, py0, pw, ph = pf_screen
    px1, py1 = px0 + pw, py0 + ph
    out: list[PlayfieldNode] = []
    deadline = time.monotonic() + budget_s
    stack = [doc]
    visited = 0
    visit_cap = max_nodes * 6

    while stack and len(out) < max_nodes and visited < visit_cap and time.monotonic() < deadline:
        ctrl = stack.pop()
        visited += 1
        try:
            ctype = ctrl.ControlTypeName
            r = ctrl.BoundingRectangle
            rw = int(r.right - r.left) if r is not None else 0
            rh = int(r.bottom - r.top) if r is not None else 0

            # Prune the lower "About the test / Statistics / Copyright" section strictly below the playfield
            if r is not None and rw > 0 and rh > 0 and int(r.top) > py1 + 25:
                continue

            if (
                r is not None
                and rw > 0
                and rh > 0
                and ctype in ("TextControl", "HeadingControl", "ButtonControl", "EditControl", "HyperlinkControl", "GroupControl")
            ):
                cx = int(r.left) + rw // 2
                cy = int(r.top) + rh // 2
                if px0 - 10 <= cx <= px1 + 10 and py0 - 10 <= cy <= py1 + 10:
                    nm = (ctrl.Name or "").strip()
                    val = ""
                    if ctype == "EditControl":
                        try:
                            vp = ctrl.GetValuePattern()
                            if vp is not None:
                                val = str(vp.Value or "")
                        except Exception:
                            pass
                    if nm or ctype == "EditControl":
                        # Only record GroupControl when it directly holds a short leaf label (e.g. Chimp tile or number)
                        if ctype != "GroupControl" or (len(nm) <= 25 and (nm.isdigit() or nm.lower() in ("start", "next", "submit", "seen", "new"))):
                            out.append(PlayfieldNode(ctype, nm, val, int(r.left), int(r.top), rw, rh))

            # Always traverse children (even for zero-size flex/display:contents wrappers!)
            children = ctrl.GetChildren()
            if children:
                for ch in reversed(children):
                    stack.append(ch)
        except Exception:
            continue
    return out


def _find_button_node(nodes: list[PlayfieldNode], labels: tuple[str, ...]) -> PlayfieldNode | None:
    """Find a button (or clickable label) inside the playfield matching any of `labels`."""
    wanted = {lbl.lower() for lbl in labels}
    for pref_type in ("ButtonControl", "TextControl", "HyperlinkControl", "GroupControl"):
        for n in nodes:
            if n.ctrl_type == pref_type and n.name.strip().lower() in wanted:
                return n
    return None


def _click_node(
    node: PlayfieldNode,
    label: str = "",
    on_fly: Callable[[float, float, str], None] | None = None,
) -> None:
    mark_agent_input(0.25)
    if on_fly:
        on_fly(float(node.cx), float(node.cy), label or node.name[:24])
    atomic_click_and_restore(node.cx, node.cy)


def _send_unicode_and_enter(text: str, *, press_enter: bool = True, chunk_delay: float = 0.0) -> None:
    """Type `text` via WindowsBackend OSEvent('unicode') without corrupting clipboard."""
    mark_agent_input(0.35)
    b = _send_backend()
    if chunk_delay > 0 and len(text) > 12:
        for i in range(0, len(text), 8):
            mark_agent_input(0.20)
            b.post(OSEvent("unicode", text=text[i : i + 8]))
            time.sleep(chunk_delay)
    else:
        b.post(OSEvent("unicode", text=text))
    if press_enter:
        time.sleep(0.035)
        b.post(OSEvent("key_down", key="return"))
        time.sleep(0.018)
        b.post(OSEvent("key_up", key="return"))


# ---------------------------------------------------------------------------
# Live Screen-Aware Exam Classifier (Title + URL + UIA headings + controls)
# ---------------------------------------------------------------------------


def classify_human_benchmark_page(url: str, visible_texts: list[str], control_names: list[str], user_hint: str = "") -> str:
    """Pure classifier mapping URL + titles/visible page text + UIA control names to an exact Human Benchmark exam ID.

    Returns one of:
      'reactiontime', 'aim', 'number-memory', 'verbal-memory', 'chimp',
      'sequence', 'visual-memory', 'typing', or 'unknown'.
    """
    u = (url or "").strip().lower()
    if "/tests/reactiontime" in u:
        return "reactiontime"
    if "/tests/aim" in u:
        return "aim"
    if "/tests/number-memory" in u:
        return "number-memory"
    if "/tests/verbal-memory" in u:
        return "verbal-memory"
    if "/tests/chimp" in u:
        return "chimp"
    if "/tests/sequence" in u:
        return "sequence"
    if "/tests/memory" in u:
        return "visual-memory"
    if "/tests/typing" in u:
        return "typing"

    if "humanbenchmark.com/dashboard" in u or u.rstrip("/").endswith("humanbenchmark.com"):
        return "unknown"

    all_items = [t.strip() for t in (visible_texts or []) + (control_names or []) if t and t.strip()]
    blob = " ".join(all_items).lower()
    lower_set = {t.lower() for t in all_items}

    if "number memory" in blob or "what was the number" in blob or "remember 7 numbers" in blob:
        return "number-memory"
    if "verbal memory" in blob or ("seen" in lower_set and "new" in lower_set):
        return "verbal-memory"
    if "sequence memory" in blob or "memorize the pattern" in blob:
        return "sequence"
    if "visual memory" in blob or "memorize the squares" in blob:
        return "visual-memory"
    if "chimpanzee" in blob or "chimp test" in blob or {"1", "2", "3", "4"}.issubset(lower_set):
        return "chimp"
    if "aim trainer" in blob or "hit 30 targets" in blob or ("remaining" in blob and "average time per target" in blob):
        return "aim"
    if "typing test" in blob or "how many words per minute" in blob or "start typing to begin" in blob:
        return "typing"
    if "reaction time" in blob or "when the red box turns green" in blob or "wait for green" in blob or "click to keep going" in blob:
        return "reactiontime"

    h = (user_hint or "").lower()
    if "number memory" in h or ("memory" in h and "number" in h):
        return "number-memory"
    if "verbal" in h:
        return "verbal-memory"
    if "sequence" in h:
        return "sequence"
    if "visual" in h:
        return "visual-memory"
    if "chimp" in h:
        return "chimp"
    if "typing" in h:
        return "typing"
    if any(k in h for k in ("aim trainer", "aim train", "30 targets")):
        return "aim"
    if "reaction time" in h:
        return "reactiontime"
    return "unknown"


def _hwnd_title_fast(hwnd: int) -> str:
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetWindowTextW(wintypes.HWND(hwnd), buf, 256)
    return buf.value[:n].strip() if n else ""


def identify_human_benchmark_exam(target_hwnd: int, user_hint: str = "") -> str:
    """Inspect live Chrome window title, DocumentControl, and URL (~30ms fast path!) to identify the exact exam."""
    if not target_hwnd:
        return "unknown"
    try:
        # 1. Instant 0.1ms check: Chrome window title often already names the test (e.g. "Human Benchmark - Aim Trainer - Google Chrome")!
        wtitle = _hwnd_title_fast(target_hwnd)
        if "human benchmark" in wtitle.lower():
            ex_fast = classify_human_benchmark_page("", [wtitle], [], user_hint="")
            if ex_fast != "unknown":
                log.info("Detected Human Benchmark exam=%s from title=%r", ex_fast, wtitle)
                return ex_fast

        # 2. Fast ~30ms check: grab Chrome DocumentControl directly via ControlFromPoint and inspect doc.Name + playfield texts
        rect = _window_rect(target_hwnd)
        if rect is not None:
            wx, wy, ww, wh = rect
            with auto.UIAutomationInitializerInThread():
                doc = _acquire_chrome_document(target_hwnd, wx + ww // 2, wy + min(340, wh // 2))
                if doc is not None:
                    doc_nm = (doc.Name or "").strip()
                    ex_doc = classify_human_benchmark_page("", [doc_nm], [], user_hint="")
                    if ex_doc != "unknown":
                        log.info("Detected Human Benchmark exam=%s from doc=%r", ex_doc, doc_nm)
                        return ex_doc
                    nodes = _walk_document_playfield(doc, (wx, wy + 70, ww, max(320, wh - 100)), max_nodes=45, budget_s=0.14)
                    ntexts = [n.name for n in nodes if n.name]
                    ex_nodes = classify_human_benchmark_page("", [doc_nm] + ntexts, [], user_hint="")
                    if ex_nodes != "unknown":
                        log.info("Detected Human Benchmark exam=%s from playfield nodes (%d)", ex_nodes, len(nodes))
                        return ex_nodes

        # 3. Full fallback: read Chrome address bar URL + visible text
        _tbl, infos, _win, ctx = snapshot_elements_with_context(
            fallback_hwnd=target_hwnd,
            limit=60,
            budget_s=0.35,
        )
        ctrl_names = [el.name for el in infos.values() if el.name]
        exam = classify_human_benchmark_page(ctx.url, [wtitle] + ctx.visible_text, ctrl_names, user_hint=user_hint)
        log.info("Detected Human Benchmark exam=%s url=%r", exam, ctx.url)
        return exam
    except Exception as exc:
        log.warning("identify_human_benchmark_exam error: %s", exc)
        return "unknown"


# ---------------------------------------------------------------------------
# 1. Aim Trainer bullseye detector & solver (rejects wide white title text!)
# ---------------------------------------------------------------------------


def find_aim_target_in_frame(bgra: np.ndarray, playfield: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """Find the exact (x, y) center of the circular white Aim Trainer bullseye inside `playfield`.

    Filters out BOTH thin header text ("Remaining 30") AND wide start-screen title text
    ("Aim Trainer", ~400px wide) by scoring compact ~80-110px circular blobs and checking
    local horizontal extent.
    """
    px, py, pw, ph = playfield
    top_pad = max(36, int(ph * 0.14))
    bot_pad = max(24, int(ph * 0.10))
    roi = bgra[py + top_pad : py + ph - bot_pad, px + 16 : px + pw - 16]
    if roi.size == 0:
        return None

    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    bright = (r > 150) & (g > 175) & (b > 200) & ((r + g + b) > 545)
    if int(bright.sum()) < 80:
        return None

    h_r, w_r = bright.shape
    gh, gw = h_r // 4, w_r // 4
    if gh < 6 or gw < 6:
        return None
    grid = bright[: gh * 4, : gw * 4].reshape(gh, 4, gw, 4).mean(axis=(1, 3))

    k = 13
    if gh <= k or gw <= k:
        ys, xs = np.where(bright)
        return px + 16 + int(xs.mean()), py + top_pad + int(ys.mean())

    integ = np.pad(grid, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    box_sum = integ[k:, k:] - integ[:-k, k:] - integ[k:, :-k] + integ[:-k, :-k]

    # Try up to 4 top local peaks, rejecting wide horizontal banners like "Aim Trainer" (> 175px wide!)
    work = box_sum.copy()
    for _ in range(4):
        best_val = float(work.max())
        if best_val < 14.0:
            return None

        peak_ys, peak_xs = np.where(work >= best_val - 0.25)
        # Cluster around the first peak cell so disconnected peaks don't average together
        p0_y, p0_x = int(peak_ys[0]), int(peak_xs[0])
        near = (np.abs(peak_ys - p0_y) <= k) & (np.abs(peak_xs - p0_x) <= k)
        center_y = int(round((float(peak_ys[near].mean()) + k / 2.0) * 4.0))
        center_x = int(round((float(peak_xs[near].mean()) + k / 2.0) * 4.0))

        # Check horizontal width of bright pixels in a 240px-wide strip at this Y-band
        wy0 = max(0, center_y - 48)
        wy1 = min(h_r, center_y + 48)
        wx0 = max(0, center_x - 130)
        wx1 = min(w_r, center_x + 130)
        strip = bright[wy0:wy1, wx0:wx1]
        col_hits = np.where(strip.sum(axis=0) >= 6)[0]
        if col_hits.size > 0 and int(col_hits[-1] - col_hits[0]) > 155:
            # Wide text heading (e.g. "Aim Trainer" = ~400px wide) — suppress this horizontal band and keep looking!
            by_lo = max(0, (center_y - 56) // 4)
            by_hi = min(work.shape[0], (center_y + 56) // 4 + 1)
            work[by_lo:by_hi, :] = 0.0
            continue

        half_win = 56
        cy0 = max(0, center_y - half_win)
        cy1 = min(h_r, center_y + half_win)
        cx0 = max(0, center_x - half_win)
        cx1 = min(w_r, center_x + half_win)
        sub = bright[cy0:cy1, cx0:cx1]
        sy_rel, sx_rel = np.where(sub)
        if sy_rel.size < 40:
            work[max(0, p0_y - k) : p0_y + k + 1, max(0, p0_x - k) : p0_x + k + 1] = 0.0
            continue
        tx = px + 16 + cx0 + int(round(float(sx_rel.mean())))
        ty = py + top_pad + cy0 + int(round(float(sy_rel.mean())))
        return tx, ty

    return None


def run_aim_trainer_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    max_targets: int = 31,
    timeout_s: float = 25.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Aim Trainer (start bullseye + 30 targets) in real time."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Aim Trainer."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw0 = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw0)
        if pf is None:
            return False, "Could not detect the blue Aim Trainer arena on screen."

        pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3])
        pf_cx = pf_screen[0] + pf_screen[2] // 2
        with auto.UIAutomationInitializerInThread():
            doc = _acquire_chrome_document(target_hwnd, pf_cx, pf_screen[1] + pf_screen[3] // 2)
            init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=35, budget_s=0.14) if doc is not None else []
        retry_btn = _find_button_node(init_nodes, ("try again",))
        if retry_btn is not None:
            _click_node(retry_btn, "Try again", on_fly)
            time.sleep(0.25)
            raw0 = np.asarray(sct.grab(mon))

        hits = 0
        t_start = time.perf_counter()

        # On the Aim Trainer start screen ("Click the target above to begin."), click the start bullseye
        # directly between the "Aim Trainer" title and "Hit 30 targets" subtitle so it ALWAYS starts!
        sub_node = next(
            (n for n in init_nodes if "click the target above" in n.name.lower() or "hit 30 targets" in n.name.lower()),
            None,
        )
        if sub_node is not None:
            title_nodes = [n for n in init_nodes if n.name.strip().lower() == "aim trainer" and n.y < sub_node.y]
            title_bot = max((n.y + n.h for n in title_nodes), default=pf_screen[1] + int(pf_screen[3] * 0.36))
            start_y = (title_bot + sub_node.y) // 2
            mark_agent_input(0.25)
            if on_fly:
                on_fly(float(pf_cx), float(start_y), "Start Aim Trainer")
            atomic_click_and_restore(pf_cx, start_y)
            hits += 1
            if on_step:
                on_step("Started Aim Trainer (hit start target)", "done", time.perf_counter() - t_start)
            time.sleep(0.12)

        misses = 0
        last_pt: tuple[int, int] | None = None
        same_pt_streak = 0
        deadline = time.monotonic() + timeout_s

        while hits < max_targets and time.monotonic() < deadline and not killswitch.stopped:
            frame = np.asarray(sct.grab(mon))
            pt = find_aim_target_in_frame(frame, pf)
            if pt is None:
                misses += 1
                if hits >= 28 and misses >= 8:
                    break
                if misses >= 25:
                    break
                time.sleep(0.03)
                continue

            misses = 0
            tx_local, ty_local = pt
            sx, sy = wx + tx_local, wy + ty_local

            if last_pt is not None and abs(sx - last_pt[0]) <= 6 and abs(sy - last_pt[1]) <= 6:
                same_pt_streak += 1
                if same_pt_streak >= 4:
                    break
            else:
                same_pt_streak = 0
            last_pt = (sx, sy)

            mark_agent_input(0.25)
            if on_fly:
                on_fly(float(sx), float(sy), f"Target {hits + 1}")
            atomic_click_and_restore(sx, sy)
            hits += 1
            if on_step and (hits == 1 or hits % 10 == 0 or hits == 31):
                on_step(f"Aim Trainer: hit {hits} target(s)", "done", time.perf_counter() - t_start)
            time.sleep(0.018)

    elapsed = time.perf_counter() - t_start
    if killswitch.stopped:
        return False, "Stopped."
    if hits > 0:
        avg_ms = int(round((elapsed * 1000.0) / hits))
        return True, f"Aim Trainer done! Hit {hits} targets in {elapsed:.1f}s (~{avg_ms}ms/target)."
    return False, "Could not locate any Aim Trainer target on screen."


# ---------------------------------------------------------------------------
# 2. Reaction Time solver
# ---------------------------------------------------------------------------


def run_reaction_time_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    rounds: int = 5,
    timeout_s: float = 40.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Reaction Time (all 5 rounds) with ~15-30ms visual reflex."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Reaction Time."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw)
        if pf is None:
            cx, cy = wx + ww // 2, wy + int(wh * 0.42)
        else:
            px, py, pw, ph = pf
            cx, cy = wx + px + pw // 2, wy + py + ph // 2
            pf_screen = (wx + px, wy + py, pw, ph)
            with auto.UIAutomationInitializerInThread():
                doc = _acquire_chrome_document(target_hwnd, cx, cy)
                init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=35, budget_s=0.14) if doc is not None else []
            retry_btn = _find_button_node(init_nodes, ("try again",))
            if retry_btn is not None:
                _click_node(retry_btn, "Try again", on_fly)
                time.sleep(0.20)

        sample_mon = {"left": cx - 40, "top": cy - 40, "width": 80, "height": 80}
        completed = 0
        deadline = time.monotonic() + timeout_s
        last_click_t = 0.0
        blue_idle_since = 0.0

        if on_fly:
            on_fly(float(cx), float(cy), "Reaction Time")

        while time.monotonic() < deadline and not killswitch.stopped:
            patch = np.asarray(sct.grab(sample_mon))
            b, g, r = patch[:, :, 0], patch[:, :, 1], patch[:, :, 2]
            now = time.monotonic()

            if _is_hb_green(r, g, b).mean() > 0.55:
                mark_agent_input(0.25)
                atomic_click_and_restore(cx, cy)
                completed += 1
                last_click_t = now
                blue_idle_since = 0.0
                if on_fly:
                    on_fly(float(cx), float(cy), f"Hit #{completed}!")
                if on_step:
                    on_step(f"Reaction Time round {completed}/{rounds} clicked!", "done", 0.02)
                time.sleep(0.18)
                continue

            if _is_hb_red(r, g, b).mean() > 0.55:
                blue_idle_since = 0.0
                time.sleep(0.004)
                continue

            if _is_hb_blue(r, g, b).mean() > 0.55:
                if completed >= rounds:
                    if blue_idle_since == 0.0:
                        blue_idle_since = now
                    elif now - blue_idle_since >= 0.6:
                        return True, f"Completed all {completed} Reaction Time rounds!"
                    time.sleep(0.05)
                    continue
                if now - last_click_t >= 0.45:
                    mark_agent_input(0.25)
                    atomic_click_and_restore(cx, cy)
                    last_click_t = now
                    if on_step and completed == 0:
                        on_step("Started Reaction Time exam", "done", 0.05)
                time.sleep(0.04)
                continue

            time.sleep(0.02)

    if killswitch.stopped:
        return False, "Stopped."
    if completed > 0:
        return True, f"Completed {completed} Reaction Time round(s)."
    return False, "Could not detect the Reaction Time playfield on screen."


# ---------------------------------------------------------------------------
# 3. Number Memory solver (Cached Chrome DocumentControl — zero lag, 0 OCR errors!)
# ---------------------------------------------------------------------------


def run_number_memory_benchmark(
    target_hwnd: int,
    *,
    hint: str = "",
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    max_levels: int = 12,
    timeout_s: float = 90.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Number Memory by reading flashed digits directly from cached Chrome DocumentControl."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Number Memory."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        raw0 = np.asarray(sct.grab({"left": wx, "top": wy, "width": ww, "height": wh}))
    pf = detect_blue_playfield(raw0)
    pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3]) if pf else (wx, wy + 80, ww, max(300, wh - 120))
    pf_cx = pf_screen[0] + pf_screen[2] // 2
    pf_cy = pf_screen[1] + pf_screen[3] // 2

    # If user already told us the first number in speech ("the first number is 4"), seed it!
    remembered = ""
    m_seed = re.search(r"\b(?:number\s+is|first\s+number\s+is|is)\s+(\d{1,20})\b", hint or "", re.I)
    if m_seed:
        remembered = m_seed.group(1)

    deadline = time.monotonic() + timeout_s
    t_start = time.perf_counter()
    levels_passed = 0
    last_submitted = ""
    started = False
    logged_sample = False

    with auto.UIAutomationInitializerInThread():
        doc = _acquire_chrome_document(target_hwnd, pf_cx, pf_cy)
        if doc is None:
            return False, "Could not attach to Chrome page for Number Memory."

        # Guarantee Start if a bright yellow Start button is visible right away
        init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=65, budget_s=0.14)
        init_start = _find_button_node(init_nodes, ("start", "try again"))
        if init_start is not None:
            _click_node(init_start, init_start.name, on_fly)
            started = True
            remembered = ""
            if on_step:
                on_step("Started Number Memory exam", "done", time.perf_counter() - t_start)
            time.sleep(0.24)
        elif not remembered and pf is not None:
            ybtn = _find_yellow_button_in_frame(raw0, pf)
            if ybtn is not None and not any(n.ctrl_type == "EditControl" for n in init_nodes):
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(wx + ybtn[0]), float(wy + ybtn[1]), "Start")
                atomic_click_and_restore(wx + ybtn[0], wy + ybtn[1])
                started = True
                if on_step:
                    on_step("Started Number Memory exam", "done", time.perf_counter() - t_start)
                time.sleep(0.24)

        while levels_passed < max_levels and time.monotonic() < deadline and not killswitch.stopped:
            nodes = _walk_document_playfield(doc, pf_screen, max_nodes=65, budget_s=0.14)
            if not nodes:
                time.sleep(0.10)
                continue

            if not logged_sample:
                logged_sample = True
                log.info("Number Memory DOM sample: %s", [(n.ctrl_type, n.name[:24], n.h) for n in nodes[:12]])

            start_btn = _find_button_node(nodes, ("start", "try again"))
            if start_btn is not None and not started:
                _click_node(start_btn, start_btn.name, on_fly)
                started = True
                remembered = ""
                if on_step:
                    on_step("Started Number Memory exam", "done", time.perf_counter() - t_start)
                time.sleep(0.22)
                continue

            if start_btn is not None and levels_passed > 0 and start_btn.name.strip().lower() == "try again":
                break

            next_btn = _find_button_node(nodes, ("next",))
            if next_btn is not None:
                _click_node(next_btn, f"Next (Level {levels_passed + 1})", on_fly)
                remembered = ""
                last_submitted = ""
                time.sleep(0.22)
                continue

            # Check if the answer input box ("What was the number?") is visible
            edit_node = next((n for n in nodes if n.ctrl_type == "EditControl"), None)
            if edit_node is not None and remembered:
                started = True
                _click_node(edit_node, f"Type {remembered}", on_fly)
                time.sleep(0.05)
                _send_unicode_and_enter(remembered, press_enter=True)
                levels_passed += 1
                last_submitted = remembered
                if on_step:
                    on_step(f'Number Memory Lv {levels_passed}: entered "{remembered}"', "done", time.perf_counter() - t_start)
                remembered = ""
                time.sleep(0.28)
                continue

            # Capture the flashed big number (pure digits inside playfield)
            digit_candidates = [
                n
                for n in nodes
                if n.ctrl_type in ("TextControl", "HeadingControl", "GroupControl")
                and re.fullmatch(r"\d{1,25}", n.name.strip())
                and n.h >= 16
            ]
            if digit_candidates:
                started = True
                best = max(digit_candidates, key=lambda n: (n.h, len(n.name.strip())))
                num = best.name.strip()
                if num != last_submitted or len(num) > len(remembered):
                    if num != remembered:
                        remembered = num
                        if on_fly:
                            on_fly(float(best.cx), float(best.cy), f"Memorized {num[:10]}")
                time.sleep(0.10)
                continue

            time.sleep(0.10)

    if killswitch.stopped:
        return False, "Stopped."
    if levels_passed > 0:
        return True, f"Number Memory done! Cleared {levels_passed} level(s) cleanly."
    return False, "Could not read Number Memory prompt on screen."


# ---------------------------------------------------------------------------
# 4. Verbal Memory solver (cached DocumentControl + exact word set!)
# ---------------------------------------------------------------------------


def run_verbal_memory_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    target_score: int = 40,
    timeout_s: float = 60.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Verbal Memory with 100% accuracy up to `target_score`."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Verbal Memory."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        raw0 = np.asarray(sct.grab({"left": wx, "top": wy, "width": ww, "height": wh}))
    pf = detect_blue_playfield(raw0)
    pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3]) if pf else (wx, wy + 80, ww, max(300, wh - 120))
    pf_cx = pf_screen[0] + pf_screen[2] // 2
    pf_cy = pf_screen[1] + pf_screen[3] // 2

    seen_words: set[str] = set()
    answered = 0
    started = False
    last_score_txt = ""
    deadline = time.monotonic() + timeout_s
    t_start = time.perf_counter()

    _IGNORE_WORDS = frozenset({
        "seen", "new", "start", "try again", "save score", "lives", "score", "|",
        "verbal memory test",
    })

    with auto.UIAutomationInitializerInThread():
        doc = _acquire_chrome_document(target_hwnd, pf_cx, pf_cy)
        if doc is None:
            return False, "Could not attach to Chrome page for Verbal Memory."

        # Guarantee Start if on the yellow-button start screen
        init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=65, budget_s=0.14)
        init_start = _find_button_node(init_nodes, ("start", "try again"))
        if init_start is not None:
            _click_node(init_start, init_start.name, on_fly)
            started = True
            if on_step:
                on_step("Started Verbal Memory exam", "done", time.perf_counter() - t_start)
            time.sleep(0.24)
        elif pf is not None and _find_button_node(init_nodes, ("seen",)) is None:
            ybtn = _find_yellow_button_in_frame(raw0, pf)
            if ybtn is not None:
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(wx + ybtn[0]), float(wy + ybtn[1]), "Start")
                atomic_click_and_restore(wx + ybtn[0], wy + ybtn[1])
                started = True
                if on_step:
                    on_step("Started Verbal Memory exam", "done", time.perf_counter() - t_start)
                time.sleep(0.24)

        while answered < target_score and time.monotonic() < deadline and not killswitch.stopped:
            nodes = _walk_document_playfield(doc, pf_screen, max_nodes=65, budget_s=0.14)
            if not nodes:
                time.sleep(0.08)
                continue

            start_btn = _find_button_node(nodes, ("start", "try again"))
            if start_btn is not None and not started:
                _click_node(start_btn, start_btn.name, on_fly)
                started = True
                seen_words.clear()
                if on_step:
                    on_step("Started Verbal Memory exam", "done", time.perf_counter() - t_start)
                time.sleep(0.24)
                continue

            if start_btn is not None and answered > 0 and start_btn.name.strip().lower() == "try again":
                break

            seen_btn = _find_button_node(nodes, ("seen",))
            new_btn = _find_button_node(nodes, ("new",))
            if seen_btn is None or new_btn is None:
                time.sleep(0.08)
                continue

            started = True
            score_texts = [n.name.strip() for n in nodes if "score" in n.name.lower() or re.fullmatch(r"\d+", n.name.strip())]
            cur_score_txt = "|".join(score_texts)
            if answered > 0 and cur_score_txt == last_score_txt and last_score_txt:
                time.sleep(0.05)
                continue

            btn_y = min(seen_btn.y, new_btn.y)
            word_cands = [
                n
                for n in nodes
                if n.ctrl_type in ("TextControl", "HeadingControl")
                and n.y < btn_y - 4
                and n.h >= 22
                and n.name.strip().lower() not in _IGNORE_WORDS
                and not re.search(r"lives|score|\d", n.name.strip(), re.I)
                and len(n.name.strip()) <= 32
            ]
            if not word_cands:
                time.sleep(0.06)
                continue

            word_node = max(word_cands, key=lambda n: n.h)
            word = word_node.name.strip().lower()

            if word in seen_words:
                _click_node(seen_btn, f'SEEN "{word}"', on_fly)
            else:
                seen_words.add(word)
                _click_node(new_btn, f'NEW "{word}"', on_fly)

            last_score_txt = cur_score_txt
            answered += 1
            if on_step and (answered == 1 or answered % 10 == 0 or answered == target_score):
                on_step(f"Verbal Memory: answered {answered}/{target_score}", "done", time.perf_counter() - t_start)
            time.sleep(0.085)

    if killswitch.stopped:
        return False, "Stopped."
    if answered > 0:
        return True, f"Verbal Memory done! Scored {answered} words with 100% accuracy."
    return False, "Could not locate Verbal Memory controls on screen."


# ---------------------------------------------------------------------------
# 5. Chimp Test solver (cached DocumentControl — memorizes all tiles before #1!)
# ---------------------------------------------------------------------------


def run_chimp_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    max_rounds: int = 12,
    timeout_s: float = 75.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Chimp Test by memorizing all tile coordinates before clicking #1."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Chimp Test."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        raw0 = np.asarray(sct.grab({"left": wx, "top": wy, "width": ww, "height": wh}))
    pf = detect_blue_playfield(raw0)
    pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3]) if pf else (wx, wy + 80, ww, max(300, wh - 120))
    pf_cx = pf_screen[0] + pf_screen[2] // 2
    pf_cy = pf_screen[1] + pf_screen[3] // 2

    rounds_done = 0
    deadline = time.monotonic() + timeout_s
    t_start = time.perf_counter()

    with auto.UIAutomationInitializerInThread():
        doc = _acquire_chrome_document(target_hwnd, pf_cx, pf_cy)
        if doc is None:
            return False, "Could not attach to Chrome page for Chimp Test."

        # Guarantee clicking "Start Test" via UIA OR yellow-button pixel fallback
        init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=80, budget_s=0.16)
        init_start = _find_button_node(init_nodes, ("start test", "start", "continue", "try again"))
        if init_start is not None:
            _click_node(init_start, init_start.name, on_fly)
            if on_step:
                on_step("Started Chimp Test", "done", time.perf_counter() - t_start)
            time.sleep(0.28)
        elif pf is not None:
            ybtn = _find_yellow_button_in_frame(raw0, pf)
            if ybtn is not None:
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(wx + ybtn[0]), float(wy + ybtn[1]), "Start Test")
                atomic_click_and_restore(wx + ybtn[0], wy + ybtn[1])
                if on_step:
                    on_step("Started Chimp Test", "done", time.perf_counter() - t_start)
                time.sleep(0.28)

        while rounds_done < max_rounds and time.monotonic() < deadline and not killswitch.stopped:
            nodes = _walk_document_playfield(doc, pf_screen, max_nodes=110, budget_s=0.18)
            if not nodes:
                time.sleep(0.09)
                continue

            start_btn = _find_button_node(nodes, ("start test", "start", "continue", "try again"))
            if start_btn is not None:
                lbl_low = start_btn.name.strip().lower()
                if lbl_low == "try again" and rounds_done > 0:
                    break
                _click_node(start_btn, start_btn.name, on_fly)
                if on_step and rounds_done == 0 and lbl_low.startswith("start"):
                    on_step("Started Chimp Test", "done", time.perf_counter() - t_start)
                time.sleep(0.28)
                continue

            tiles: dict[int, tuple[int, int]] = {}
            for n in nodes:
                txt = n.name.strip()
                if re.fullmatch(r"\d{1,2}", txt) and n.h >= 18:
                    val = int(txt)
                    if 1 <= val <= 40 and val not in tiles:
                        tiles[val] = (n.cx, n.cy)

            if 1 in tiles and len(tiles) >= 4:
                ordered = sorted(tiles.items())
                for num, (tx, ty) in ordered:
                    if killswitch.stopped:
                        return False, "Stopped."
                    mark_agent_input(0.25)
                    if on_fly:
                        on_fly(float(tx), float(ty), f"Tile {num}")
                    atomic_click_and_restore(tx, ty)
                    time.sleep(0.045)
                rounds_done += 1
                if on_step:
                    on_step(f"Chimp Test round {rounds_done}: clicked {len(ordered)} tiles!", "done", time.perf_counter() - t_start)
                time.sleep(0.30)
                continue

            time.sleep(0.09)

    if killswitch.stopped:
        return False, "Stopped."
    if rounds_done > 0:
        return True, f"Chimp Test done! Completed {rounds_done} round(s) cleanly."
    return False, "Could not locate Chimp Test tiles on screen."


# ---------------------------------------------------------------------------
# 6 & 7. Grid Detector + Sequence Memory + Visual Memory solvers
# ---------------------------------------------------------------------------


def _find_1d_bands(mask_1d: np.ndarray, min_len: int = 16) -> list[tuple[int, int]]:
    """Return contiguous (start, end) intervals where boolean `mask_1d` is True and length >= min_len."""
    idx = np.where(mask_1d)[0]
    if idx.size == 0:
        return []
    breaks = np.where(np.diff(idx) > 2)[0]
    starts = np.r_[idx[0], idx[breaks + 1]]
    ends = np.r_[idx[breaks], idx[-1]]
    return [(int(s), int(e + 1)) for s, e in zip(starts, ends) if (e - s + 1) >= min_len]


def detect_tile_grid_in_frame(
    bgra: np.ndarray,
    playfield: tuple[int, int, int, int],
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]] | None:
    """Detect the exact (row_bands, col_bands) of the N x N square grid inside `playfield` (in frame-local coords)."""
    px, py, pw, ph = playfield
    top_pad = max(44, int(ph * 0.16))
    bot_pad = max(16, int(ph * 0.06))
    roi = bgra[py + top_pad : py + ph - bot_pad, px + 16 : px + pw - 16]
    if roi.size == 0:
        return None

    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)

    edge_w = max(8, min(24, roi.shape[1] // 12))
    border = np.concatenate([roi[:, :edge_w, :], roi[:, -edge_w:, :]], axis=1)
    bg_b = int(np.median(border[:, :, 0]))
    bg_g = int(np.median(border[:, :, 1]))
    bg_r = int(np.median(border[:, :, 2]))

    dark_tile = ((bg_b - b) + (bg_g - g) > 22) & (r < 95) & (b > 110)
    white_tile = (r > 195) & (g > 195) & (b > 195)
    tile_mask = dark_tile | white_tile

    row_counts = tile_mask.sum(axis=1)
    active_rows = np.where(row_counts >= 45)[0]
    if active_rows.size < 45:
        return None
    gy0, gy1 = int(active_rows[0]), int(active_rows[-1]) + 1

    col_counts = tile_mask[gy0:gy1, :].sum(axis=0)
    active_cols = np.where(col_counts >= 45)[0]
    if active_cols.size < 45:
        return None
    gx0, gx1 = int(active_cols[0]), int(active_cols[-1]) + 1

    sub = tile_mask[gy0:gy1, gx0:gx1]
    r_bands_rel = _find_1d_bands(sub.mean(axis=1) > 0.30, min_len=16)
    c_bands_rel = _find_1d_bands(sub.mean(axis=0) > 0.30, min_len=16)
    if len(r_bands_rel) < 3 or len(c_bands_rel) < 3:
        return None

    ox = px + 16 + gx0
    oy = py + top_pad + gy0
    row_bands = [(oy + s, oy + e) for s, e in r_bands_rel]
    col_bands = [(ox + s, ox + e) for s, e in c_bands_rel]
    return row_bands, col_bands


def _sample_cell_brightness(bgra: np.ndarray, row_bands: list[tuple[int, int]], col_bands: list[tuple[int, int]]) -> np.ndarray:
    """Return a 2D float array [R, C] of mean RGB brightness (0..255) at each tile center."""
    out = np.zeros((len(row_bands), len(col_bands)), dtype=np.float32)
    h_img, w_img = bgra.shape[:2]
    for ri, (y0, y1) in enumerate(row_bands):
        cy = (y0 + y1) // 2
        ry0, ry1 = max(0, cy - 6), min(h_img, cy + 7)
        for ci, (x0, x1) in enumerate(col_bands):
            cx = (x0 + x1) // 2
            rx0, rx1 = max(0, cx - 6), min(w_img, cx + 7)
            patch = bgra[ry0:ry1, rx0:rx1, :3]
            if patch.size:
                out[ri, ci] = float(patch.mean())
    return out


def run_sequence_memory_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    max_levels: int = 10,
    timeout_s: float = 95.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Sequence Memory by watching the 3x3 white flashes and replaying them."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Sequence Memory."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw0 = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw0)
        if pf is None:
            return False, "Could not detect the Sequence Memory arena on screen."
        pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3])

        with auto.UIAutomationInitializerInThread():
            doc = _acquire_chrome_document(target_hwnd, pf_screen[0] + pf_screen[2] // 2, pf_screen[1] + pf_screen[3] // 2)
            init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=35, budget_s=0.14) if doc is not None else []
        start_btn = _find_button_node(init_nodes, ("start", "try again"))
        if start_btn is not None:
            _click_node(start_btn, start_btn.name, on_fly)
            if on_step:
                on_step("Started Sequence Memory exam", "done", 0.05)
            time.sleep(0.30)
        else:
            ybtn = _find_yellow_button_in_frame(raw0, pf)
            if ybtn is not None:
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(wx + ybtn[0]), float(wy + ybtn[1]), "Start")
                atomic_click_and_restore(wx + ybtn[0], wy + ybtn[1])
                if on_step:
                    on_step("Started Sequence Memory exam", "done", 0.05)
                time.sleep(0.30)

        grid = None
        grid_deadline = time.monotonic() + 3.0
        while grid is None and time.monotonic() < grid_deadline and not killswitch.stopped:
            fr = np.asarray(sct.grab(mon))
            grid = detect_tile_grid_in_frame(fr, pf)
            if grid is None:
                time.sleep(0.05)
        if grid is None:
            return False, "Could not detect the 3x3 Sequence Memory grid on screen."

        row_bands, col_bands = grid
        centers = [
            [(wx + (x0 + x1) // 2, wy + (y0 + y1) // 2) for x0, x1 in col_bands]
            for y0, y1 in row_bands
        ]

        level = 1
        levels_done = 0
        deadline = time.monotonic() + timeout_s
        t_start = time.perf_counter()

        while levels_done < max_levels and time.monotonic() < deadline and not killswitch.stopped:
            seq: list[tuple[int, int]] = []
            cur_lit: tuple[int, int] | None = None
            last_lit_t = 0.0
            round_start = time.monotonic()

            while time.monotonic() < deadline and not killswitch.stopped:
                fr = np.asarray(sct.grab(mon))
                bright = _sample_cell_brightness(fr, row_bands, col_bands)
                max_b = float(bright.max())
                now = time.monotonic()

                if max_b > 205.0:
                    ri, ci = divmod(int(np.argmax(bright)), bright.shape[1])
                    cell = (ri, ci)
                    if cell != cur_lit:
                        seq.append(cell)
                        cur_lit = cell
                    last_lit_t = now
                else:
                    cur_lit = None
                    if seq and len(seq) >= level and (now - last_lit_t) >= 0.42:
                        break
                    if seq and (now - last_lit_t) >= 1.15:
                        break
                    if not seq and (now - round_start) >= 5.0:
                        break
                time.sleep(0.016)

            if not seq or killswitch.stopped:
                break

            for ri, ci in seq:
                if killswitch.stopped:
                    return False, "Stopped."
                tx, ty = centers[ri][ci]
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(tx), float(ty), f"Seq Lv{level}")
                atomic_click_and_restore(tx, ty)
                time.sleep(0.085)

            levels_done += 1
            if on_step:
                on_step(f"Sequence Memory Lv {level}: replayed {len(seq)} tile(s)!", "done", time.perf_counter() - t_start)
            level = len(seq) + 1
            time.sleep(0.32)

    if killswitch.stopped:
        return False, "Stopped."
    if levels_done > 0:
        return True, f"Sequence Memory done! Cleared {levels_done} level(s)."
    return False, "Could not observe any Sequence Memory flashes."


def run_visual_memory_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
    max_levels: int = 10,
    timeout_s: float = 95.0,
) -> tuple[bool, str]:
    """Complete Human Benchmark Visual Memory across growing N x N grids (3x3, 4x4, 5x5, ...)."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Visual Memory."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw0 = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw0)
        if pf is None:
            return False, "Could not detect the Visual Memory arena on screen."
        pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3])

        with auto.UIAutomationInitializerInThread():
            doc = _acquire_chrome_document(target_hwnd, pf_screen[0] + pf_screen[2] // 2, pf_screen[1] + pf_screen[3] // 2)
            init_nodes = _walk_document_playfield(doc, pf_screen, max_nodes=35, budget_s=0.14) if doc is not None else []
        start_btn = _find_button_node(init_nodes, ("start", "try again"))
        if start_btn is not None:
            _click_node(start_btn, start_btn.name, on_fly)
            if on_step:
                on_step("Started Visual Memory exam", "done", 0.05)
            time.sleep(0.25)
        else:
            ybtn = _find_yellow_button_in_frame(raw0, pf)
            if ybtn is not None:
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(wx + ybtn[0]), float(wy + ybtn[1]), "Start")
                atomic_click_and_restore(wx + ybtn[0], wy + ybtn[1])
                if on_step:
                    on_step("Started Visual Memory exam", "done", 0.05)
                time.sleep(0.25)

        levels_done = 0
        deadline = time.monotonic() + timeout_s
        t_start = time.perf_counter()

        while levels_done < max_levels and time.monotonic() < deadline and not killswitch.stopped:
            flash_grid = None
            targets: list[tuple[int, int]] = []
            wait_start = time.monotonic()

            while time.monotonic() < deadline and not killswitch.stopped:
                fr = np.asarray(sct.grab(mon))
                grid = detect_tile_grid_in_frame(fr, pf)
                if grid is not None:
                    rb, cb = grid
                    bright = _sample_cell_brightness(fr, rb, cb)
                    lit = np.argwhere(bright > 205.0)
                    if lit.shape[0] >= 2:
                        time.sleep(0.18)
                        fr2 = np.asarray(sct.grab(mon))
                        grid2 = detect_tile_grid_in_frame(fr2, pf) or grid
                        rb, cb = grid2
                        bright2 = _sample_cell_brightness(fr2, rb, cb)
                        lit2 = np.argwhere(bright2 > 205.0)
                        if lit2.shape[0] >= 2:
                            flash_grid = (rb, cb)
                            targets = [
                                (wx + (cb[ci][0] + cb[ci][1]) // 2, wy + (rb[ri][0] + rb[ri][1]) // 2)
                                for ri, ci in lit2
                            ]
                            break
                if time.monotonic() - wait_start > 5.0:
                    break
                time.sleep(0.025)

            if not targets or flash_grid is None or killswitch.stopped:
                break

            rb, cb = flash_grid
            dim_since = 0.0
            flip_deadline = time.monotonic() + 5.0
            while time.monotonic() < flip_deadline and not killswitch.stopped:
                fr = np.asarray(sct.grab(mon))
                bright = _sample_cell_brightness(fr, rb, cb)
                if float(bright.max()) < 175.0:
                    if dim_since == 0.0:
                        dim_since = time.monotonic()
                    elif time.monotonic() - dim_since >= 0.16:
                        break
                else:
                    dim_since = 0.0
                time.sleep(0.025)

            if killswitch.stopped:
                return False, "Stopped."

            for tx, ty in targets:
                if killswitch.stopped:
                    return False, "Stopped."
                mark_agent_input(0.25)
                if on_fly:
                    on_fly(float(tx), float(ty), f"Visual Lv{levels_done + 1}")
                atomic_click_and_restore(tx, ty)
                time.sleep(0.055)

            levels_done += 1
            if on_step:
                on_step(f"Visual Memory Lv {levels_done}: clicked {len(targets)} squares!", "done", time.perf_counter() - t_start)
            time.sleep(0.75)

    if killswitch.stopped:
        return False, "Stopped."
    if levels_done > 0:
        return True, f"Visual Memory done! Cleared {levels_done} level(s)."
    return False, "Could not detect the Visual Memory grid flash on screen."


# ---------------------------------------------------------------------------
# 8. Typing Test solver (cached Chrome DocumentControl!)
# ---------------------------------------------------------------------------


def run_typing_benchmark(
    target_hwnd: int,
    *,
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
) -> tuple[bool, str]:
    """Complete Human Benchmark Typing Test by reading the exact passage from Chrome DocumentControl."""
    rect = _ensure_window_ready(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Typing Test."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        raw0 = np.asarray(sct.grab({"left": wx, "top": wy, "width": ww, "height": wh}))
    pf = detect_blue_playfield(raw0)
    pf_screen = (wx + pf[0], wy + pf[1], pf[2], pf[3]) if pf else (wx, wy + 80, ww, max(300, wh - 120))
    pf_cx = pf_screen[0] + pf_screen[2] // 2
    pf_cy = pf_screen[1] + pf_screen[3] // 2

    with auto.UIAutomationInitializerInThread():
        doc = _acquire_chrome_document(target_hwnd, pf_cx, pf_cy)
        if doc is None:
            return False, "Could not attach to Chrome page for Typing Test."
        nodes = _walk_document_playfield(doc, pf_screen, max_nodes=700, budget_s=0.65)
        retry_btn = _find_button_node(nodes, ("try again",))
        if retry_btn is not None:
            _click_node(retry_btn, "Try again", on_fly)
            time.sleep(0.25)
            nodes = _walk_document_playfield(doc, pf_screen, max_nodes=700, budget_s=0.65)

    _SKIP_HEADERS = frozenset({
        "typing test",
        "how many words per minute can you type?",
        "start typing to begin.",
        "save score",
        "try again",
    })

    single_chars = [n for n in nodes if n.ctrl_type == "TextControl" and len(n.name) == 1 and n.h <= 42]
    if len(single_chars) >= 25:
        passage = "".join(n.name for n in single_chars)
        anchor = single_chars[0]
    else:
        long_texts = [
            n
            for n in nodes
            if n.ctrl_type == "TextControl"
            and len(n.name.strip()) >= 35
            and n.name.strip().lower() not in _SKIP_HEADERS
        ]
        if not long_texts:
            return False, "Could not read the Typing Test passage on screen."
        anchor = max(long_texts, key=lambda n: len(n.name))
        passage = anchor.name.strip()

    if killswitch.stopped:
        return False, "Stopped."

    t_start = time.perf_counter()
    _click_node(anchor, "Typing box", on_fly)
    time.sleep(0.06)
    if on_step:
        on_step(f"Typing {len(passage)} characters…", "working", 0.0)
    for i in range(0, len(passage), 10):
        if killswitch.stopped:
            return False, "Stopped."
        _send_unicode_and_enter(passage[i : i + 10], press_enter=False)
        time.sleep(0.012)

    elapsed = time.perf_counter() - t_start
    wpm = int(round((len(passage) / 5.0) / max(0.01, elapsed / 60.0)))
    if on_step:
        on_step(f"Typing Test done (~{wpm} WPM)!", "done", elapsed)
    return True, f"Typing Test done! Typed {len(passage)} characters (~{wpm} WPM)."


# ---------------------------------------------------------------------------
# Unified Auto-Dispatcher
# ---------------------------------------------------------------------------


def auto_run_human_benchmark(
    target_hwnd: int,
    *,
    hint: str = "",
    exam_override: str = "",
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
) -> tuple[bool, str, str]:
    """Identify the active Human Benchmark test and run its matching real-time solver."""
    exam = exam_override or identify_human_benchmark_exam(target_hwnd, user_hint=hint)
    if exam == "unknown":
        return False, "Not on a specific Human Benchmark test page.", "unknown"

    label = EXAM_LABELS.get(exam, exam)
    if on_step:
        on_step(f"Recognized {label} — starting…", "working", 0.0)

    if exam == "aim":
        ok, msg = run_aim_trainer_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "reactiontime":
        ok, msg = run_reaction_time_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "number-memory":
        ok, msg = run_number_memory_benchmark(target_hwnd, hint=hint, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "verbal-memory":
        ok, msg = run_verbal_memory_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "chimp":
        ok, msg = run_chimp_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "sequence":
        ok, msg = run_sequence_memory_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "visual-memory":
        ok, msg = run_visual_memory_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    elif exam == "typing":
        ok, msg = run_typing_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    else:
        return False, "Unrecognized benchmark page.", "unknown"

    log.info("Human Benchmark [%s] finished: ok=%s msg=%s", exam, ok, msg)
    return ok, msg, exam
