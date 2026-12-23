"""Persistent user settings for the FreeDive Windows desktop app."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

SETTINGS_PATH = Path.home() / ".freedive" / "settings.json"

PROVIDER_PRESETS = [
    ("Local Ollama — Qwen3-VL 8B Instruct (Smartest Local, GPU — Recommended)", "ollama:qwen3-vl:8b-instruct"),
    ("Local Ollama — Qwen3-VL 4B Instruct (Balanced Local, GPU)", "ollama:qwen3-vl:4b-instruct"),
    ("Local Ollama — Qwen3-VL 2B Instruct (Fastest Local, GPU)", "ollama:qwen3-vl:2b-instruct"),
    ("Google Gemini — 3.1 Flash Lite (Fastest ~1s, Free Key)", "gemini:gemini-3.1-flash-lite"),
    ("OpenRouter — Claude Haiku 5.5 (Fast ~1.5s)", "openrouter:anthropic/claude-haiku-5.5"),
    ("OpenRouter — Gemini 3.1 Flash Lite", "openrouter:google/gemini-3.1-flash-lite"),
    ("OpenAI — GPT-5.4 Mini", "openai:gpt-5.4-mini"),
    ("Anthropic — Claude Haiku 5.5", "anthropic:claude-haiku-5-5"),
    ("Offline Demo (No AI model)", "fake:demo"),
]

STT_PRESETS = [
    ("Whisper Small (Fast, 99 langs, Local)", "whisper:small"),
    ("Whisper Turbo (High accuracy, Local)", "whisper:turbo"),
    ("OpenAI Transcribe (Needs OPENAI_API_KEY)", "openai:gpt-4o-mini-transcribe"),
]

HOTKEY_PRESETS = [
    ("Ctrl+Space", "ctrl+space"),
    ("Ctrl+Shift+Space", "ctrl+shift+space"),
    ("Alt+Space", "alt+space"),
]

LANGUAGE_PRESETS = [
    ("English (en)", "en"),
    ("العربية — Arabic (ar)", "ar"),
    ("Auto-detect (99 languages)", "auto"),
    ("Français — French (fr)", "fr"),
    ("Español — Spanish (es)", "es"),
    ("Deutsch — German (de)", "de"),
    ("Türkçe — Turkish (tr)", "tr"),
    ("Русский — Russian (ru)", "ru"),
    ("Português — Portuguese (pt)", "pt"),
    ("हिन्दी — Hindi (hi)", "hi"),
    ("中文 — Chinese (zh)", "zh"),
    ("日本語 — Japanese (ja)", "ja"),
    ("한국어 — Korean (ko)", "ko"),
]

LANGUAGE_NAMES: dict[str, str] = {
    "auto": "Auto-detect",
    "en": "English",
    "ar": "Arabic",
    "fr": "French",
    "es": "Spanish",
    "de": "German",
    "tr": "Turkish",
    "ru": "Russian",
    "pt": "Portuguese",
    "hi": "Hindi",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
}


def language_short(code: str) -> str:
    c = (code or "auto").strip().lower()
    return "AUTO" if c in ("", "auto") else c.upper()


def language_display(code: str) -> str:
    c = (code or "auto").strip().lower()
    for label, preset_code in LANGUAGE_PRESETS:
        if preset_code == c:
            return label
    return c.upper()

KEY_ENV_MAP = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
}


@dataclass
class AppSettings:
    provider: str = "ollama:qwen3-vl:8b-instruct"
    decider: str = "local"
    stt: str = "whisper:small"
    stt_language: str = "en"
    mode: str = "background"  # background | drive | guide | dry-run
    hotkey: str = "ctrl+space"
    speak_replies: bool = True
    show_companion: bool = True
    confirmations: bool = False
    always_on_mic: bool = False
    wake_word_only: bool = False
    auto_start: bool = False
    gemini_boost: bool = True
    max_edge: int = 512
    api_keys: dict[str, str] = field(default_factory=dict)

    def apply_env(self) -> None:
        for vendor, key in self.api_keys.items():
            env_name = KEY_ENV_MAP.get(vendor.lower())
            if env_name and key.strip():
                os.environ[env_name] = key.strip()

    def provider_vendor(self) -> str:
        return self.provider.split(":", 1)[0].strip().lower()


def load_settings() -> AppSettings:
    try:
        legacy = Path.home() / ".freefall" / "win_app_settings.json"
        src_path = SETTINGS_PATH if SETTINGS_PATH.is_file() else (legacy if legacy.is_file() else None)
        if src_path is not None:
            raw = json.loads(src_path.read_text(encoding="utf-8"))
            known = {f for f in AppSettings.__dataclass_fields__}
            filtered = {k: v for k, v in raw.items() if k in known}
            s = AppSettings(**filtered)
            # Auto-upgrade the broken thinking-only tag to the fast non-thinking instruct variant
            if s.provider.strip() == "ollama:qwen3-vl:4b":
                s.provider = "ollama:qwen3-vl:4b-instruct"
                save_settings(s)
            s.apply_env()
            return s
    except Exception:
        pass
    s = AppSettings()
    s.apply_env()
    return s


def save_settings(settings: AppSettings) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    settings.apply_env()
