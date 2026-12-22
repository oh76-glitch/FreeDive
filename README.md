# FreeDive

**Ultra-fast, 100% local voice & vision desktop agent for Windows** — with its own floating coral cursor, push-to-talk local Whisper transcription, and a 3-tier hybrid UI Automation + streaming Ollama vision planner.

Built on top of the open-source [Freefall](https://github.com/walidboulanouar/freefall) engine, re-engineered for native Windows speed, multi-monitor awareness, and Background mode control without hijacking your physical mouse.

## Why FreeDive is Fast & Capable of Complex Tasks

Vision encoders on local GPUs typically spend 5–25 seconds just encoding a screenshot before emitting the first token. FreeDive solves both **speed** and **multi-step reliability** with an adaptive **Plan-and-Execute Hybrid Architecture**:

1. **Tier 0 — Instant & Direct UIA (~0.2s, zero LLM call):** Simple 1-step commands (scrolling, play/pause/mute/fullscreen, window maximize/minimize/focus, YouTube Shorts navigation, opening apps/URLs, exact named controls) execute directly via Windows UI Automation.
2. **Tier 1 — UIA-First LLM (~0.7s–1.2s, KV-cached text pass):** Streams the live Windows UI Automation tree (tabs, buttons, search boxes, menus, links) to local Ollama (`qwen3-vl:4b-instruct`) with a constant prompt and **no image encoding**. Handles casual or slightly misheard human speech cleanly.
3. **Tier 2 — 1-Turn Automatic Streaming Vision Fallback (~4.5s–5.5s):** Whenever a target is purely visual (e.g. a video thumbnail, unlabelled icon, image, or screen layout question), Tier 1 emits `need_vision` in ~0.4s and FreeDive streams a `512px` screenshot for that turn — then automatically drops right back to the 0.8s UIA tier on the next step.
4. **Complex Multi-Step Plan-and-Execute (up to 16 turns):** Multi-step requests (*"Open Notepad, write a grocery list, and save it"* or *"Open YouTube, search lo-fi beats, play the first video, and turn on captions"*) automatically run a ~0.5s text-only **Task Decomposer** into a live numbered checklist, carry facts across apps via **Working Memory (`note`)**, automatically follow newly opened/focused windows across monitors (`open` / `focus`), and detect no-op clicks via 16×16 perceptual screen-diffing to **self-correct** via Vision.

## Features

- **Always-On Hands-Free AI Assistant (`🎙 Live`):** Toggle hands-free adaptive Voice Activity Detection right from the header (with optional `"FreeDive"` wake word and automatic TTS echo-suppression so it never hears itself), plus optional Windows Auto-Start.
- **Continuous Screen Monitoring (`Watch`):** Tell FreeDive *"Watch my screen and tell me when the download finishes"* or *"Keep watching and click Skip Ad whenever it pops up"*. Uses 0.4ms 16×16 perceptual screen-diff gating (0% GPU while static) + live UIA/Vision verification and passive window-activity tracking.
- **Smart Navigation & Live Feedback:** Direct `youtube_search`, `web_search`, `scroll_find`, browser `back`/`forward`/`refresh`/`new_tab`, live `💭 Thought` display, spoken + toast completion summaries, and cross-request short-term memory.
- **1-Click Language Selector (`🌐 EN / AR / Auto / 13 languages`):** Instant 0ms Whisper STT switching + cross-language AI planner hints.
- **Background Mode (Own Cursor):** Clicks, types, and scrolls via Windows UI Automation (`InvokePattern`, `ValuePattern`, `SendInput`, plus ~25ms atomic click-and-restore for Chromium) without hijacking your physical mouse.
- **4 Operating Modes:** `Background` | `Drive` | `Guide` (draws arrows/circles/highlights without clicking) | `Dry-run`.
- **Capture-Excluded Overlays & Multi-Monitor Ready:** Uses `WDA_EXCLUDEFROMCAPTURE` and automatically targets whichever monitor holds your active window.

## Quick Start (Windows 10/11)

### Prerequisites
- Python 3.11+ (or [`uv`](https://docs.astral.sh/uv/))
- [Ollama](https://ollama.com/) installed locally

### 1. Pull the local vision model & increase context window
```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "16384", "User")
ollama pull qwen3-vl:4b-instruct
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
- **System Tray (coral teardrop icon):** Toggle popover, switch mode, or open Settings

## Credits
- Built on the open-source [Freefall](https://github.com/walidboulanouar/freefall) command grammar, safety gate, and local STT framework.
- Licensed under MIT — see [LICENSE](LICENSE).
