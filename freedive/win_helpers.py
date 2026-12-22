"""Windows platform helpers: click-through overlays, capture exclusion, open, TTS, push-to-talk, mic."""

from __future__ import annotations

import ctypes
import glob
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw

user32 = ctypes.windll.user32

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12  # Alt
VK_SPACE = 0x20
VK_ESCAPE = 0x1B


def ensure_dpi_aware() -> None:
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass


def exclude_from_capture(hwnd: int) -> None:
    """Make a window visible to the user but invisible to screen capture (Win10 2004+/Win11)."""
    try:
        user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
    except Exception:
        pass


def make_click_through(hwnd: int, *, click_through: bool = True, tool_window: bool = True) -> None:
    try:
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        style |= WS_EX_LAYERED | WS_EX_NOACTIVATE
        if tool_window:
            style |= WS_EX_TOOLWINDOW
        if click_through:
            style |= WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
    except Exception:
        pass


def get_cursor_pos() -> tuple[int, int]:
    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    pt = POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return 0, 0


def get_foreground_hwnd() -> int:
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def focus_hwnd(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        if user32.IsWindow(hwnd):
            user32.SetForegroundWindow(hwnd)
    except Exception:
        pass


def get_work_area() -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the primary monitor work area (excluding taskbar)."""

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    rect = RECT()
    SPI_GETWORKAREA = 0x0030
    if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1) - 48


def create_tray_icon_image(size: int = 64, color: str = "#F06A3E") -> Image.Image:
    """Draw the iconic Freefall coral teardrop icon for the Windows system tray."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    s = size / 64.0
    # Teardrop / pointer tilted top-left matching FreeDive's brand mark
    pts = [
        (10 * s, 10 * s),
        (46 * s, 21 * s),
        (53 * s, 32 * s),
        (52 * s, 45 * s),
        (44 * s, 54 * s),
        (31 * s, 54 * s),
        (21 * s, 46 * s),
    ]
    # Soft white outline + coral fill
    draw.polygon(pts, fill=color, outline="#FFFFFF")
    # Smooth round bottom-right bulb
    draw.ellipse([21 * s, 21 * s, 54 * s, 54 * s], fill=color, outline="#FFFFFF", width=max(2, int(3 * s)))
    # Top-left pointed beak over the circle
    beak = [(9 * s, 9 * s), (43 * s, 21 * s), (22 * s, 43 * s)]
    draw.polygon(beak, fill=color)
    draw.line([(9 * s, 9 * s), (42 * s, 21 * s)], fill="#FFFFFF", width=max(2, int(3 * s)))
    draw.line([(9 * s, 9 * s), (22 * s, 42 * s)], fill="#FFFFFF", width=max(2, int(3 * s)))
    # Subtle warm highlight dot
    draw.ellipse([25 * s, 25 * s, 35 * s, 35 * s], fill="#FF9873")
    return img


# ---------------------------------------------------------------------------
# Windows `open` & `copy` implementation for FreeDive's Executor
# ---------------------------------------------------------------------------

_KNOWN_FOLDERS = {
    "downloads": lambda: Path.home() / "Downloads",
    "documents": lambda: Path.home() / "Documents",
    "desktop": lambda: Path.home() / "Desktop",
    "pictures": lambda: Path.home() / "Pictures",
    "photos": lambda: Path.home() / "Pictures",
    "videos": lambda: Path.home() / "Videos",
    "music": lambda: Path.home() / "Music",
    "home": lambda: Path.home(),
}

_KNOWN_APPS = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "files": "explorer.exe",
    "cmd": "cmd.exe",
    "command prompt": "cmd.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "task manager": "taskmgr.exe",
    "settings": "ms-settings:",
    "snipping tool": "ms-screenclip:",
    "clock": "ms-clock:",
    "calendar": "outlookcal:",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "google chrome": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
    "gemini": "https://gemini.google.com",
    "claude": "https://claude.ai",
    "netflix": "https://www.netflix.com",
    "twitch": "https://www.twitch.tv",
    "reddit": "https://www.reddit.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "whatsapp": "whatsapp:",
    "firefox": "firefox",
    "brave": "brave",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "spotify": "spotify:",
    "discord": "discord:",
    "steam": "steam://open/main",
    "epic games": "com.epicgames.launcher://",
    "epic games launcher": "com.epicgames.launcher://",
    "word": "Word",
    "microsoft word": "Word",
    "ms word": "Word",
    "excel": "Excel",
    "microsoft excel": "Excel",
    "ms excel": "Excel",
    "powerpoint": "PowerPoint",
    "microsoft powerpoint": "PowerPoint",
    "ms powerpoint": "PowerPoint",
    "outlook": "Outlook",
    "microsoft outlook": "Outlook",
    "teams": "Microsoft Teams",
    "microsoft teams": "Microsoft Teams",
}

