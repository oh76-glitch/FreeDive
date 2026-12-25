<p align="center">
  <img src="docs/images/freedive-hero.jpg" alt="FreeDive — Local Voice & Vision AI Co-Pilot for Windows" width="100%" />
</p>

<h1 align="center">FreeDive</h1>

<p align="center">
  <strong>Ultra-fast, 100% local English voice &amp; vision AI co-pilot for Windows</strong><br />
  Independent emerald-green cursor &bull; English-locked local Whisper &bull; 3-tier UI Automation + Ollama 8B Vision &bull; Zero-API Google Gemini Bridge
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-1.0.0-22C55E?style=flat-square" alt="Version 1.0.0" />
  <img src="https://img.shields.io/badge/platform-Windows%2010%20%2F%2011-0D1210?style=flat-square&logo=windows&logoColor=22C55E" alt="Windows 10/11" />
  <img src="https://img.shields.io/badge/python-3.11%2B-0D1210?style=flat-square&logo=python&logoColor=22C55E" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/AI-Ollama%208B%20%2B%20Gemini-0D1210?style=flat-square&logo=ollama&logoColor=22C55E" alt="Ollama 8B + Gemini" />
  <img src="https://img.shields.io/badge/license-MIT-22C55E?style=flat-square" alt="MIT License" />
</p>

---

## What FreeDive Does

**FreeDive** turns your Windows PC into an autonomous, voice-driven workspace. Talk naturally in English — via **Always-On hands-free mic** or **Push-to-Talk (`Ctrl + Space`)** — and FreeDive sees what's on your screen, plans multi-step tasks, and executes them with its **own floating green cursor** while your physical mouse stays yours.

Unlike traditional vision-only agents that spend 10–20 seconds encoding a screenshot for every click, FreeDive reads the live Windows UI Automation tree, active browser tabs, and screen context first, escalating to visual screenshots only when a target has no UI label.

<p align="center">
  <img src="docs/images/freedive-showcase.jpg" alt="FreeDive Feature Showcase" width="100%" />
</p>

---

## Core Capabilities

- **Independent Green Cursor (Background Mode):** Acts through native Windows UI Automation and atomic click-and-restore so you keep using your own mouse while FreeDive works.
- **English-Locked Local Voice (`whisper:small`):** Hard-locks Whisper's ONNX `<|en|>` decoder token (skipping language detection for faster decoding), filters non-Latin/silence hallucinations, and automatically repairs common speech-recognition slips.
- **3-Tier Hybrid Speed Engine (Local Ollama `qwen3-vl:8b-instruct`):**
  - **Tier 0 (`~0.05s–0.2s`, zero LLM):** Instant browser/media hotkeys, scrolling, window controls, YouTube searches, and exact app/URL launches.
  - **Tier 1 (`~1.0s–1.4s`, KV-cached UIA pass):** Streams the live UI tree, open Chrome tabs, and visible text to your local GPU (kept permanently warm by a 25-minute background keep-alive).
  - **Tier 2 (`~3.5s–4.5s`, 1-turn Auto Vision):** Automatically streams a `448px` screenshot when a target is purely visual (thumbnails, unlabelled icons, layout questions), then drops right back to Tier 1.
