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
    # Subtle emerald highlight dot
    draw.ellipse([25 * s, 25 * s, 35 * s, 35 * s], fill="#86EFAC")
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

_WINDOWS_SETTINGS_PAGES: dict[str, str] = {
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "sound settings": "ms-settings:sound",
    "audio settings": "ms-settings:sound",
    "volume settings": "ms-settings:sound",
    "display settings": "ms-settings:display",
    "bluetooth settings": "ms-settings:bluetooth",
    "wifi settings": "ms-settings:network-wifi",
    "wi-fi settings": "ms-settings:network-wifi",
    "network settings": "ms-settings:network",
    "default apps": "ms-settings:defaultapps",
    "chrome settings": "chrome://settings",
    "search engine settings": "chrome://settings/search",
}

_KNOWN_WEBSITES: dict[str, str] = {
    "youtube": "https://www.youtube.com",
    "google": "https://www.google.com",
    "google maps": "https://www.google.com/maps",
    "maps": "https://www.google.com/maps",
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
    "tradingview": "https://www.tradingview.com",
    "human benchmark": "https://humanbenchmark.com",
}

_DOMAIN_RE = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|org|net|io|dev|ai|app|co|edu|gov|gg|me|tv|uk|de|fr|es|jp|ca|au|in|run|xyz|so|sh)(?:/.*)?$",
    re.I,
)


def resolve_youtube_first_video(
    query: str,
    timeout_s: float = 4.0,
    *,
    latest: bool = False,
    start_seconds: int = 0,
) -> str:
    """Resolve the top (or latest) YouTube watch URL for `query`, with optional `&t=<sec>s` start offset."""
    from urllib.parse import quote_plus

    q = (query or "").strip()
    sp = "&sp=CAI%253D" if latest else ""  # YouTube sort by Upload Date
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}{sp}"
    if not q:
        return "https://www.youtube.com"
    try:
        import httpx

        resp = httpx.get(
            search_url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout_s,
            follow_redirects=True,
        )
        if resp.status_code == 200 and resp.text:
            m = re.search(r'"videoRenderer"\s*:\s*\{\s*"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"', resp.text)
            if not m:
                m = re.search(r'"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"', resp.text)
            if m:
                t_suffix = f"&t={int(start_seconds)}s" if int(start_seconds) > 0 else ""
                return f"https://www.youtube.com/watch?v={m.group(1)}{t_suffix}"
    except Exception:
        pass
    return search_url


def find_installed_app(name: str) -> bool:
    """Dynamically check if `name` matches any website, Windows settings URI, app, EXE, shortcut, or user file."""
    from .app_finder import APP_FINDER

    low = (name or "").strip().lower()
    if not low:
        return False
    if low in _WINDOWS_SETTINGS_PAGES or low in _KNOWN_WEBSITES or low in _KNOWN_FOLDERS:
        return True
    if low in ("dialer", "phone dialer", "phone"):
        return True
    if low.startswith(("ms-settings:", "chrome://", "edge://", "tel:", "ms-phone:", "mailto:")):
        return True
    if APP_FINDER.find_app(name) is not None:
        return True
    if shutil.which(name) or shutil.which(name + ".exe"):
        return True
    if APP_FINDER.find_user_file(name) is not None:
        return True
    return False


_CHROME_EXE_CACHE: str | None = None


def find_chrome_exe() -> str | None:
    """Dynamically locate Google Chrome executable on Windows (Registry App Paths -> PATH -> install dirs)."""
    global _CHROME_EXE_CACHE
    if _CHROME_EXE_CACHE is not None:
        return _CHROME_EXE_CACHE or None
    try:
        import winreg

        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    p = str(val).strip().strip('"')
                    if p and Path(p).is_file():
                        _CHROME_EXE_CACHE = p
                        return p
            except Exception:
                continue
    except Exception:
        pass
    exe = shutil.which("chrome") or shutil.which("chrome.exe")
    if exe and Path(exe).is_file():
        _CHROME_EXE_CACHE = exe
        return exe
    for base in (
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LOCALAPPDATA", ""),
    ):
        cand = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        if cand.is_file():
            _CHROME_EXE_CACHE = str(cand)
            return str(cand)
    _CHROME_EXE_CACHE = ""
    return None