_START_APPS_CACHE: list[tuple[str, str]] | None = None
_VENDOR_PREFIXES = ("microsoft ", "ms ", "google ", "adobe ", "the ")


def _get_start_apps() -> list[tuple[str, str]]:
    """Cache Windows Get-StartApps [(name, app_id), ...] once for universal UWP + Win32 + Office launching."""
    global _START_APPS_CACHE
    if _START_APPS_CACHE is not None:
        return _START_APPS_CACHE
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-WindowStyle",
                "Hidden",
                "-Command",
                "Get-StartApps | ForEach-Object { \"$($_.Name)`t$($_.AppID)\" }",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=6,
        )
        items: list[tuple[str, str]] = []
        for ln in (proc.stdout or "").splitlines():
            if "\t" in ln:
                nm, aid = ln.split("\t", 1)
                nm, aid = nm.strip(), aid.strip()
                if nm and aid:
                    items.append((nm, aid))
        _START_APPS_CACHE = items
    except Exception:
        _START_APPS_CACHE = []
    return _START_APPS_CACHE


def _app_match_score(query: str, candidate: str) -> float:
    q = re.sub(r"\s+", " ", query.lower().strip())
    c = re.sub(r"\s+", " ", candidate.lower().strip())
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    # Strip vendor prefix ("microsoft word" -> "word", "google chrome" -> "chrome")
    q_stripped = q
    for pref in _VENDOR_PREFIXES:
        if q_stripped.startswith(pref):
            q_stripped = q_stripped[len(pref):].strip()
    c_stripped = c
    for pref in _VENDOR_PREFIXES:
        if c_stripped.startswith(pref):
            c_stripped = c_stripped[len(pref):].strip()
    if q_stripped == c or q_stripped == c_stripped:
        return 0.96
    qc = re.sub(r"[\s\-_]+", "", q_stripped)
    cc = re.sub(r"[\s\-_]+", "", c_stripped)
    if qc and qc == cc:
        return 0.94
    q_words = [w for w in re.findall(r"[a-z0-9]+", q_stripped) if len(w) > 1]
    c_words = [w for w in re.findall(r"[a-z0-9]+", c_stripped) if len(w) > 1]
    if q_words and c_words:
        if all(w in c_words for w in q_words):
            return 0.88 - 0.03 * max(0, len(c_words) - len(q_words))
        if all(w in q_words for w in c_words) and len(c_words) >= 1:
            return 0.84
    if len(qc) >= 4 and qc in cc:
        return 0.78
    return 0.0


def _find_start_app_id(name: str) -> tuple[str, str] | None:
    """Find best matching (display_name, AppID) from Windows Start Apps (Office, Store, Win32, Games)."""
    best: tuple[float, str, str] | None = None
    for disp_name, app_id in _get_start_apps():
        sc = _app_match_score(name, disp_name)
        if sc >= 0.78 and (best is None or sc > best[0]):
            best = (sc, disp_name, app_id)
    return (best[1], best[2]) if best else None

_DOMAIN_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|org|net|io|dev|ai|app|co|edu|gov|gg|me|tv|uk|de|fr|es|jp|ca|au|in|run|xyz|so|sh)(?:/.*)?$",
    re.I,
)


def _find_start_menu_shortcut(name: str) -> str | None:
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
        Path.home() / "Desktop",
        Path(r"C:\Users\Public\Desktop"),
    ]
    best: tuple[float, str] | None = None
    for root in roots:
        if not root.is_dir():
            continue
        is_desk = "desktop" in str(root).lower()
        pattern = "*.lnk" if is_desk else str(Path("**") / "*.lnk")
        for lnk in glob.glob(str(root / pattern), recursive=not is_desk):
            stem = Path(lnk).stem
            sc = _app_match_score(name, stem)
            if sc >= 0.78 and (best is None or sc > best[0]):
                best = (sc, lnk)
    return best[1] if best else None


def find_installed_app(name: str) -> bool:
    """Fast check whether `name` resolves to a known app, Start Menu/Desktop shortcut, or Windows Start App."""
    low = (name or "").strip().lower()
    if not low:
        return False
    if low in _KNOWN_APPS:
        return True
    if _find_start_menu_shortcut(name) is not None:
        return True
    if _find_start_app_id(name) is not None:
        return True
    return False


