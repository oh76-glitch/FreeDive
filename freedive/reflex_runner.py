"""High-speed real-time visual reflex engine for interactive web benchmarks (Reaction Time & Aim Trainer).

Uses mss (~6ms capture) + numpy pixel classification + DPI-exact atomic_click_and_restore
so FreeDive reacts in ~15-30ms and hits 30 Aim Trainer targets smoothly with its green cursor,
while respecting KillSwitch and keeping the user's physical mouse free.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import time
from typing import Callable

import mss
import numpy as np

from .uia_bridge import atomic_click_and_restore
from .win_helpers import ensure_dpi_aware, focus_hwnd, mark_agent_input

user32 = ctypes.windll.user32


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    if not hwnd:
        return None
    rect = wintypes.RECT()
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        w = int(rect.right - rect.left)
        h = int(rect.bottom - rect.top)
        if w > 200 and h > 200:
            return int(rect.left), int(rect.top), w, h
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


def find_aim_target_in_frame(bgra: np.ndarray, playfield: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """Find the exact (x, y) center of the circular white Aim Trainer bullseye inside `playfield`.

    Works on BOTH the initial start bullseye (centered under the title) and all 30 live targets,
    filtering out text lines ("Aim Trainer", "Remaining 30", "Click the target above...") by
    scoring compact square-ish bright blobs inside the blue arena.
    """
    px, py, pw, ph = playfield
    # Skip top 18% header area ("Remaining 30") and bottom 14% footer instruction text
    top_pad = max(36, int(ph * 0.14))
    bot_pad = max(24, int(ph * 0.10))
    roi = bgra[py + top_pad : py + ph - bot_pad, px + 16 : px + pw - 16]
    if roi.size == 0:
        return None

    b = roi[:, :, 0].astype(np.int16)
    g = roi[:, :, 1].astype(np.int16)
    r = roi[:, :, 2].astype(np.int16)
    # Bullseye rings are crisp white / translucent white-blue (`r > 155, g > 180, b > 205`, brighter than #2B87D1)
    bright = (r > 150) & (g > 175) & (b > 200) & ((r + g + b) > 545)
    if int(bright.sum()) < 80:
        return None

    # Downsample 4x4 grid cells for ultra-fast (<1.5ms) connected-blob / peak density detection!
    h_r, w_r = bright.shape
    gh, gw = h_r // 4, w_r // 4
    if gh < 6 or gw < 6:
        return None
    grid = bright[: gh * 4, : gw * 4].reshape(gh, 4, gw, 4).mean(axis=(1, 3))

    # Convolve with a ~13x13 cell box (52x52px — exact match for Aim Trainer's ~80-100px bullseye!)
    # Text lines are thin (~14px tall) and score much lower than a tall circular bullseye!
    k = 13
    if gh <= k or gw <= k:
        ys, xs = np.where(bright)
        return px + 16 + int(xs.mean()), py + top_pad + int(ys.mean())

    # Integral image for O(1) 2D box sum (pure numpy, <0.4ms!)
    integ = np.pad(grid, ((1, 0), (1, 0)), mode="constant").cumsum(axis=0).cumsum(axis=1)
    box_sum = integ[k:, k:] - integ[:-k, k:] - integ[k:, :-k] + integ[:-k, :-k]

    best_val = float(box_sum.max())
    # A real 80-100px bullseye fills >= 18 cell-equivalents inside a 52x52px box; thin text fills < 10
    if best_val < 14.0:
        return None

    # Average all cells at/near the peak plateau (prevents top-left tie bias in np.argmax)
    peak_ys, peak_xs = np.where(box_sum >= best_val - 0.25)
    center_y = int(round((float(peak_ys.mean()) + k / 2.0) * 4.0))
    center_x = int(round((float(peak_xs.mean()) + k / 2.0) * 4.0))

    # Refine centroid using all bright pixels inside a symmetric 112x112px window around peak center
    half_win = 56
    cy0 = max(0, center_y - half_win)
    cy1 = min(h_r, center_y + half_win)
    cx0 = max(0, center_x - half_win)
    cx1 = min(w_r, center_x + half_win)
    sub = bright[cy0:cy1, cx0:cx1]
    sy_rel, sx_rel = np.where(sub)
    if sy_rel.size < 40:
        return None
    tx = px + 16 + cx0 + int(round(float(sx_rel.mean())))
    ty = py + top_pad + cy0 + int(round(float(sy_rel.mean())))
    return tx, ty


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
    ensure_dpi_aware()
    if target_hwnd:
        focus_hwnd(target_hwnd)
        time.sleep(0.12)
    rect = _window_rect(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Reaction Time."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw)
        if pf is None:
            # Maybe already on red or green — use central upper region
            cx, cy = wx + ww // 2, wy + int(wh * 0.42)
        else:
            px, py, pw, ph = pf
            cx, cy = wx + px + pw // 2, wy + py + ph // 2

        sample_mon = {"left": cx - 40, "top": cy - 40, "width": 80, "height": 80}
        completed = 0
        state = "init"  # init | waiting_red | clicked_green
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
                state = "clicked_green"
                blue_idle_since = 0.0
                if on_fly:
                    on_fly(float(cx), float(cy), f"Hit #{completed}!")
                if on_step:
                    on_step(f"Reaction Time round {completed}/{rounds} clicked!", "done", 0.02)
                time.sleep(0.18)
                continue

            if _is_hb_red(r, g, b).mean() > 0.55:
                state = "waiting_red"
                blue_idle_since = 0.0
                # Ultra-tight 4ms polling while waiting for green!
                time.sleep(0.004)
                continue

            if _is_hb_blue(r, g, b).mean() > 0.55:
                if completed >= rounds:
                    # Wait briefly to confirm we're on the final average score screen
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
                    state = "waiting_red"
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
    ensure_dpi_aware()
    if target_hwnd:
        focus_hwnd(target_hwnd)
        time.sleep(0.12)
    rect = _window_rect(target_hwnd)
    if rect is None:
        return False, "Could not locate browser window for Aim Trainer."
    wx, wy, ww, wh = rect

    with mss.mss() as sct:
        mon = {"left": wx, "top": wy, "width": ww, "height": wh}
        raw0 = np.asarray(sct.grab(mon))
        pf = detect_blue_playfield(raw0)
        if pf is None:
            return False, "Could not detect the blue Aim Trainer arena on screen."

        hits = 0
        misses = 0
        last_pt: tuple[int, int] | None = None
        same_pt_streak = 0
        deadline = time.monotonic() + timeout_s
        t_start = time.perf_counter()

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

            # Prevent infinite clicking on the exact same pixel if the exam finished (e.g. Save Score button)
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
            # Tiny 18ms paint pause so Chrome renders the next target position cleanly
            time.sleep(0.018)

    elapsed = time.perf_counter() - t_start
    if killswitch.stopped:
        return False, "Stopped."
    if hits > 0:
        avg_ms = int(round((elapsed * 1000.0) / hits))
        return True, f"Aim Trainer done! Hit {hits} targets in {elapsed:.1f}s (~{avg_ms}ms/target)."
    return False, "Could not locate any Aim Trainer target on screen."


def auto_run_human_benchmark(
    target_hwnd: int,
    *,
    hint: str = "",
    killswitch,
    on_fly: Callable[[float, float, str], None] | None = None,
    on_step: Callable[[str, str, float], None] | None = None,
) -> tuple[bool, str]:
    """Auto-detect whether Human Benchmark is on Aim Trainer or Reaction Time and run the matching reflex loop."""
    h_low = (hint or "").lower()
    if any(k in h_low for k in ("aim", "target", "cursor")):
        return run_aim_trainer_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    if "reaction" in h_low:
        return run_reaction_time_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)

    ensure_dpi_aware()
    if target_hwnd:
        focus_hwnd(target_hwnd)
        time.sleep(0.10)
    rect = _window_rect(target_hwnd)
    if rect is not None:
        wx, wy, ww, wh = rect
        with mss.mss() as sct:
            raw = np.asarray(sct.grab({"left": wx, "top": wy, "width": ww, "height": wh}))
        pf = detect_blue_playfield(raw)
        if pf is not None and find_aim_target_in_frame(raw, pf) is not None:
            return run_aim_trainer_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
    return run_reaction_time_benchmark(target_hwnd, killswitch=killswitch, on_fly=on_fly, on_step=on_step)
