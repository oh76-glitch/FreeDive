# FreeDive

**Ultra-fast, 100% local English-only voice & vision desktop co-pilot for Windows** — with its own floating emerald-green cursor, always-on & push-to-talk local Whisper transcription, Google Gemini App integration, and a 3-tier hybrid UI Automation + streaming Ollama vision planner.

Built on top of the open-source [Freefall](https://github.com/walidboulanouar/freefall) engine, re-engineered for native Windows speed, multi-monitor awareness, and Background mode control without hijacking your physical mouse.

## Why FreeDive is Fast & Capable of Complex Tasks

Vision encoders on local GPUs typically spend 5–25 seconds just encoding a screenshot before emitting the first token. FreeDive solves both **speed** and **multi-step reliability** with an adaptive **Plan-and-Execute Hybrid Architecture**:

1. **Tier 0 — Instant & Direct UIA (~0.2s, zero LLM call):** Simple 1-step commands (scrolling, play/pause/mute/fullscreen, window maximize/minimize/focus, YouTube Shorts navigation, opening apps/URLs, exact named controls) execute directly via Windows UI Automation.
2. **Tier 1 — UIA-First LLM (~1.0s–1.4s, KV-cached text pass):** Streams the live Windows UI Automation tree (tabs, buttons, search boxes, menus, links) to local Ollama (`qwen3-vl:8b-instruct`, kept warm in VRAM by a 25-minute background keep-alive) with a compact English-only prompt and **no image encoding**. Handles casual or slightly misheard human speech cleanly.
3. **Tier 2 — 1-Turn Automatic Streaming Vision Fallback (~3.5s–4.5s):** Whenever a target is purely visual (e.g. a video thumbnail, unlabelled icon, image, or screen layout question), Tier 1 emits `need_vision` in ~0.4s and FreeDive streams a `448px` screenshot for that turn — then automatically drops right back to the ~1s UIA tier on the next step.
4. **Complex Multi-Step Plan-and-Execute (up to 16 turns):** Multi-step requests (*"Open Notepad, write a grocery list, and save it"* or *"Open YouTube, search lo-fi beats, play the first video, and turn on captions"*) automatically run a ~0.5s text-only **Task Decomposer** into a live numbered checklist, carry facts across apps via **Working Memory (`note`)**, automatically follow newly opened/focused windows across monitors (`open` / `focus`), and detect no-op clicks via 16×16 perceptual screen-diffing to **self-correct** via Vision.

## Features

- **All-Green Co-Pilot Theme & Personality:** Crisp emerald-green dark UI, floating green companion orb, matching tray/desktop icon, and a sharp, natural JARVIS/Skydive-style voice personality.
- **Native Word, Excel & Calendar Creation:** Drafts formatted Microsoft Word (`.docx`) files, builds Excel (`.xlsx`) spreadsheets with live formulas (`=SUM(...)`), and schedules `.ics` + pre-filled Google Calendar events in Chrome in a single step.
- **Zero-Hardcode Autonomous Windows App & File Discovery:** Dynamically indexes your PC's Start Menu, `Get-StartApps`, Registry `App Paths`, `Program Files`, and Desktop/Documents/Downloads files.
- **Live Screen-Context Awareness:** Reads your active window, current URL/local file, open browser tabs, and visible screen text in ~0.4s before acting—plus deep Chrome Shadow-DOM settings & dropdown automation.
- **Always-On Hands-Free AI Assistant (`🎙 Live`) & Continuous Screen Monitor (`Watch`):** Adaptive VAD with TTS echo-suppression, 0.4ms 16×16 perceptual screen-diff watch rules, and safe `run_ps` + `repeat N press KEY` Skydive-style OS tools.
- **Google Gemini App Bridge (Zero API Key):** Uses your signed-in Google Gemini tab in Chrome (`ask_gemini`, `gemini_write`, `gemini_doc`, `gemini_excel`) for deep research, writing, formatted Word docs, and Excel tables.
- **English-Only Speech Optimization:** Locked to English (`whisper:small` with `language="en"`), with non-Latin Whisper hallucination filtering, ambient-noise rejection, and automatic repair for common English speech-recognition slips.

## Quick Start (Windows 10/11)

### Prerequisites
- Python 3.11+ (or [`uv`](https://docs.astral.sh/uv/))
- [Ollama](https://ollama.com/) installed locally

### 1. Pull the local vision model & increase context window
```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "16384", "User")
ollama pull qwen3-vl:8b-instruct
```
*(Restart Ollama after setting `OLLAMA_CONTEXT_LENGTH`.)*

### 2. Install & launch FreeDive
```powershell
git clone https://github.com/oh76-glitch/FreeDive.git
cd FreeDive
.\install.ps1
```
Or install manually into a virtual environment:
```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e .
.\.venv\Scripts\pythonw -m freedive
```

## Controls
- **`Ctrl + Space` (hold):** Push-to-talk voice command
- **`Esc` × 2:** Emergency stop any running action
- **System Tray (emerald-green icon):** Toggle popover, switch mode, or open Settings

## Credits
- Built on the open-source [Freefall](https://github.com/walidboulanouar/freefall) command grammar, safety gate, and local STT framework.
- Licensed under MIT — see [LICENSE](LICENSE).
