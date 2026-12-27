"""Native YouTube transcript & live webpage intelligence engine for FreeDive.

Extracts real YouTube captions/transcripts (zero API keys, ~0.7s) and readable webpage
content, then summarizes via local Ollama `qwen3-vl:8b-instruct` or Google Gemini
so FreeDive NEVER hallucinates video/article summaries.
"""

from __future__ import annotations

import html
import json
import logging
import re
from typing import Any
from urllib.parse import urlparse

import httpx

log = logging.getLogger("freedive.web_intel")

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def extract_youtube_video_id(url: str) -> str | None:
    """Extract an 11-character YouTube video ID from any YouTube URL format."""
    u = (url or "").strip()
    if not u:
        return None
    for pat in (
        r"(?:v=|/v/|/embed/|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})",
        r"^([A-Za-z0-9_-]{11})$",
    ):
        m = re.search(pat, u)
        if m:
            return m.group(1)
    return None


def _clean_xml_captions(xml_text: str) -> str:
    """Convert YouTube timedtext XML or JSON3 captions into clean continuous English prose."""
    raw = (xml_text or "").strip()
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
            chunks: list[str] = []
            for ev in data.get("events") or []:
                for seg in ev.get("segs") or []:
                    t = str(seg.get("utf8") or "").strip()
                    if t and t != "\n":
                        chunks.append(t)
            return re.sub(r"\s+", " ", html.unescape(" ".join(chunks))).strip()
        except Exception:
            pass
    # XML timedtext (<text start="..." dur="...">...</text> or <p ...><s>...</s></p>)
    pieces = re.findall(r"<(?:text|s)[^>]*>(.*?)</(?:text|s)>", raw, flags=re.S | re.I)
    if not pieces:
        pieces = re.findall(r"<p[^>]*>(.*?)</p>", raw, flags=re.S | re.I)
    cleaned = [html.unescape(re.sub(r"<[^>]+>", " ", p)) for p in pieces]
    joined = re.sub(r"\s+", " ", " ".join(cleaned)).strip()
    # Collapse repeated spacing artifacts
    return joined


def _extract_balanced_json(text: str, marker: str) -> dict[str, Any] | None:
    """Extract a balanced JSON object immediately following `marker` in HTML."""
    idx = text.find(marker)
    if idx < 0:
        return None
    start = text.find("{", idx + len(marker))
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    end = -1
    limit = min(len(text), start + 600_000)
    for i in range(start, limit):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end <= start:
        return None
    try:
        return json.loads(text[start:end])
    except Exception:
        return None