def open_target(raw: str) -> tuple[bool, str, str]:
    """Open an app, folder, or web/mail URL on Windows.

    Returns (ok, kind_or_error, opened_label).
    """
    target = (raw or "").strip().rstrip(".")
    if not target:
        return False, "empty target", ""

    low = target.lower()

    # 1. Explicit web / mailto links
    if low.startswith(("https://", "http://", "mailto:")):
        try:
            os.startfile(target)
            kind = "draft" if low.startswith("mailto:") else "url"
            return True, kind, target
        except Exception as exc:
            return False, f"could not open link: {exc}", target

    # 2. Bare domain like github.com or youtube.com/watch
    if " " not in target and _DOMAIN_RE.match(target):
        url = "https://" + target
        try:
            os.startfile(url)
            return True, "url", url
        except Exception as exc:
            return False, f"could not open {url}: {exc}", url

    # 3. Known folders ("Downloads", "the Downloads folder", etc.)
    cleaned_folder = re.sub(r"^(?:the\s+)?(.+?)(?:\s+folder)?$", r"\1", low).strip()
    if cleaned_folder in _KNOWN_FOLDERS:
        folder = _KNOWN_FOLDERS[cleaned_folder]()
        if folder.exists():
            os.startfile(str(folder))
            return True, "folder", str(folder)

    # 4. Existing file/folder path
    if (":" in target or "\\" in target) and Path(target).exists():
        os.startfile(target)
        return True, "folder" if Path(target).is_dir() else "app", target

    # 5. Known Windows apps / URI schemes (if mapped to an app name like "Word", resolve via Start Menu / StartApps)
    lookup_name = target
    if low in _KNOWN_APPS:
        cmd = _KNOWN_APPS[low]
        if ":" in cmd or "\\" in cmd or cmd.lower().endswith(".exe"):
            try:
                os.startfile(cmd)
                return True, "app", target
            except Exception:
                exe = shutil.which(cmd)
                if exe:
                    subprocess.Popen([exe], creationflags=subprocess.DETACHED_PROCESS)
                    return True, "app", target
        else:
            lookup_name = cmd

    # 6. Start Menu & Desktop shortcut match (handles "Microsoft Word" -> Word.lnk, "Anti Gravity" -> Antigravity.lnk)
    lnk = _find_start_menu_shortcut(lookup_name) or (
        _find_start_menu_shortcut(target) if lookup_name != target else None
    )
    if lnk:
        try:
            os.startfile(lnk)
            return True, "app", Path(lnk).stem
        except Exception as exc:
            return False, f"could not open {Path(lnk).stem}: {exc}", target

    # 7. Universal Windows Start Apps (Get-StartApps -> shell:AppsFolder\AppID — handles ALL Office/UWP/Store/Win32 apps!)
    app_hit = _find_start_app_id(lookup_name) or (
        _find_start_app_id(target) if lookup_name != target else None
    )
    if app_hit:
        disp_name, app_id = app_hit
        try:
            os.startfile(f"shell:AppsFolder\\{app_id}")
            return True, "app", disp_name
        except Exception as exc:
            return False, f"could not launch {disp_name}: {exc}", disp_name

    # 8. Executable on PATH
    exe = shutil.which(lookup_name) or shutil.which(lookup_name + ".exe") or shutil.which(target) or shutil.which(target + ".exe")
    if exe:
        try:
            subprocess.Popen([exe], creationflags=subprocess.DETACHED_PROCESS)
            return True, "app", target
        except Exception as exc:
            return False, f"could not launch {target}: {exc}", target

    return False, f"could not find app or folder '{target}' on Windows", target


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["clip.exe"],
            input=text.encode("utf-16le"),
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=5,
        )
        return proc.returncode == 0, "" if proc.returncode == 0 else "clip.exe failed"
    except Exception as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Ollama auto-starter
# ---------------------------------------------------------------------------


def is_ollama_running(host: str = "127.0.0.1", port: int = 11434) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.6):
            return True
    except OSError:
        return False


def ensure_ollama_running(wait_s: float = 15.0) -> bool:
    if is_ollama_running():
        return True
    exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama app.exe"
    if exe.is_file():
        try:
            os.startfile(str(exe))
        except Exception:
            pass
    else:
        cli = shutil.which("ollama")
        if cli:
            try:
                subprocess.Popen([cli, "serve"], creationflags=subprocess.CREATE_NO_WINDOW)
            except Exception:
                pass
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if is_ollama_running():
            return True
        time.sleep(0.4)
    return False


# ---------------------------------------------------------------------------
# Local Windows TTS (zero API key, instant cancel)
# ---------------------------------------------------------------------------