_CHROME_PROFILE_CACHE: str | None = None


def _chrome_last_profile() -> str:
    """Read Chrome's last_used profile name from Local State so Chrome never blocks on the profile picker."""
    global _CHROME_PROFILE_CACHE
    if _CHROME_PROFILE_CACHE is not None:
        return _CHROME_PROFILE_CACHE
    try:
        ls_path = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data" / "Local State"
        if ls_path.is_file():
            import json as _json

            data = _json.loads(ls_path.read_text(encoding="utf-8"))
            prof = str((data.get("profile") or {}).get("last_used") or "").strip()
            if prof:
                _CHROME_PROFILE_CACHE = prof
                return prof
    except Exception:
        pass
    _CHROME_PROFILE_CACHE = ""
    return ""


def open_url_in_chrome(url: str) -> None:
    """Open an http/https URL directly in Google Chrome's active profile (bypassing Avast & profile picker)."""
    chrome = find_chrome_exe()
    if chrome:
        args = [chrome]
        prof = _chrome_last_profile()
        if prof:
            args.append(f"--profile-directory={prof}")
        args.append(url)
        subprocess.Popen(args, creationflags=subprocess.DETACHED_PROCESS)
    else:
        os.startfile(url)


def open_target(raw: str) -> tuple[bool, str, str]:
    """Autonomously open ANY app, website, folder, or user file on Windows (zero hardcoded app paths!).

    Returns (ok, kind_or_error, opened_label).
    """
    from .app_finder import APP_FINDER

    target = (raw or "").strip().rstrip(".")
    if not target:
        return False, "empty target", ""

    low = target.lower()

    # 1. Explicit web / Chrome / Windows settings / phone / app protocol links
    _OS_SCHEMES = (
        "mailto:", "ms-settings:", "ms-phone:", "ms-clock:", "ms-screenclip:",
        "ms-availablenetworks:", "ms-windows-store:", "tel:", "spotify:", "discord:", "steam:", "whatsapp:",
    )
    if low.startswith(("https://", "http://", "chrome://", "edge://")) or low.startswith(_OS_SCHEMES):
        try:
            if low.startswith(_OS_SCHEMES):
                os.startfile(target)
                return True, "app" if not low.startswith("mailto:") else "draft", target
            if low.startswith("edge://"):
                edge = shutil.which("msedge") or shutil.which("msedge.exe")
                if edge:
                    subprocess.Popen([edge, target], creationflags=subprocess.DETACHED_PROCESS)
                else:
                    os.startfile(target)
                return True, "url", target
            if low.startswith("chrome://") and not find_chrome_exe():
                return False, "Google Chrome is not installed", target
            open_url_in_chrome(target)
            return True, "url", target
        except Exception as exc:
            return False, f"could not open link: {exc}", target

    # 1b. Named Windows/Chrome Settings shortcuts ("sound settings", "chrome settings", etc.)
    if low in _WINDOWS_SETTINGS_PAGES:
        return open_target(_WINDOWS_SETTINGS_PAGES[low])

    # 1c. Phone / Dialer helper
    if low in ("dialer", "phone dialer", "phone"):
        pl = APP_FINDER.find_app("Phone Link")
        if pl is not None:
            return APP_FINDER.launch("Phone Link")
        d_exe = shutil.which("dialer.exe")
        if d_exe:
            try:
                subprocess.Popen([d_exe], creationflags=subprocess.DETACHED_PROCESS)
                return True, "app", "Phone Dialer"
            except Exception:
                pass
        try:
            os.startfile("ms-phone:")
            return True, "app", "Phone Link"
        except Exception as exc:
            return False, f"could not open dialer: {exc}", "Dialer"

    # 2. Bare domain like github.com or youtube.com/watch
    if " " not in target and _DOMAIN_RE.match(target):
        url = "https://" + target
        try:
            open_url_in_chrome(url)
            return True, "url", url
        except Exception as exc:
            return False, f"could not open {url}: {exc}", url

    # 3. Well-known web destinations ("YouTube", "Gmail", "GitHub")
    if low in _KNOWN_WEBSITES:
        url = _KNOWN_WEBSITES[low]
        try:
            open_url_in_chrome(url)
            return True, "url", target
        except Exception as exc:
            return False, f"could not open {url}: {exc}", target

    # 4. Known user folders ("Downloads", "the Desktop folder", etc.)
    cleaned_folder = re.sub(r"^(?:the\s+)?(.+?)(?:\s+folder)?$", r"\1", low).strip()
    if cleaned_folder in _KNOWN_FOLDERS:
        folder = _KNOWN_FOLDERS[cleaned_folder]()
        if folder.exists():
            os.startfile(str(folder))
            return True, "folder", str(folder)

    # 5. Existing explicit file/folder path
    if ":" in target or "\\" in target:
        try:
            p = Path(target)
            if p.exists():
                os.startfile(target)
                return True, "folder" if p.is_dir() else "app", p.name or target
        except OSError:
            pass

    # 6. Autonomous Windows Discovery (Start Menu, Get-StartApps, Registry App Paths, Program Files, PATH, User files)
    return APP_FINDER.launch(target)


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