- **Zero-API Google Gemini Bridge:** Uses your signed-in Google Gemini tab in Google Chrome (`ask_gemini`, `gemini_write`, `gemini_doc`, `gemini_excel`) for deep research, writing, structured documents, and data tables — no API key needed.
- **Native Word, Excel & Calendar Creation:** Generates formatted `.docx` Word documents, `.xlsx` Excel spreadsheets with live formulas (`=SUM(...)`), and `.ics` + pre-filled Google Calendar events in Chrome.
- **Zero-Hardcode Autonomous App & File Discovery:** Dynamically indexes your Start Menu, `Get-StartApps`, Registry `App Paths`, `Program Files`, and Desktop/Documents/Downloads files automatically.
- **Skydive-Grade Mid-Task Steering & Instant Override:** Switch seamlessly between voice and text in one session (with a 1-click **`🔊 Mic / 🔇 Muted`** toggle), steer multi-step runs live (*"No, the other file"*) without restarting, and yield/panic-stop instantly via physical input, **`Esc` × 2**, **`Ctrl + Space`** while busy, or **`■ Stop`**.
- **On-Screen Teaching Overlay (Teach Mode vs. Do Mode):** Ask *"show me where X is"* or *"highlight the Save button"* to draw DPI-exact UIA-bound circles, arrows, bounding-box highlights, and dismissible **`✕`** sticky notes — plus customize overlay background/text colors and opacity naturally (*"change the text background to dark gray"*).
- **Customizable Cursor Speed & High-Stakes Safeguards:** Pick **`Slow / Teaching`**, **`Default`**, or **`Fastest`** green-cursor speed, with automatic pause-and-confirm banners (approvable by click, **`Enter`**, or saying **"Yes"**) before sending emails/messages, submitting purchases/forms, or permanent deletions.
- **Always-On Screen Monitor (`Watch`) & Live Perceptual Diffing:** Uses 0.4ms 16×16 perceptual screen-diffing both for continuous screen watch rules and to immediately detect post-click screen changes without blind delays.

```mermaid
flowchart LR
    V["Voice (Ctrl+Space / Always-On)<br/>or Typed Command"] --> F["English Whisper Lock<br/>+ Slip Repair"]
    F --> T0{"Tier 0<br/>Instant Fast-Lane<br/>(~0.05s)"}
    T0 -->|Match| A["Execute Action<br/>(Hotkeys / Apps / Chrome)"]
    T0 -->|Needs Reasoning| T1["Tier 1: Live UIA Tree<br/>+ Screen Context<br/>(~1.0s Local 8B)"]
    T1 -->|Visual Target| T2["Tier 2: 448px Vision<br/>1-Turn Escalation"]
    T1 -->|Research / Docs| G["Google Gemini Bridge<br/>+ Native .docx/.xlsx/.ics"]
    T2 --> A
    T1 --> A
    G --> A
```

---

## Keyboard Shortcuts & Controls

| Shortcut / Control | Action |
| :--- | :--- |
| **`Ctrl + Space`** *(hold)* | Push-to-Talk voice command *(configurable to `Ctrl + Shift + Space` or `Alt + Space` in Settings)* |
| **`Esc` × 2** *(double-tap)* | **Emergency Stop** — immediately halts any running task or click |
| **`🎙 Live` button** *(in popover)* | Toggle **Always-On Hands-Free** voice listening (with TTS echo suppression) |
| **Green Companion Orb** | Floating desktop assistant badge showing live state (`Listening`, `Thinking`, `Working`) — click to open FreeDive |
| **System Tray Icon** *(green icon)* | Left-click to toggle popover; right-click to switch mode, open Settings, or quit |

### Built-In Instant Voice Hotkeys (~0.05s, Zero LLM)

Say any of these naturally while browsing or working:

| Say This | What FreeDive Executes |
| :--- | :--- |
| *"Open a new tab"* | `Ctrl + T` |
| *"Close this tab"* | `Ctrl + W` |
| *"Reopen the closed tab"* | `Ctrl + Shift + T` |
| *"Refresh the page"* / *"Reload"* | `Ctrl + R` |
| *"Go back"* / *"Go forward"* | `Alt + Left` / `Alt + Right` |

### Operating Modes

| Mode | Behavior |
| :--- | :--- |
| **Background** *(recommended)* | Uses FreeDive's independent green cursor via UI Automation while your physical mouse stays free. |
| **Drive** | Takes direct mouse and keyboard control for apps or webviews that ignore background UIA clicks. |
| **Guide** | Co-pilot laser pointer — highlights, circles, and points out controls on screen without clicking anything. |
| **Dry-Run** | Simulation mode — plans and previews every step with zero clicks or keystrokes. |

---

## Example Voice Commands

