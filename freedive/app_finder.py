"""Autonomous Windows App, Executable, Shortcut, and File Discovery Engine.

Zero hardcoded app paths: discovers installed software and user files dynamically from:
1. Windows Start Apps (`Get-StartApps` -> `shell:AppsFolder\\<AppID>`) — Office, Store, UWP, Win32
2. Windows Registry `App Paths` (`HKLM` & `HKCU`) — every registered Windows `.exe`
3. Start Menu & Desktop `.lnk` shortcuts (user + all-users)
4. Program Files / Program Files (x86) / %LOCALAPPDATA%\\Programs shallow `.exe` scan
5. User folders (Desktop, Documents, Downloads, Pictures, Music, Videos) for files & folders
"""

from __future__ import annotations

import difflib
import glob
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_VENDOR_PREFIXES = (
    "microsoft ",
    "ms ",
    "google ",
    "adobe ",
    "epic ",
    "the ",
    "my ",
    "app ",
)
_NOISE_EXE_RE = re.compile(
    r"(?:unins|setup|install|update|updater|crash|helper|service|daemon|agent|launcher_helper|"
    r"redist|vcredist|report|elevat|broker|watchdog|background|shim)",
    re.I,
)


@dataclass
class DiscoveredItem:
    name: str
    target: str
    kind: str  # "startapp" | "lnk" | "exe" | "file" | "folder"
    priority: int  # higher = preferred on tie