def read_clipboard() -> str:
    """Read current Unicode text from the Windows clipboard cleanly via PowerShell Get-Clipboard."""
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", "Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=4,
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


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
    """Speaks short replies using Windows built-in SAPI SpeechSynthesizer with zero-gap VAD echo guard."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._q: queue.Queue[str | None] = queue.Queue()
        self._enabled = True
        self._speaking_until = 0.0
        self._pending = 0
        self._last_spoken_text = ""
        self._last_spoken_t = 0.0
        self._thread = threading.Thread(target=self._worker, daemon=True, name="freedive-tts")
        self._thread.start()

    @property
    def speaking(self) -> bool:
        with self._lock:
            active = (self._proc is not None and self._proc.poll() is None) or self._pending > 0
            until = self._speaking_until
        return active or (time.monotonic() < until)

    def is_recent_echo(self, heard: str, window_s: float = 5.0) -> bool:
        """Return True if `heard` closely matches text FreeDive just spoke aloud."""
        with self._lock:
            last_txt = self._last_spoken_text
            last_t = self._last_spoken_t
        if not last_txt or (time.monotonic() - last_t) > window_s:
            return False
        h_words = set(re.findall(r"[a-z0-9]+", (heard or "").lower()))
        s_words = set(re.findall(r"[a-z0-9]+", last_txt.lower()))
        if not h_words or not s_words:
            return False
        overlap = len(h_words & s_words) / max(1, len(h_words))
        return overlap >= 0.65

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
        with self._lock:
            self._pending += 1
            # Immediately shield VAD during the 400-800ms PowerShell/SAPI startup window!
            self._speaking_until = max(self._speaking_until, time.monotonic() + 1.4)
            self._last_spoken_text = clean[:450]
            self._last_spoken_t = time.monotonic()
        self._q.put(clean[:450])

    def stop(self) -> None:
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._pending = 0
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
            "$s.Speak($env:FREEDIVE_TTS_TEXT)"
        )
        while True:
            text = self._q.get()
            if text is None:
                break
            if not self._enabled:
                with self._lock:
                    self._pending = max(0, self._pending - 1)
                continue
            env = os.environ.copy()
            env["FREEDIVE_TTS_TEXT"] = text
            try:
                proc = subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                with self._lock:
                    self._proc = proc
                    self._last_spoken_text = text
                    self._last_spoken_t = time.monotonic()
                proc.wait()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._proc = None
                    self._pending = max(0, self._pending - 1)
                    self._last_spoken_t = time.monotonic()
                    # 0.85s acoustic cooldown so Always-On mic never hears speaker tail echo
                    self._speaking_until = time.monotonic() + 0.85


# ---------------------------------------------------------------------------
# Global Push-to-Talk Hotkey + Esc-twice monitor
# ---------------------------------------------------------------------------


def _key_down(vk: int) -> bool:
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


# Shared timestamp so PhysicalInputOverride ignores FreeDive's own atomic clicks/keystrokes
_AGENT_INJECTING_UNTIL = 0.0
_AGENT_INJECT_LOCK = threading.Lock()


def mark_agent_input(duration_s: float = 0.22) -> None:
    global _AGENT_INJECTING_UNTIL
    until = time.monotonic() + max(0.05, float(duration_s))
    with _AGENT_INJECT_LOCK:
        if until > _AGENT_INJECTING_UNTIL:
            _AGENT_INJECTING_UNTIL = until


def is_agent_injecting() -> bool:
    with _AGENT_INJECT_LOCK:
        return time.monotonic() < _AGENT_INJECTING_UNTIL


_NAMED_COLORS: dict[str, str] = {
    "black": "#0B0E0D",
    "dark": "#111614",
    "dark green": "#0D1A14",
    "emerald": "#22C55E",
    "green": "#22C55E",
    "mint": "#86EFAC",
    "dark gray": "#1F2428",
    "dark grey": "#1F2428",
    "gray": "#374151",
    "grey": "#374151",
    "slate": "#1E293B",
    "charcoal": "#1C1F24",
    "navy": "#0F172A",
    "blue": "#3B82F6",
    "dark blue": "#172554",
    "cyan": "#22D3EE",
    "teal": "#14B8A6",
    "white": "#FFFFFF",
    "off white": "#F0FDF4",
    "yellow": "#FACC15",
    "amber": "#F5B731",
    "gold": "#F59E0B",
    "purple": "#A855F7",
    "dark purple": "#2E1065",
    "pink": "#EC4899",
    "red": "#F43F5E",
    "rose": "#F43F5E",
    "orange": "#FB923C",
}


def parse_color_name(raw: str) -> str | None:
    """Resolve a human color name (e.g. 'dark gray', 'yellow') or #RRGGBB hex string."""
    s = re.sub(r"\s+", " ", (raw or "").strip().lower()).rstrip("?.! ")
    if not s:
        return None
    if re.match(r"^#[0-9a-f]{6}$", s):
        return s.upper()
    if s in _NAMED_COLORS:
        return _NAMED_COLORS[s]
    # Try longest key substring match ("a dark gray color" -> "dark gray")
    for k in sorted(_NAMED_COLORS.keys(), key=len, reverse=True):
        if re.search(rf"\b{re.escape(k)}\b", s):
            return _NAMED_COLORS[k]
    return None