| Category | Try Saying... |
| :--- | :--- |
| **Browser & YouTube** | *"Open YouTube and search lo-fi beats"* &bull; *"Open a new tab"* &bull; *"Change Chrome's default search engine to Google"* |
| **Apps & Files** | *"Open Microsoft Word"* &bull; *"Open Calculator"* &bull; *"Open my resume from Documents"* |
| **Word, Excel & Calendar** | *"Create a Word document summarizing AI trends"* &bull; *"Make an Excel budget spreadsheet with totals"* &bull; *"Add a meeting tomorrow at 3 PM to my calendar"* |
| **Google Gemini Boost** | *"Ask Gemini to explain quantum computing simply"* &bull; *"Use Gemini to write a project proposal in Word"* |
| **Screen Watching** | *"Watch my screen and tell me when the download finishes"* &bull; *"Stop watching"* |

---

## How to Download & Install (Windows 10 / 11)

### Prerequisites
1. **Windows 10 or 11**
2. **Python 3.11 – 3.13** *(or [`uv`](https://docs.astral.sh/uv/))*
3. **[Ollama](https://ollama.com/download/windows)** installed locally (recommended: 8 GB+ VRAM GPU for `8B`, or use `4B`/`2B` for lighter GPUs)
4. **Google Chrome** *(recommended for web automation and the zero-API Gemini bridge)*

---

### Step 1 — Set up Ollama & Pull the Local Vision Model

Open **PowerShell** and run:

```powershell
[Environment]::SetEnvironmentVariable("OLLAMA_CONTEXT_LENGTH", "16384", "User")
ollama pull qwen3-vl:8b-instruct
```

> **Tip:** Restart Ollama from the system tray after setting `OLLAMA_CONTEXT_LENGTH` so the 16K context window takes effect. On smaller GPUs (4–6 GB VRAM), pull `qwen3-vl:4b-instruct` instead and pick it inside FreeDive's Settings.

---

### Step 2 — Download FreeDive

#### Option A — Quick Clone & 1-Click Installer *(Recommended)*

```powershell
git clone https://github.com/oh76-glitch/FreeDive.git
cd FreeDive
.\install.ps1
```

`install.ps1` automatically:
- Creates an isolated `.venv` virtual environment and installs FreeDive + local Whisper voice support.
- Creates a green **`FreeDive App`** shortcut on your **Desktop** and in your **Start Menu**.
- Launches FreeDive immediately.

#### Option B — Download as ZIP *(No Git Required)*

1. Click the green **`<> Code`** button at the top of [github.com/oh76-glitch/FreeDive](https://github.com/oh76-glitch/FreeDive) and choose **Download ZIP**.
2. Extract the ZIP folder anywhere on your PC (for example, `C:\Users\<YourName>\FreeDive`).
3. Open **PowerShell** inside the extracted folder and run:
   ```powershell
   .\install.ps1
   ```

#### Option C — Manual Virtual Environment Install

```powershell
git clone https://github.com/oh76-glitch/FreeDive.git
cd FreeDive
python -m venv .venv
.\.venv\Scripts\pip install -e .
.\.venv\Scripts\python.exe -m freedive
```

---

### Step 3 — Start Talking

1. Double-click **`FreeDive App`** on your Desktop (or launch via `python -m freedive`).
2. Wait a few seconds on first launch while FreeDive pre-warms `whisper:small` and loads `qwen3-vl:8b-instruct` onto your GPU.
3. Hold **`Ctrl + Space`** (or toggle **`🎙 Live`** for hands-free listening) and tell FreeDive what to do!

---

## Configuration & Logs

- **Settings file:** `%USERPROFILE%\.freedive\settings.json`
- **Action trace log:** `%USERPROFILE%\.freedive\trace.log`
- **App log:** `%USERPROFILE%\.freedive\freedive.log`
- **Optional Cloud Providers:** Prefer cloud speed over local GPU? Open **Settings** in the FreeDive popover and select Gemini, OpenAI, Anthropic, or OpenRouter with your API key.

---

## Credits & License

- Built on top of the open-source [Freefall](https://github.com/walidboulanouar/freefall) command grammar, safety gate, and local ONNX speech runtime.
- Licensed under the **MIT License** — see [LICENSE](LICENSE).