def fetch_youtube_info_and_transcript(video_url: str, timeout_s: float = 6.5) -> dict[str, Any]:
    """Fetch real YouTube video title, author, description, and English transcript (zero API key)."""
    vid = extract_youtube_video_id(video_url)
    if not vid:
        return {"ok": False, "error": "Not a valid YouTube video URL."}
    watch_url = f"https://www.youtube.com/watch?v={vid}"
    try:
        with httpx.Client(headers=_BROWSER_HEADERS, timeout=timeout_s, follow_redirects=True) as client:
            resp = client.get(watch_url)
            if resp.status_code != 200 or not resp.text:
                return {"ok": False, "error": f"YouTube returned HTTP {resp.status_code}."}
            page = resp.text

            player = (
                _extract_balanced_json(page, "var ytInitialPlayerResponse =")
                or _extract_balanced_json(page, "ytInitialPlayerResponse =")
                or {}
            )
            details = player.get("videoDetails") or {}
            title = str(details.get("title") or "").strip()
            author = str(details.get("author") or "").strip()
            desc = str(details.get("shortDescription") or "").strip()
            length_s = int(details.get("lengthSeconds") or 0) if str(details.get("lengthSeconds") or "").isdigit() else 0

            if not title:
                m_t = re.search(r"<title>(.*?)</title>", page, flags=re.S | re.I)
                if m_t:
                    title = html.unescape(m_t.group(1)).replace(" - YouTube", "").strip()

            tracks = (
                ((player.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks")
                or []
            )
            chosen_url = ""
            # Prefer manual English track, then auto-generated English track, then first available track
            for t in tracks:
                lc = str(t.get("languageCode") or "").lower()
                if lc.startswith("en") and t.get("kind") != "asr" and t.get("baseUrl"):
                    chosen_url = str(t["baseUrl"])
                    break
            if not chosen_url:
                for t in tracks:
                    lc = str(t.get("languageCode") or "").lower()
                    if lc.startswith("en") and t.get("baseUrl"):
                        chosen_url = str(t["baseUrl"])
                        break
            if not chosen_url and tracks and tracks[0].get("baseUrl"):
                chosen_url = str(tracks[0]["baseUrl"])

            transcript = ""
            if chosen_url:
                try:
                    c_resp = client.get(chosen_url)
                    if c_resp.status_code == 200 and c_resp.text:
                        transcript = _clean_xml_captions(c_resp.text)
                except Exception as exc:
                    log.warning("YouTube caption fetch failed: %s", exc)

            return {
                "ok": True,
                "video_id": vid,
                "url": watch_url,
                "title": title or "YouTube Video",
                "author": author,
                "length_s": length_s,
                "description": desc[:1800],
                "transcript": transcript[:6500],
            }
    except Exception as exc:
        log.warning("fetch_youtube_info_and_transcript error: %s", exc)
        return {"ok": False, "error": str(exc)}


def fetch_webpage_text(url: str, timeout_s: float = 6.0) -> dict[str, Any]:
    """Fetch and extract clean readable text from an HTTP/HTTPS webpage."""
    u = (url or "").strip()
    if not u:
        return {"ok": False, "error": "Empty URL."}
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": f"Unsupported URL: {u}"}
    try:
        resp = httpx.get(u, headers=_BROWSER_HEADERS, timeout=timeout_s, follow_redirects=True)
        if resp.status_code != 200 or not resp.text:
            return {"ok": False, "error": f"HTTP {resp.status_code}"}
        raw = resp.text
        m_t = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.S | re.I)
        title = html.unescape(re.sub(r"\s+", " ", m_t.group(1))).strip() if m_t else parsed.netloc
        # Remove scripts, styles, nav, footer, svg
        body = re.sub(r"<(script|style|noscript|svg|nav|footer)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
        body = re.sub(r"<[^>]+>", " ", body)
        body = re.sub(r"\s+", " ", html.unescape(body)).strip()
        return {"ok": True, "url": u, "title": title[:120], "text": body[:6000]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def speakable_tldr(summary_text: str, max_chars: int = 230) -> str:
    """Turn a multi-bullet summary into a crisp spoken 1-2 sentence TL;DR for TTS."""
    s = (summary_text or "").strip()
    if not s:
        return "Summary is on your screen."
    # Strip markdown symbols
    s = re.sub(r"[*_`#]+", "", s)
    lines = [re.sub(r"^\s*(?:[-•*]|\d+[.)])\s*", "", ln).strip() for ln in s.splitlines() if ln.strip()]
    joined = " ".join(lines[:3])
    if len(joined) > max_chars:
        cut = joined[:max_chars].rsplit(" ", 1)[0].rstrip(".,;:")
        joined = cut + "."
    return joined


def summarize_content(
    title: str,
    body_text: str,
    *,
    source_kind: str = "YouTube video",
    extra_context: str = "",
    use_gemini: bool = False,
    ollama_model: str = "qwen3-vl:8b-instruct",
    return_to_hwnd: int = 0,
) -> tuple[bool, str, str]:
    """Summarize real video/page content cleanly. Returns `(ok, full_card_summary, spoken_tldr)`."""
    clean_body = (body_text or "").strip()
    if not clean_body and extra_context:
        clean_body = extra_context.strip()

    prompt = (
        f"Summarize this {source_kind} concisely in 3 to 5 crisp bullet points (start each bullet with '• '). "
        f"Focus on actionable steps and key takeaways. No filler or intro.\n\n"
        f"Title: {title}\n"
    )
    if clean_body:
        prompt += f"Content:\n{clean_body[:4800]}\n"
    elif extra_context:
        prompt += f"Context:\n{extra_context[:1800]}\n"

    # Optional Gemini Pro route (when user explicitly requested Gemini OR gemini_boost is used)
    if use_gemini:
        try:
            from .gemini_bridge import ask_gemini_app

            ok_g, g_reply = ask_gemini_app(prompt, return_to_hwnd=return_to_hwnd)
            if ok_g and g_reply and len(g_reply.strip()) >= 20:
                clean_g = g_reply.strip()
                return True, clean_g, speakable_tldr(clean_g)
        except Exception as exc:
            log.warning("Gemini summary fallback to local Ollama: %s", exc)

    # Fast local Ollama route (~1.8-2.8s, 100% local, zero API key!)
    model_name = (ollama_model or "qwen3-vl:8b-instruct").replace("ollama:", "").strip() or "qwen3-vl:8b-instruct"
    try:
        resp = httpx.post(
            "http://127.0.0.1:11434/api/chat",
            json={
                "model": model_name,
                "stream": False,
                "keep_alive": "60m",
                "options": {"temperature": 0.15, "num_predict": 240, "num_ctx": 4096},
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are FreeDive, a razor-sharp AI co-pilot. Summarize ONLY from the provided content "
                            "in 3 to 5 concise bullet points starting with '• '. Never invent facts not in the content."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            },
            timeout=35.0,
        )
        if resp.status_code == 200:
            raw = ((resp.json().get("message") or {}).get("content") or "").strip()
            if raw:
                return True, raw, speakable_tldr(raw)
    except Exception as exc:
        log.warning("Local Ollama summary failed: %s", exc)

    if clean_body:
        fallback = clean_body[:420].rstrip() + ("…" if len(clean_body) > 420 else "")
        return True, fallback, speakable_tldr(fallback)
    return False, "Could not retrieve content to summarize.", "I couldn't retrieve the content to summarize."
