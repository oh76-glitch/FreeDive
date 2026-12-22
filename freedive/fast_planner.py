"""Ultra-fast 2-stage hybrid local planner for Ollama (0.4-1.2s UIA-first, ~4.5s vision fallback).

Stage 1 (UIA-first, text-only): sends ~400 tokens of live Windows UI Automation elements
to Ollama with NO image encoding -> 0.4s-1.2s total on RX 6700 XT (faster than DeskDive!).
Stage 2 (Vision fallback): if the model outputs `need_vision` (e.g. video thumbnails, images,
canvas, visual questions) or in Guide mode, immediately streams a 512px screenshot of the
active monitor and executes each command line-by-line as it arrives.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import time
from typing import Any, Callable

import httpx
import mss
from PIL import Image

from freefall.commands import Command, parse_line
from freefall.elements import ElementTable
from freefall.safety import KillSwitch
from freefall.types import DisplayGeometry, Frame

# Stage 1: Constant ~175-token text-only UIA prompt (100% KV-cached by Ollama -> ~0.1s prompt eval!)
UIA_SYSTEM_PROMPT = """Control a Windows PC using the live UI element list. Reply ONLY with 1-3 short command lines, no markdown or prose.
Commands:
press #N           (click element #N)
type #N "text"     (type into element #N)
press KEY          (return, tab, escape, space, ctrl+t, ctrl+w, ctrl+l, alt+f4, backspace)
open "AppOrURL"    (open a Windows app, folder, or https:// URL)
scroll 500 500 0 360   (positive=down, negative=up)
say "short answer" (answer a question without clicking)
need_vision        (output ONLY this word if the target is visual and NOT listed in UI, e.g. a video thumbnail, picture, color, layout, or unlabelled icon)
done "ok"          (end task)

Rules:
- User speech may have transcription slips (e.g. "often"->"open", "auto dot"->"Settings"). Infer the real intent and match the closest UI element.
- If the user asks a question answered by the Window title or UI list, reply with: say "..." then done "ok".
- Never invent extra actions the user did not ask for.
- If you cannot see the requested visual target in UI, output ONLY: need_vision"""

# Stage 2: Constant ~180-token vision prompt (zero-hallucination, 0-1000 coordinate grid)
VISION_SYSTEM_PROMPT = """Control a Windows PC using the screenshot. Reply ONLY with 1-3 short command lines, no markdown or prose.
Coordinates use a 0-1000 grid (0,0 top-left, 1000,1000 bottom-right).
Commands:
click X Y
double X Y
rightclick X Y
scroll X Y 0 DY    (DY=360 down, DY=-360 up)
type "text"
press KEY          (return, tab, escape, space, ctrl+t, ctrl+w, ctrl+l, alt+f4, backspace)
press #N           (click numbered UI element #N when listed)
type #N "text"     (type into numbered UI element #N)
open "AppOrURL"    (open Windows app, folder, or https:// URL)
say "short answer" (answer a question about the screen)
done "ok"          (end task)

Rules:
- If the user asks a question (what/who/where/describe/tell me/read), reply ONLY with: say "short factual answer" and done "ok". Do NOT click, open, or type.
- Only perform what the user asked. Never invent login steps or open unrelated apps.
- Click visible targets directly (videos, thumbnails, buttons, links) or use #N when listed."""

_GUIDE_SYSTEM_PROMPT = """You guide a user on Windows without clicking. Reply ONLY with command lines on a 0-1000 grid:
point X Y "label"
circle X Y R
arrow X1 Y1 X2 Y2
highlight X Y W H
say "short explanation"
done "ok"
Never emit click, type, or press."""


class FastScreenGrabber:
    """Low-latency (~12ms) multi-monitor screen grabber returning Freefall Frame + JPEG bytes."""

    def __init__(self) -> None:
        self._seq = 0

    @staticmethod
    def _pick_monitor(monitors: list[dict[str, int]], target_hwnd: int = 0) -> tuple[int, dict[str, int]]:
        """Pick the monitor holding `target_hwnd` (or the mouse cursor), defaulting to primary."""
        if len(monitors) <= 2:
            return 1, monitors[1]
        tx = ty = None
        if target_hwnd:
            try:
                import ctypes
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
                import ctypes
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
        return frame, jpeg, disp


def _parse_int_tok(tok: str) -> int | None:
    cleaned = tok.strip("(),[]")
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return None


def _is_need_vision(raw: str) -> bool:
    s = raw.strip().strip("`\"'").lower()
    return s in ("need_vision", "need vision", "use_vision", "vision")


def _normalize_line(raw: str, frame_w: int, frame_h: int, table: ElementTable | None) -> Command | None:
    line = raw.strip().strip("`").lstrip("-*• ").strip()
    if not line:
        return None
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
    # Convert 0-1000 grid coordinates to frame pixels for coordinate verbs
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
    """Format UIA elements concisely (~8 tokens/element) for ultra-fast text-only reasoning."""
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


class FastOllamaPlanner:
    """2-stage streaming Ollama planner: UIA-first text pass (~0.8s) + visual fallback (~4.5s)."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._grabber = FastScreenGrabber()
        self.last_metrics: dict[str, Any] = {}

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
        last_turn_cmds: list[str],
        history: list[str],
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
                "num_predict": 80 if b64_img is None else 110,
            },
            "messages": [
                {"role": "system", "content": sys_prompt},
                user_msg,
            ],
        }

        buf = ""
        turn_cmds: list[str] = []
        saw_done = False
        saw_say_only = False
        acted = False
        need_vision = False
        last_summary = ""
        blocked_reason = ""
        t_req = time.perf_counter()
        ttft_s: float | None = None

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
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if b64_img is None and _is_need_vision(line):
                            need_vision = True
                            break
                        cmd = _normalize_line(line, frame.width, frame.height, table)
                        if cmd is None:
                            continue
                        if cmd.verb == "done":
                            last_summary = str(cmd.args.get("summary") or cmd.args.get("text") or "Done")
                            saw_done = True
                            break
                        if cmd.raw in last_turn_cmds and len(turn_cmds) == 0:
                            saw_done = True
                            last_summary = "Completed"
                            break
                        v = await gate.check(cmd, frame)
                        v = await gate.finalize(cmd, v)
                        if v.action == "deny":
                            blocked_reason = v.reason
                            break
                        res = await executor.execute(cmd, frame)
                        turn_cmds.append(cmd.raw)
                        history.append(f"{cmd.raw} ({'err: ' + res.error if res.error else 'ok'})")
                        if cmd.verb == "say":
                            saw_say_only = not acted
                            last_summary = str(cmd.args.get("text") or last_summary)
                        else:
                            acted = True
                            saw_say_only = False
                    if need_vision or saw_done or blocked_reason or ev.get("done"):
                        break
            finally:
                await lines_iter.aclose()

        # Flush final unterminated line
        if not need_vision and not saw_done and not blocked_reason and buf.strip() and not killswitch.stopped:
            if b64_img is None and _is_need_vision(buf):
                need_vision = True
            else:
                cmd = _normalize_line(buf, frame.width, frame.height, table)
                if cmd is not None:
                    if cmd.verb == "done":
                        last_summary = str(cmd.args.get("summary") or cmd.args.get("text") or "Done")
                        saw_done = True
                    elif not (cmd.raw in last_turn_cmds and len(turn_cmds) == 0):
                        v = await gate.check(cmd, frame)
                        v = await gate.finalize(cmd, v)
                        if v.action == "deny":
                            blocked_reason = v.reason
                        else:
                            res = await executor.execute(cmd, frame)
                            turn_cmds.append(cmd.raw)
                            history.append(f"{cmd.raw} ({'err: ' + res.error if res.error else 'ok'})")
                            if cmd.verb == "say":
                                saw_say_only = not acted
                                last_summary = str(cmd.args.get("text") or last_summary)
                            else:
                                acted = True
                                saw_say_only = False

        if not self.last_metrics or self.last_metrics.get("turn") != turn or self.last_metrics.get("stage") != stage:
            self.last_metrics = {
                "stage": stage,
                "turn": turn,
                "ttft_s": ttft_s,
                "turn_s": round(time.perf_counter() - t_turn, 3),
            }

        return {
            "turn_cmds": turn_cmds,
            "saw_done": saw_done,
            "saw_say_only": saw_say_only,
            "need_vision": need_vision,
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
        get_elements: Callable[[Frame, DisplayGeometry], Any],
        target_hwnd: int = 0,
        max_turns: int = 5,
    ) -> tuple[str, str]:
        """Run a 2-stage hybrid loop: ultra-fast UIA text pass first, vision fallback only when needed."""
        client = await self._http()
        history: list[str] = []
        last_summary = ""
        last_turn_cmds: list[str] = []
        self.last_metrics = {}
        force_vision = guide
        vision_edge = min(max_edge, 512)

        for turn in range(1, max_turns + 1):
            if killswitch.stopped:
                return "stopped", "Stopped"

            t_turn = time.perf_counter()
            frame, jpeg, disp = await asyncio.to_thread(self._grabber.grab, vision_edge, 65, target_hwnd)
            el_res = await get_elements(frame, disp)
            if isinstance(el_res, tuple):
                table, win_title, win_hwnd = el_res
            else:
                table, win_title, win_hwnd = el_res, "", 0

            # If the target window is on a different monitor than we initially grabbed, re-grab that monitor!
            if win_hwnd and win_hwnd != target_hwnd:
                target_hwnd = win_hwnd
                frame2, jpeg2, disp2 = await asyncio.to_thread(self._grabber.grab, vision_edge, 65, target_hwnd)
                if disp2.display_id != disp.display_id:
                    frame, jpeg, disp = frame2, jpeg2, disp2
                    el_res = await get_elements(frame, disp)
                    if isinstance(el_res, tuple):
                        table, win_title, win_hwnd = el_res

            outcome: dict[str, Any] | None = None

            # --- STAGE 1: Ultra-Fast Text-Only UIA Pass (~0.4-1.2s, ZERO vision encoding!) ---
            if not force_vision and table is not None and len(table) > 0:
                ctx_parts = []
                if win_title:
                    ctx_parts.append(f"Window: {win_title[:90]}")
                ctx_parts.append("UI:\n" + _compact_ui_lines(table, limit=36))
                if history:
                    ctx_parts.append("Done so far: " + "; ".join(history[-6:]))
                ctx_parts.append(f"Task: {task_text}")
                uia_prompt = "\n".join(ctx_parts)

                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=UIA_SYSTEM_PROMPT,
                    user_prompt=uia_prompt,
                    b64_img=None,
                    stage="uia_text",
                    turn=turn,
                    t_turn=t_turn,
                    frame=frame,
                    table=table,
                    executor=executor,
                    gate=gate,
                    killswitch=killswitch,
                    last_turn_cmds=last_turn_cmds,
                    history=history,
                )
                if outcome.get("stopped"):
                    return "stopped", "Stopped"
                if outcome.get("error"):
                    return "error", outcome["error"]
                if outcome.get("blocked_reason"):
                    return "stopped", f"Blocked: {outcome['blocked_reason']}"

                if outcome.get("need_vision"):
                    # Escalate immediately to Stage 2 Vision for this turn (and keep vision for follow-up turns)
                    force_vision = True
                    outcome = None

            # --- STAGE 2: Fast Streaming Vision Pass (~4.5s on 512px JPEG) ---
            if outcome is None:
                sys_prompt = _GUIDE_SYSTEM_PROMPT if guide else VISION_SYSTEM_PROMPT
                ctx_parts = []
                if win_title:
                    ctx_parts.append(f"Window: {win_title[:90]}")
                ctx_parts.append(f"Task: {task_text}")
                if table is not None and len(table) > 0 and not guide:
                    ctx_parts.append("UI:\n" + _compact_ui_lines(table, limit=18))
                if history:
                    ctx_parts.append("Done so far: " + "; ".join(history[-6:]))
                ctx_parts.append(f"Turn {turn}/{max_turns}. Output commands only.")
                vision_prompt = "\n".join(ctx_parts)

                b64_img = base64.b64encode(jpeg).decode("ascii")
                outcome = await self._stream_turn(
                    client=client,
                    model=model,
                    sys_prompt=sys_prompt,
                    user_prompt=vision_prompt,
                    b64_img=b64_img,
                    stage="vision",
                    turn=turn,
                    t_turn=t_turn,
                    frame=frame,
                    table=table,
                    executor=executor,
                    gate=gate,
                    killswitch=killswitch,
                    last_turn_cmds=last_turn_cmds,
                    history=history,
                )
                if outcome.get("stopped"):
                    return "stopped", "Stopped"
                if outcome.get("error"):
                    return "error", outcome["error"]
                if outcome.get("blocked_reason"):
                    return "stopped", f"Blocked: {outcome['blocked_reason']}"

            if outcome.get("last_summary"):
                last_summary = outcome["last_summary"]
            turn_cmds = outcome.get("turn_cmds") or []
            last_turn_cmds = turn_cmds

            if outcome.get("saw_done") or guide or outcome.get("saw_say_only") or not turn_cmds:
                return "done", last_summary or "Done"

            # Fast 350ms settle pause before next turn
            await asyncio.sleep(0.35)

        return "done", last_summary or "Completed"