class PhysicalInputOverride:
    """Hook-free human-override monitor: yields agent control instantly on physical mouse/key input."""

    def __init__(
        self,
        *,
        on_override: Callable[[str], None],
        watch_mouse: bool = True,
        watch_keys: bool = True,
        move_threshold_px: int = 44,
    ) -> None:
        self.on_override = on_override
        self.watch_mouse = watch_mouse
        self.watch_keys = watch_keys
        self.move_threshold_px = move_threshold_px
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._triggered = False

    def start(self) -> "PhysicalInputOverride":
        self._stop_evt.clear()
        self._triggered = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="freedive-override")
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop_evt.set()

    def _loop(self) -> None:
        # Grace window after start so releasing Enter/Ctrl+Space doesn't immediately self-pause
        time.sleep(0.35)
        last_x, last_y = get_cursor_pos()
        # Non-modifier printable/control keys to watch for physical override (A-Z, 0-9, Backspace, Tab, Enter)
        watch_vks = [0x01, 0x02, 0x08, 0x09, 0x0D] + list(range(0x30, 0x3A)) + list(range(0x41, 0x5B))
        while not self._stop_evt.is_set() and not self._triggered:
            if is_agent_injecting():
                last_x, last_y = get_cursor_pos()
                time.sleep(0.04)
                continue
            cx, cy = get_cursor_pos()
            if self.watch_mouse and math.hypot(cx - last_x, cy - last_y) >= self.move_threshold_px:
                self._triggered = True
                try:
                    self.on_override("mouse movement")
                except Exception:
                    pass
                return
            last_x, last_y = cx, cy
            if self.watch_keys:
                # Ignore Ctrl+Space / Alt+Space combo (handled by PushToTalkMonitor)
                if not (_key_down(VK_CONTROL) and _key_down(VK_SPACE)):
                    for vk in watch_vks:
                        if _key_down(vk):
                            self._triggered = True
                            reason = "mouse click" if vk in (0x01, 0x02) else "keyboard input"
                            try:
                                self.on_override(reason)
                            except Exception:
                                pass
                            return
            time.sleep(0.035)