class AutonomousAppFinder:
    """Self-discovering Windows index with fuzzy matching — no hardcoded app paths required."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._apps: list[DiscoveredItem] = []
        self._indexed_at = 0.0
        self._indexing = False

    def warm_async(self) -> None:
        threading.Thread(target=self.ensure_indexed, daemon=True, name="freedive-app-index").start()

    def ensure_indexed(self, force: bool = False) -> list[DiscoveredItem]:
        now = time.monotonic()
        with self._lock:
            if not force and self._apps and (now - self._indexed_at) < 300.0:
                return list(self._apps)
            if self._indexing and self._apps:
                return list(self._apps)
            self._indexing = True

        items: list[DiscoveredItem] = []
        seen_targets: set[str] = set()

        def _add(name: str, target: str, kind: str, priority: int) -> None:
            k = f"{kind}:{target.lower()}"
            if name and target and k not in seen_targets:
                seen_targets.add(k)
                items.append(DiscoveredItem(name=name.strip(), target=target.strip(), kind=kind, priority=priority))

        # 1. Start Menu & Desktop `.lnk` shortcuts (fast, clean display names)
        shortcut_roots = [
            (Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs", True),
            (Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs", True),
            (Path.home() / "Desktop", False),
            (Path(r"C:\Users\Public\Desktop"), False),
        ]
        for root, recursive in shortcut_roots:
            try:
                if not root.is_dir():
                    continue
                pat = str(root / "**" / "*.lnk") if recursive else str(root / "*.lnk")
                for lnk in glob.glob(pat, recursive=recursive):
                    stem = Path(lnk).stem
                    if not _NOISE_EXE_RE.search(stem):
                        _add(stem, lnk, "lnk", 10)
            except OSError:
                continue

        # 2. Windows Start Apps (Get-StartApps -> shell:AppsFolder\AppID — covers ALL Office/UWP/Store/Win32 apps!)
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
            for ln in (proc.stdout or "").splitlines():
                if "\t" in ln:
                    nm, aid = ln.split("\t", 1)
                    nm, aid = nm.strip(), aid.strip()
                    if nm and aid and not _NOISE_EXE_RE.search(nm):
                        _add(nm, f"shell:AppsFolder\\{aid}", "startapp", 9)
        except Exception:
            pass

        # 3. Windows Registry App Paths (HKLM & HKCU — every app registered with ShellExecute!)
        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths") as key:
                        count = winreg.QueryInfoKey(key)[0]
                        for i in range(count):
                            sub = winreg.EnumKey(key, i)
                            try:
                                with winreg.OpenKey(key, sub) as sk:
                                    exe_path, _ = winreg.QueryValueEx(sk, "")
                                    exe_path = str(exe_path).strip().strip('"')
                                    if exe_path and Path(exe_path).is_file():
                                        stem = Path(sub).stem
                                        _add(stem, exe_path, "exe", 8)
                            except Exception:
                                continue
                except Exception:
                    continue
        except Exception:
            pass

        # 4. Shallow scan of Program Files / LocalAppData\Programs (finds portable/unregistered EXEs automatically!)
        prog_roots = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs",
        ]
        for root in prog_roots:
            if not root.is_dir():
                continue
            try:
                for entry in root.iterdir():
                    if not entry.is_dir():
                        continue
                    # Depth 1 & 2 inside each app folder (fast: ~120ms total)
                    esc_entry = glob.escape(str(entry))
                    for pattern in ("*.exe", "*\\*.exe"):
                        for exe in glob.glob(esc_entry + "\\" + pattern):
                            stem = Path(exe).stem
                            if len(stem) >= 3 and not _NOISE_EXE_RE.search(stem):
                                _add(stem, exe, "exe", 5)
                                if entry.name.lower() != stem.lower():
                                    _add(entry.name, exe, "exe", 4)
            except Exception:
                continue

        with self._lock:
            self._apps = items
            self._indexed_at = time.monotonic()
            self._indexing = False
            return list(self._apps)

    @staticmethod
    def _clean(s: str) -> str:
        low = re.sub(r"\s+", " ", (s or "").lower().strip())
        # Strip articles & vendor prefixes iteratively ("the microsoft word" -> "word")
        changed = True
        while changed:
            changed = False
            for pref in ("the ", "my ", *_VENDOR_PREFIXES):
                if low.startswith(pref):
                    low = low[len(pref):].strip()
                    changed = True
        return low

    @classmethod
    def _score(cls, query: str, candidate: str) -> float:
        q_raw = re.sub(r"\s+", " ", query.lower().strip())
        c_raw = re.sub(r"\s+", " ", candidate.lower().strip())
        if not q_raw or not c_raw:
            return 0.0
        if q_raw == c_raw:
            return 1.0

        q = cls._clean(q_raw)
        c = cls._clean(c_raw)
        if q == c_raw or q == c:
            return 0.96

        qc = re.sub(r"[\s\-_]+", "", q)
        cc = re.sub(r"[\s\-_]+", "", c)
        if qc and qc == cc:
            return 0.94

        q_words = [w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 1]
        c_words = [w for w in re.findall(r"[a-z0-9]+", c) if len(w) > 1]
        if q_words and c_words:
            if all(w in c_words for w in q_words):
                return 0.89 - 0.02 * max(0, len(c_words) - len(q_words))
            if all(w in q_words for w in c_words):
                # Penalize extra query words strongly so "Job Application Portal" never false-matches "Portal"
                extra = max(0, len(q_words) - len(c_words))
                if len(c_words) >= 2 or extra <= 1:
                    return 0.85 - 0.10 * extra

        if len(qc) >= 4 and qc in cc:
            return 0.80

        # Fuzzy phonetic/typo tolerance (e.g., "antigravty", "microsft word", "orcaslcr")
        if len(qc) >= 4 and len(cc) >= 4:
            ratio = difflib.SequenceMatcher(None, qc, cc).ratio()
            if ratio >= 0.82:
                return 0.72 + (ratio - 0.82) * 0.8
        return 0.0

    def find_app(self, query: str) -> DiscoveredItem | None:
        apps = self.ensure_indexed()
        best: tuple[float, int, DiscoveredItem] | None = None
        for item in apps:
            sc = self._score(query, item.name)
            if sc >= 0.76:
                key = (round(sc, 3), item.priority)
                if best is None or key > (best[0], best[1]):
                    best = (key[0], key[1], item)
        return best[2] if best else None

    def find_user_file(self, query: str) -> DiscoveredItem | None:
        """Dynamically search Desktop, Documents, Downloads for a user file or folder matching `query`."""
        q = (query or "").strip()
        if not q or len(q) < 2:
            return None
        home = Path.home()
        roots = [home / "Desktop", home / "Documents", home / "Downloads"]
        best: tuple[float, DiscoveredItem] | None = None
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for p in root.iterdir():
                    if p.name.startswith("."):
                        continue
                    sc = max(self._score(q, p.name), self._score(q, p.stem))
                    if sc >= 0.76 and (best is None or sc > best[0]):
                        kind = "folder" if p.is_dir() else "file"
                        best = (sc, DiscoveredItem(name=p.name, target=str(p), kind=kind, priority=6))
            except Exception:
                continue
        return best[1] if best else None

    def search_catalog(self, query: str, limit: int = 8) -> list[DiscoveredItem]:
        """Return top matching apps/files for a query (useful for agent self-discovery)."""
        apps = self.ensure_indexed()
        scored: list[tuple[float, int, DiscoveredItem]] = []
        for item in apps:
            sc = self._score(query, item.name)
            if sc >= 0.55:
                scored.append((sc, item.priority, item))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [it for _, _, it in scored[:limit]]

    def launch(self, query: str) -> tuple[bool, str, str]:
        """Autonomously find and open any installed app, folder, or user file by name."""
        hit = self.find_app(query)
        if hit is not None:
            try:
                os.startfile(hit.target)
                return True, hit.kind, hit.name
            except Exception as exc:
                return False, f"could not launch {hit.name}: {exc}", hit.name

        # Fallback: PATH executable
        exe = shutil.which(query) or shutil.which(query + ".exe")
        if exe:
            try:
                subprocess.Popen([exe], creationflags=subprocess.DETACHED_PROCESS)
                return True, "exe", Path(exe).stem
            except Exception as exc:
                return False, f"could not launch {query}: {exc}", query

        # Fallback: user file or folder on Desktop / Documents / Downloads
        fhit = self.find_user_file(query)
        if fhit is not None:
            try:
                os.startfile(fhit.target)
                return True, fhit.kind, fhit.name
            except Exception as exc:
                return False, f"could not open {fhit.name}: {exc}", fhit.name

        return False, f"could not find '{query}' on this PC", query


APP_FINDER = AutonomousAppFinder()