class LocalSpeaker:
    """Speaks short replies using Windows built-in SAPI SpeechSynthesizer."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._q: queue.Queue[str | None] = queue.Queue()
        self._enabled = True
        self._speaking_until = 0.0
        self._thread = threading.Thread(target=self._worker, daemon=True, name="freedive-tts")
        self._thread.start()

    @property
    def speaking(self) -> bool:
        with self._lock:
            active = self._proc is not None and self._proc.poll() is None
        return active or (time.monotonic() < self._speaking_until)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)
        if not self._enabled:
            self.stop()

    def speak(self, text: str) -> None:
        clean = (text or "").strip()
        if not self._enabled or not clean:
            return
        self.stop()
        self._q.put(clean[:450])

    def stop(self) -> None:
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None

    def _worker(self) -> None:
        ps_script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            "$s.Rate = 1; "
            "$s.Speak($env:FREEFALL_TTS_TEXT)"
        )
        while True:
            text = self._q.get()
            if text is None:
                break
            if not self._enabled:
                continue
            env = os.environ.copy()
            env["FREEFALL_TTS_TEXT"] = text
            try:
                proc = subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                with self._lock:
                    self._proc = proc
                proc.wait()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._proc = None
                # 0.45s acoustic cooldown so Always-On mic doesn't hear TTS echo
                self._speaking_until = time.monotonic() + 0.45


# ---------------------------------------------------------------------------
# Global Push-to-Talk Hotkey + Esc-twice monitor
# ---------------------------------------------------------------------------


def _key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


class PushToTalkMonitor:
    """Polls global hotkey state cleanly without swallowing keyboard input."""

    def __init__(
        self,
        hotkey: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_double_esc: Callable[[], None] | None = None,
    ) -> None:
        self.hotkey = hotkey
        self.on_start = on_start
        self.on_stop = on_stop
        self.on_double_esc = on_double_esc
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False
        self._held_since = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="freefall-ptt")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()

    def _combo_pressed(self) -> bool:
        hk = self.hotkey.lower()
        if hk == "ctrl+shift+space":
            return _key_down(VK_CONTROL) and _key_down(VK_SHIFT) and _key_down(VK_SPACE)
        if hk == "alt+space":
            return _key_down(VK_MENU) and _key_down(VK_SPACE)
        # default: ctrl+space (without Alt)
        return _key_down(VK_CONTROL) and _key_down(VK_SPACE) and not _key_down(VK_MENU)

    def _loop(self) -> None:
        esc_was_down = False
        last_esc_t = 0.0
        while not self._stop_evt.is_set():
            now = time.monotonic()
            # Double-Esc kill switch (even while idle/listening/speaking)
            esc_down = _key_down(VK_ESCAPE)
            if esc_down and not esc_was_down:
                if now - last_esc_t <= 0.85:
                    last_esc_t = 0.0
                    if self.on_double_esc:
                        try:
                            self.on_double_esc()
                        except Exception:
                            pass
                else:
                    last_esc_t = now
            esc_was_down = esc_down

            pressed = self._combo_pressed()
            if pressed:
                if not self._active:
                    if self._held_since == 0.0:
                        self._held_since = now
                    elif now - self._held_since >= 0.14:
                        self._active = True
                        try:
                            self.on_start()
                        except Exception:
                            pass
            else:
                self._held_since = 0.0
                if self._active:
                    self._active = False
                    try:
                        self.on_stop()
                    except Exception:
                        pass
            time.sleep(0.03)


# ---------------------------------------------------------------------------
# Live Microphone Recorder with real-time RMS level
# ---------------------------------------------------------------------------


class MicRecorder:
    """Records 16 kHz mono PCM16 audio while push-to-talk is held."""

    def __init__(self, on_level: Callable[[float], None] | None = None, rate: int = 16000) -> None:
        self.on_level = on_level
        self.rate = rate
        self._chunks: list[bytes] = []
        self._stream = None
        self._lock = threading.Lock()
        self._recording = False

    @property
    def recording(self) -> bool:
        return self._recording

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if self._recording:
                return True, ""
            try:
                import numpy as np
                import sounddevice as sd
            except Exception as exc:
                return False, f"Microphone library unavailable: {exc}"

            self._chunks = []

            def _cb(indata, frames, time_info, status):
                pcm = bytes(indata)
                self._chunks.append(pcm)
                if self.on_level:
                    try:
                        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                        rms = float(math.sqrt(float(np.mean(samples * samples)))) if samples.size else 0.0
                        level = min(1.0, rms * 9.0)
                        self.on_level(level)
                    except Exception:
                        pass

            try:
                self._stream = sd.RawInputStream(
                    samplerate=self.rate,
                    channels=1,
                    dtype="int16",
                    blocksize=1024,
                    callback=_cb,
                )
                self._stream.start()
                self._recording = True
                return True, ""
            except Exception as exc:
                self._stream = None
                self._recording = False
                return False, f"Could not open microphone: {exc}"

    def stop(self) -> bytes:
        with self._lock:
            self._recording = False
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if self.on_level:
            try:
                self.on_level(0.0)
            except Exception:
                pass
        return b"".join(self._chunks)


# ---------------------------------------------------------------------------
# Always-On Hands-Free Voice Activity Detector (VAD)
# ---------------------------------------------------------------------------


class ContinuousVoiceMonitor:
    """Always-on hands-free listener using lightweight adaptive RMS voice activity detection."""

    def __init__(
        self,
        *,
        on_utterance: Callable[[bytes, int], None],
        on_speech_start: Callable[[], None] | None = None,
        on_level: Callable[[float], None] | None = None,
        should_pause: Callable[[], bool] | None = None,
        rate: int = 16000,
    ) -> None:
        self.on_utterance = on_utterance
        self.on_speech_start = on_speech_start
        self.on_level = on_level
        self.should_pause = should_pause
        self.rate = rate
        self._stream = None
        self._lock = threading.Lock()
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if self._running:
                return True, ""
            try:
                import collections
                import numpy as np
                import sounddevice as sd
            except Exception as exc:
                return False, f"Microphone library unavailable: {exc}"

            block = 1024  # ~64ms at 16 kHz
            pre_buf: collections.deque[bytes] = collections.deque(maxlen=7)  # ~0.45s pre-roll
            speech_chunks: list[bytes] = []
            in_speech = False
            silence_blocks = 0
            noise_floor = 0.012
            max_blocks = int(12.0 * self.rate / block)

            def _cb(indata, frames, time_info, status):
                nonlocal in_speech, silence_blocks, noise_floor, speech_chunks
                if not self._running:
                    return
                if self.should_pause and self.should_pause():
                    if in_speech:
                        in_speech = False
                        speech_chunks = []
                        silence_blocks = 0
                    pre_buf.clear()
                    return

                pcm = bytes(indata)
                try:
                    samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
                    rms = float(math.sqrt(float(np.mean(samples * samples)))) if samples.size else 0.0
                except Exception:
                    rms = 0.0

                if self.on_level:
                    try:
                        self.on_level(min(1.0, rms * 9.0))
                    except Exception:
                        pass

                thresh = max(0.022, min(0.09, noise_floor * 2.8))
                if not in_speech:
                    # Slowly track ambient room noise floor when quiet
                    noise_floor = noise_floor * 0.96 + min(rms, 0.04) * 0.04
                    pre_buf.append(pcm)
                    if rms >= thresh:
                        in_speech = True
                        silence_blocks = 0
                        speech_chunks = list(pre_buf)
                        pre_buf.clear()
                        if self.on_speech_start:
                            try:
                                self.on_speech_start()
                            except Exception:
                                pass
                else:
                    speech_chunks.append(pcm)
                    if rms < thresh * 0.65:
                        silence_blocks += 1
                    else:
                        silence_blocks = 0
                    # End of utterance after ~1.05s silence (16 blocks) or 12s max
                    if silence_blocks >= 16 or len(speech_chunks) >= max_blocks:
                        audio = b"".join(speech_chunks)
                        in_speech = False
                        speech_chunks = []
                        silence_blocks = 0
                        # Require at least ~0.45s of captured audio
                        if len(audio) >= int(self.rate * 2 * 0.45):
                            try:
                                self.on_utterance(audio, self.rate)
                            except Exception:
                                pass

            try:
                self._stream = sd.RawInputStream(
                    samplerate=self.rate,
                    channels=1,
                    dtype="int16",
                    blocksize=block,
                    callback=_cb,
                )
                self._stream.start()
                self._running = True
                return True, ""
            except Exception as exc:
                self._stream = None
                self._running = False
                return False, f"Could not open microphone: {exc}"

    def stop(self) -> None:
        with self._lock:
            self._running = False
            stream = self._stream
            self._stream = None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        if self.on_level:
            try:
                self.on_level(0.0)
            except Exception:
                pass


def set_windows_autostart(enabled: bool) -> tuple[bool, str]:
    """Enable or disable starting FreeDive automatically on Windows sign-in (HKCU Run key)."""
    try:
        import sys
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                cmd = f'"{sys.executable}" -m freedive'
                winreg.SetValueEx(k, "FreeDive", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, "FreeDive")
                except FileNotFoundError:
                    pass
        return True, ""
    except Exception as exc:
        return False, str(exc)