class PushToTalkMonitor:
    """Polls global hotkey state cleanly without swallowing keyboard input."""

    def __init__(
        self,
        hotkey: str,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_double_esc: Callable[[], None] | None = None,
        is_busy: Callable[[], bool] | None = None,
        on_panic_stop: Callable[[], None] | None = None,
    ) -> None:
        self.hotkey = hotkey
        self.on_start = on_start
        self.on_stop = on_stop
        self.on_double_esc = on_double_esc
        self.is_busy = is_busy
        self.on_panic_stop = on_panic_stop
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active = False
        self._held_since = 0.0
        self._panic_swallowed = False

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="freedive-ptt")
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
            # Double-Esc kill switch within 1.0s (even while idle/listening/speaking)
            esc_down = _key_down(VK_ESCAPE)
            if esc_down and not esc_was_down:
                if now - last_esc_t <= 1.0:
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
                # Pressing the talk shortcut while FreeDive is actively executing acts as instant panic stop!
                if not self._active and not self._panic_swallowed and self.is_busy and self.is_busy():
                    self._panic_swallowed = True
                    if self.on_panic_stop:
                        try:
                            self.on_panic_stop()
                        except Exception:
                            pass
                elif not self._active and not self._panic_swallowed:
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
                self._panic_swallowed = False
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
            onset_blocks = 0
            voiced_blocks = 0
            silence_blocks = 0
            noise_floor = 0.012
            max_blocks = int(12.0 * self.rate / block)

            def _cb(indata, frames, time_info, status):
                nonlocal in_speech, onset_blocks, voiced_blocks, silence_blocks, noise_floor, speech_chunks
                if not self._running:
                    return
                if self.should_pause and self.should_pause():
                    if in_speech:
                        in_speech = False
                        speech_chunks = []
                        silence_blocks = 0
                    onset_blocks = 0
                    voiced_blocks = 0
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

                thresh = max(0.032, min(0.11, noise_floor * 3.2))
                if not in_speech:
                    # Slowly track ambient room noise floor when quiet
                    if rms < thresh:
                        noise_floor = noise_floor * 0.96 + min(rms, 0.04) * 0.04
                        onset_blocks = 0
                    else:
                        onset_blocks += 1
                    pre_buf.append(pcm)
                    # Require >= 3 consecutive voiced blocks (~192ms) so single keyboard clacks/coughs never trigger!
                    if onset_blocks >= 3:
                        in_speech = True
                        silence_blocks = 0
                        voiced_blocks = onset_blocks
                        onset_blocks = 0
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
                        voiced_blocks += 1
                    # End of utterance after ~1.05s silence (16 blocks) or 12s max
                    if silence_blocks >= 16 or len(speech_chunks) >= max_blocks:
                        audio = b"".join(speech_chunks)
                        vb = voiced_blocks
                        in_speech = False
                        speech_chunks = []
                        silence_blocks = 0
                        voiced_blocks = 0
                        # Require >= 4 voiced blocks (~256ms real speech) AND >= 0.45s captured audio
                        if vb >= 4 and len(audio) >= int(self.rate * 2 * 0.45):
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
