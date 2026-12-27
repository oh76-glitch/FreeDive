"""FreeDive for Windows — Desktop Popover, System Tray, Push-to-Talk, and Companion App."""

from __future__ import annotations

import re
import threading
import time
import tkinter as tk
from tkinter import ttk
from typing import Any

import pystray

from .config_store import (
    CURSOR_SPEED_PRESETS,
    HOTKEY_PRESETS,
    KEY_ENV_MAP,
    PROVIDER_PRESETS,
    STT_PRESETS,
    AppSettings,
    load_settings,
    save_settings,
)
from .engine import FreeDiveEngine
from .overlay import (
    AMBER,
    CORAL,
    EMERALD,
    PILL_BG,
    PILL_BORDER,
    ROSE,
    TEXT_MUTED,
    TEXT_PRIMARY,
    AnswerToast,
    CompanionOverlay,
    ConfirmPill,
    GuideInkOverlay,
)
from .win_helpers import (
    ContinuousVoiceMonitor,
    LocalSpeaker,
    MicRecorder,
    PushToTalkMonitor,
    create_tray_icon_image,
    ensure_dpi_aware,
    exclude_from_capture,
    focus_hwnd,
    get_foreground_hwnd,
    get_work_area,
    set_windows_autostart,
)

BG_MAIN = "#0D1210"
BG_CARD = "#111815"
BG_FIELD = "#131C18"
BG_SEGMENT = "#0B100E"
BG_SEGMENT_ACTIVE = "#1A2E24"
BORDER = "#1F352A"

MODE_DESC = {
    "background": "Stealth co-pilot: acts with FreeDive's green cursor via UI Automation while your mouse stays yours.",
    "drive": "Hands-on mode: takes direct mouse & keyboard control for apps that ignore Background.",
    "guide": "Co-pilot laser pointer: highlights, circles, and explains on screen without clicking.",
    "dry-run": "Simulation mode: plans and previews every step with zero clicks.",
}


class FreeDiveDesktopApp:
    def __init__(self) -> None:
        ensure_dpi_aware()
        self.settings: AppSettings = load_settings()
        self._task_start_t: float | None = None
        self._settings_open = False
        self._mic_toggled = False
        self._drag_x = 0
        self._drag_y = 0
        self._own_hwnd = 0
        self._last_user_hwnd = 0

        self.root = tk.Tk()
        self.root.title("FreeDive")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=BORDER)

        # Overlays (all excluded from screen capture!)
        self.companion = CompanionOverlay(self.root)
        self.companion.set_enabled(self.settings.show_companion)
        self.companion.set_speed(self.settings.cursor_speed)
        self.guide_ink = GuideInkOverlay(self.root)
        self.toast = AnswerToast(self.root)
        self.confirm_pill = ConfirmPill(self.root)
        self._apply_overlay_style()

        # Local TTS + Microphone + Always-On Hands-Free VAD Monitor
        self._vad_transcribing = False
        self.speaker = LocalSpeaker()
        self.speaker.enabled = self.settings.speak_replies
        self.mic = MicRecorder(on_level=self._on_mic_level)

        # FreeDive Engine (created before VAD so should_pause never races on self.engine!)
        self.engine = FreeDiveEngine(
            self.settings,
            on_state=self._cb_state,
            on_step=self._cb_step,
            on_say=self._cb_say,
            on_fly=self._cb_fly,
            on_draw=self._cb_draw,
            on_log=self._cb_log,
            on_confirm_request=self._cb_confirm,
            on_task_done=self._cb_task_done,
            on_stt_ready=self._cb_stt_ready,
            on_thought=self._cb_thought,
            on_watch_status=self._cb_watch_status,
            on_style_change=self._cb_style_change,
            on_speed_change=self._cb_speed_change,
        )

        # Keep VAD alive during active confirmations so voice "Yes"/"No" works, AND during busy tasks for mid-task steering!
        self.vad = ContinuousVoiceMonitor(
            on_utterance=self._on_vad_utterance,
            on_speech_start=lambda: self.root.after(0, self._on_vad_speech_start),
            on_level=self._on_mic_level,
            should_pause=lambda: self.settings.mic_muted or self.mic.recording or self.speaker.speaking or self._vad_transcribing,
        )

        self._build_ui()
        self._position_popover()

        # Exclude the popover itself from screen capture so the AI sees your apps cleanly!
        self.root.update_idletasks()
        import ctypes

        hwnd = self.root.winfo_id()
        top_hwnd = ctypes.windll.user32.GetParent(hwnd) or hwnd
        self._own_hwnd = top_hwnd
        exclude_from_capture(top_hwnd)

        # Global Push-to-Talk, Double-Esc (1.0s), & Busy-Shortcut Panic Stop
        self.ptt = PushToTalkMonitor(
            hotkey=self.settings.hotkey,
            on_start=lambda: self.root.after(0, self._start_listening),
            on_stop=lambda: self.root.after(0, self._stop_listening_and_run),
            on_double_esc=lambda: self.root.after(0, self._on_stop_clicked),
            is_busy=lambda: self.engine.busy,
            on_panic_stop=lambda: self.root.after(0, self._on_stop_clicked),
        )
        self.ptt.start()

        # Windows System Tray Icon
        self._tray_icon: pystray.Icon | None = None
        self._start_tray()

        # Warm up Ollama + Whisper in background
        self._set_header_status("Warming up voice & AI…", AMBER)
        self.engine.warmup_async()

        # Start Always-On Live Mic automatically if enabled
        if self.settings.always_on_mic:
            self._apply_always_on(True, persist=False)

        # Live elapsed timer tick
        self._timer_tick()

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        self.shell = tk.Frame(self.root, bg=BG_MAIN, padx=16, pady=14)
        self.shell.pack(fill="both", expand=True, padx=1, pady=1)

        # 1. Header (draggable)
        hdr = tk.Frame(self.shell, bg=BG_MAIN)
        hdr.pack(fill="x", pady=(0, 12))
        hdr.bind("<Button-1>", self._start_drag)
        hdr.bind("<B1-Motion>", self._do_drag)

        # Brand teardrop canvas
        logo = tk.Canvas(hdr, width=22, height=22, bg=BG_MAIN, highlightthickness=0)
        logo.pack(side="left", padx=(0, 8))
        logo.create_polygon(3, 3, 18, 8, 8, 18, fill="#FFFFFF", outline="#FFFFFF")
        logo.create_oval(7, 7, 20, 20, fill="#FFFFFF", outline="")
        logo.create_polygon(4, 4, 17, 8, 8, 17, fill=CORAL, outline="")
        logo.create_oval(8, 8, 19, 19, fill=CORAL, outline="")
        logo.bind("<Button-1>", self._start_drag)
        logo.bind("<B1-Motion>", self._do_drag)

        title = tk.Label(hdr, text="FreeDive", fg=TEXT_PRIMARY, bg=BG_MAIN, font=("Segoe UI Semibold", 13))
        title.pack(side="left")
        title.bind("<Button-1>", self._start_drag)
        title.bind("<B1-Motion>", self._do_drag)

        # 1-click Always-On Hands-Free Live Mic Pill (English-only)
        self.live_pill = tk.Label(
            hdr,
            text="🎙 Live",
            fg=TEXT_MUTED,
            bg="#16241D",
            font=("Segoe UI Semibold", 8),
            padx=7,
            pady=2,
            cursor="hand2",
        )
        self.live_pill.pack(side="left", padx=(8, 0))
        self.live_pill.bind("<Button-1>", lambda _e: self._toggle_always_on())
        self._refresh_live_pill()

        # Quick Mic Mute/Unmute toggle (keeps floating text bar active in the same session!)
        self.mute_pill = tk.Label(
            hdr,
            text="🔊",
            fg=TEXT_PRIMARY,
            bg="#16241D",
            font=("Segoe UI Semibold", 8),
            padx=6,
            pady=2,
            cursor="hand2",
        )
        self.mute_pill.pack(side="left", padx=(5, 0))
        self.mute_pill.bind("<Button-1>", lambda _e: self._toggle_mic_mute())
        self._refresh_mute_pill()

        hide_btn = tk.Label(hdr, text="—", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 11), cursor="hand2", padx=6)
        hide_btn.pack(side="right")
        hide_btn.bind("<Button-1>", lambda _e: self.hide_popover())

        gear_btn = tk.Label(hdr, text="⚙", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 13), cursor="hand2", padx=6)
        gear_btn.pack(side="right")
        gear_btn.bind("<Button-1>", lambda _e: self._toggle_settings())

        self.status_lbl = tk.Label(hdr, text="Waiting for you", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 9))
        self.status_lbl.pack(side="right", padx=(0, 6))
        self.status_dot = tk.Label(hdr, text="●", fg=AMBER, bg=BG_MAIN, font=("Segoe UI", 9))
        self.status_dot.pack(side="right", padx=(0, 3))

        # 2. Ask Bar (Mic button + input + hotkey badge)
        ask_wrap = tk.Frame(self.shell, bg=BORDER, padx=1, pady=1)
        ask_wrap.pack(fill="x", pady=(0, 12))
        ask_inner = tk.Frame(ask_wrap, bg=BG_FIELD, padx=8, pady=7)
        ask_inner.pack(fill="x")

        self.mic_btn = tk.Canvas(ask_inner, width=32, height=32, bg=BG_FIELD, highlightthickness=0, cursor="hand2")
        self.mic_btn.pack(side="left", padx=(0, 8))
        self._draw_mic_button(False)
        self.mic_btn.bind("<Button-1>", lambda _e: self._toggle_mic_button())

        self.ask_var = tk.StringVar()
        self.ask_entry = tk.Entry(
            ask_inner,
            textvariable=self.ask_var,
            bg=BG_FIELD,
            fg=TEXT_PRIMARY,
            insertbackground=CORAL,
            relief="flat",
            font=("Segoe UI", 10),
            width=26,
        )
        self.ask_entry.pack(side="left", fill="x", expand=True)
        self._placeholder = "Tell FreeDive what we're doing…"
        self._has_placeholder = True
        self.ask_entry.insert(0, self._placeholder)
        self.ask_entry.configure(fg=TEXT_MUTED)
        self.ask_entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.ask_entry.bind("<FocusOut>", self._on_entry_focus_out)
        self.ask_entry.bind("<Return>", lambda _e: self._submit_text())

        self.hk_badge = tk.Label(
            ask_inner,
            text=self._hotkey_label(),
            fg=TEXT_MUTED,
            bg="#1E2027",
            font=("Consolas", 8),
            padx=7,
            pady=3,
        )
        self.hk_badge.pack(side="right", padx=(6, 0))

        # 3. Mode Segmented Control (Background | Drive | Guide | Dry-run)
        seg_wrap = tk.Frame(self.shell, bg=BG_SEGMENT, padx=3, pady=3)
        seg_wrap.pack(fill="x")
        self._mode_btns: dict[str, tk.Label] = {}
        for mode_id, mode_title in [
            ("background", "Background"),
            ("drive", "Drive"),
            ("guide", "Guide"),
            ("dry-run", "Dry-run"),
        ]:
            lbl = tk.Label(
                seg_wrap,
                text=mode_title,
                fg=TEXT_PRIMARY,
                bg=BG_SEGMENT,
                font=("Segoe UI Semibold", 9),
                pady=6,
                cursor="hand2",
            )
            lbl.pack(side="left", fill="x", expand=True, padx=2)
            lbl.bind("<Button-1>", lambda _e, m=mode_id: self._set_mode(m))
            self._mode_btns[mode_id] = lbl

        self.mode_desc_lbl = tk.Label(
            self.shell,
            text="",
            fg=TEXT_MUTED,
            bg=BG_MAIN,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=360,
        )
        self.mode_desc_lbl.pack(fill="x", pady=(8, 10))
        self._refresh_mode_ui()

        # Divider
        tk.Frame(self.shell, bg=BORDER, height=1).pack(fill="x", pady=(0, 10))

        # Active Screen Monitor Banner (hidden until watching something)
        self.watch_bar = tk.Frame(self.shell, bg="#1F2430", padx=10, pady=6)
        self.watch_lbl = tk.Label(
            self.watch_bar,
            text="",
            fg=EMERALD,
            bg="#1F2430",
            font=("Segoe UI Semibold", 8),
            anchor="w",
        )
        self.watch_lbl.pack(side="left", fill="x", expand=True)
        watch_stop = tk.Label(
            self.watch_bar,
            text="Stop Watch",
            fg="#FFFFFF",
            bg="#2F3545",
            font=("Segoe UI Semibold", 8),
            padx=7,
            pady=2,
            cursor="hand2",
        )
        watch_stop.pack(side="right", padx=(6, 0))
        watch_stop.bind("<Button-1>", lambda _e: self._stop_watch_clicked())

        # 4. Now Card (active task + thought + steps + Stop button + Reply)
        tk.Label(self.shell, text="Now", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 9), anchor="w").pack(
            fill="x", pady=(0, 6)
        )

        now_border = tk.Frame(self.shell, bg=BORDER, padx=1, pady=1)
        now_border.pack(fill="x")
        self.now_card = tk.Frame(now_border, bg=BG_CARD, padx=12, pady=10)
        self.now_card.pack(fill="x")

        now_hdr = tk.Frame(self.now_card, bg=BG_CARD)
        now_hdr.pack(fill="x")

        self.task_title_lbl = tk.Label(
            now_hdr,
            text="Online & locked in — speak anytime",
            fg=TEXT_PRIMARY,
            bg=BG_CARD,
            font=("Segoe UI Semibold", 10),
            anchor="w",
            wraplength=230,
            justify="left",
        )
        self.task_title_lbl.pack(side="left", fill="x", expand=True)

        self.stop_btn = tk.Label(
            now_hdr,
            text="■ Stop",
            fg="#FFFFFF",
            bg="#262932",
            font=("Segoe UI Semibold", 9),
            padx=9,
            pady=3,
            cursor="hand2",
        )
        self.stop_btn.pack(side="right", padx=(6, 0))
        self.stop_btn.bind("<Button-1>", lambda _e: self._on_stop_clicked())

        self.elapsed_lbl = tk.Label(now_hdr, text="", fg=TEXT_MUTED, bg=BG_CARD, font=("Consolas", 9))
        self.elapsed_lbl.pack(side="right", padx=(4, 4))

        self.thought_lbl = tk.Label(
            self.now_card,
            text="",
            fg="#86EFAC",
            bg=BG_CARD,
            font=("Segoe UI Italic", 8),
            anchor="w",
            wraplength=330,
            justify="left",
        )

        self.steps_frame = tk.Frame(self.now_card, bg=BG_CARD)
        self.steps_frame.pack(fill="x", pady=(8, 0))

        self.reply_lbl = tk.Label(
            self.now_card,
            text="",
            fg="#D1D5DB",
            bg="#1A1C23",
            font=("Segoe UI", 9),
            wraplength=330,
            justify="left",
            anchor="w",
            padx=8,
            pady=6,
        )

        # Quick footer info
        foot = tk.Frame(self.shell, bg=BG_MAIN)
        foot.pack(fill="x", pady=(8, 0))
        self.model_foot_lbl = tk.Label(foot, text="", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 8))
        self.model_foot_lbl.pack(side="left")
        clear_ink = tk.Label(foot, text="Clear ink", fg=TEXT_MUTED, bg=BG_MAIN, font=("Segoe UI", 8), cursor="hand2")
        clear_ink.pack(side="right")
        clear_ink.bind("<Button-1>", lambda _e: self.guide_ink.clear())
        self._refresh_footer()

        # 5. Settings Drawer (hidden until ⚙ clicked)
        self.settings_frame = tk.Frame(self.shell, bg=BG_CARD, padx=12, pady=10)
        self._build_settings_panel()

    def _build_settings_panel(self) -> None:
        f = self.settings_frame
        tk.Label(f, text="Settings", fg=TEXT_PRIMARY, bg=BG_CARD, font=("Segoe UI Semibold", 10)).pack(
            anchor="w", pady=(0, 8)
        )

        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(
            "Dark.TCombobox",
            fieldbackground=BG_FIELD,
            background="#262932",
            foreground=TEXT_PRIMARY,
            bordercolor=BORDER,
            arrowcolor=TEXT_PRIMARY,
        )

        # Provider dropdown
        tk.Label(f, text="AI Model (Planner)", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(anchor="w")
        self.provider_var = tk.StringVar(value=self.settings.provider)
        prov_values = [spec for _, spec in PROVIDER_PRESETS]
        if self.settings.provider not in prov_values:
            prov_values.insert(0, self.settings.provider)
        self.provider_cb = ttk.Combobox(f, textvariable=self.provider_var, values=prov_values, style="Dark.TCombobox")
        self.provider_cb.pack(fill="x", pady=(2, 6))

        # Optional API Key
        tk.Label(
            f,
            text="API Key (optional — not needed for Ollama or Demo)",
            fg=TEXT_MUTED,
            bg=BG_CARD,
            font=("Segoe UI", 8),
        ).pack(anchor="w")
        vendor = self.settings.provider_vendor()
        self.key_var = tk.StringVar(value=self.settings.api_keys.get(vendor, ""))
        tk.Entry(
            f,
            textvariable=self.key_var,
            show="•",
            bg=BG_FIELD,
            fg=TEXT_PRIMARY,
            insertbackground=CORAL,
            relief="flat",
            font=("Segoe UI", 9),
        ).pack(fill="x", ipady=4, pady=(2, 6))

        # Speech-to-text dropdown
        tk.Label(f, text="Voice Speech-to-Text", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(anchor="w")
        self.stt_var = tk.StringVar(value=self.settings.stt)
        ttk.Combobox(
            f,
            textvariable=self.stt_var,
            values=[spec for _, spec in STT_PRESETS],
            state="readonly",
            style="Dark.TCombobox",
        ).pack(fill="x", pady=(2, 6))

        # Hotkey + Cursor Speed row
        row = tk.Frame(f, bg=BG_CARD)
        row.pack(fill="x", pady=(0, 6))
        left_r = tk.Frame(row, bg=BG_CARD)
        left_r.pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Label(left_r, text="Talk Shortcut (EN)", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(anchor="w")
        self.hk_var = tk.StringVar(value=self.settings.hotkey)
        ttk.Combobox(
            left_r,
            textvariable=self.hk_var,
            values=[val for _, val in HOTKEY_PRESETS],
            state="readonly",
            style="Dark.TCombobox",
        ).pack(fill="x", pady=(2, 0))

        right_r = tk.Frame(row, bg=BG_CARD)
        right_r.pack(side="left", fill="x", expand=True, padx=(4, 0))
        tk.Label(right_r, text="Cursor Speed", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(anchor="w")
        self.speed_var = tk.StringVar(value=self.settings.cursor_speed)
        ttk.Combobox(
            right_r,
            textvariable=self.speed_var,
            values=[val for _, val in CURSOR_SPEED_PRESETS],
            state="readonly",
            style="Dark.TCombobox",
        ).pack(fill="x", pady=(2, 0))

        # Overlay Customization row (BG, Text, Opacity %)
        ov_row = tk.Frame(f, bg=BG_CARD)
        ov_row.pack(fill="x", pady=(0, 6))
        tk.Label(ov_row, text="Overlay BG / Text / Opacity %", fg=TEXT_MUTED, bg=BG_CARD, font=("Segoe UI", 8)).pack(anchor="w")
        ov_fields = tk.Frame(ov_row, bg=BG_CARD)
        ov_fields.pack(fill="x", pady=(2, 0))
        self.ov_bg_var = tk.StringVar(value=self.settings.overlay_bg_color)
        self.ov_fg_var = tk.StringVar(value=self.settings.overlay_text_color)
        self.ov_op_var = tk.StringVar(value=str(int(round(self.settings.overlay_opacity * 100))))
        for v, w_ch in ((self.ov_bg_var, 10), (self.ov_fg_var, 10), (self.ov_op_var, 5)):
            tk.Entry(
                ov_fields,
                textvariable=v,
                width=w_ch,
                bg=BG_FIELD,
                fg=TEXT_PRIMARY,
                insertbackground=CORAL,
                relief="flat",
                font=("Consolas", 8),
            ).pack(side="left", padx=(0, 6), ipady=3)

        # Toggles
        self.speak_var = tk.BooleanVar(value=self.settings.speak_replies)
        self.companion_var = tk.BooleanVar(value=self.settings.show_companion)
        self.confirm_var = tk.BooleanVar(value=self.settings.confirmations)
        self.high_stakes_var = tk.BooleanVar(value=self.settings.high_stakes_guard)
        self.override_var = tk.BooleanVar(value=self.settings.human_override)
        self.always_on_var = tk.BooleanVar(value=self.settings.always_on_mic)
        self.wake_word_var = tk.BooleanVar(value=self.settings.wake_word_only)
        self.autostart_var = tk.BooleanVar(value=self.settings.auto_start)

        for var, txt in [
            (self.always_on_var, "Always-on hands-free voice (Live Mic)"),
            (self.wake_word_var, "Require wake word ('FreeDive') in Live Mic mode"),
            (self.autostart_var, "Start FreeDive automatically with Windows"),
            (self.speak_var, "Speak replies aloud (local Windows voice)"),
            (self.companion_var, "Show floating companion orb on screen"),
            (self.high_stakes_var, "Pause & confirm high-stakes actions (send/buy/delete)"),
            (self.override_var, "Pause immediately on physical user override (Drive)"),
            (self.confirm_var, "Ask before every risky OS command"),
        ]:
            tk.Checkbutton(
                f,
                text=txt,
                variable=var,
                bg=BG_CARD,
                fg=TEXT_PRIMARY,
                selectcolor=BG_FIELD,
                activebackground=BG_CARD,
                activeforeground=TEXT_PRIMARY,
                font=("Segoe UI", 9),
                anchor="w",
            ).pack(fill="x")

        # Save + Quit buttons
        btn_row = tk.Frame(f, bg=BG_CARD)
        btn_row.pack(fill="x", pady=(8, 0))
        tk.Button(
            btn_row,
            text="Save Settings",
            bg=CORAL,
            fg="#052E16",
            activebackground="#16A34A",
            activeforeground="#FFFFFF",
            relief="flat",
            padx=12,
            pady=4,
            font=("Segoe UI Semibold", 9),
            cursor="hand2",
            command=self._save_settings,
        ).pack(side="left")

        tk.Button(
            btn_row,
            text="Quit FreeDive",
            bg="#262932",
            fg=ROSE,
            activebackground="#343844",
            activeforeground=ROSE,
            relief="flat",
            padx=10,
            pady=4,
            font=("Segoe UI", 9),
            cursor="hand2",
            command=self.quit_app,
        ).pack(side="right")

    def _draw_mic_button(self, listening: bool) -> None:
        c = self.mic_btn
        c.delete("all")
        ring = "#FFFFFF" if listening else CORAL
        fill = CORAL if listening else "#12261C"
        c.create_oval(2, 2, 30, 30, fill=fill, outline=ring, width=1.6)
        fg = "#052E16" if listening else CORAL
        c.create_oval(13, 8, 19, 17, fill=fg, outline="")
        c.create_arc(10, 12, 22, 22, start=180, extent=180, style="arc", outline=fg, width=1.6)
        c.create_line(16, 22, 16, 25, fill=fg, width=1.6)
        c.create_line(13, 25, 19, 25, fill=fg, width=1.6)

    def _hotkey_label(self) -> str:
        return {"ctrl+space": "Ctrl+Space", "ctrl+shift+space": "Ctrl+Shift+Space", "alt+space": "Alt+Space"}.get(
            self.settings.hotkey, "Ctrl+Space"
        )

    def _position_popover(self) -> None:
        self.root.update_idletasks()
        wl, wt, wr, wb = get_work_area()
        w = max(396, self.root.winfo_reqwidth())
        h = self.root.winfo_reqheight()
        self.root.geometry(f"{w}x{h}+{wr - w - 18}+{wb - h - 18}")

    def _start_drag(self, event) -> None:
        self._drag_x = event.x
        self._drag_y = event.y

    def _do_drag(self, event) -> None:
        x = self.root.winfo_x() + event.x - self._drag_x
        y = self.root.winfo_y() + event.y - self._drag_y
        self.root.geometry(f"+{x}+{y}")

    def _on_entry_focus_in(self, _e=None) -> None:
        if self._has_placeholder:
            self.ask_entry.delete(0, "end")
            self.ask_entry.configure(fg=TEXT_PRIMARY)
            self._has_placeholder = False

    def _on_entry_focus_out(self, _e=None) -> None:
        if not self.ask_var.get().strip():
            self.ask_entry.insert(0, self._placeholder)
            self.ask_entry.configure(fg=TEXT_MUTED)
            self._has_placeholder = True

    def _set_mode(self, mode: str) -> None:
        self.settings.mode = mode
        save_settings(self.settings)
        self._refresh_mode_ui()

    def _refresh_mode_ui(self) -> None:
        for m, lbl in self._mode_btns.items():
            active = m == self.settings.mode
            lbl.configure(
                bg=BG_SEGMENT_ACTIVE if active else BG_SEGMENT,
                fg=TEXT_PRIMARY if active else TEXT_MUTED,
            )
        self.mode_desc_lbl.configure(text=MODE_DESC.get(self.settings.mode, ""))

    def _refresh_footer(self) -> None:
        self.model_foot_lbl.configure(
            text=f"{self.settings.provider}  ·  {self.settings.stt}  ·  EN"
        )
        self.hk_badge.configure(text=self._hotkey_label())

    def _toggle_settings(self) -> None:
        self._settings_open = not self._settings_open
        if self._settings_open:
            self.settings_frame.pack(fill="x", pady=(10, 0))
        else:
            self.settings_frame.pack_forget()
        self._position_popover()

    def _save_settings(self) -> None:
        old_stt = self.settings.stt
        old_prov = self.settings.provider
        self.settings.provider = self.provider_var.get().strip() or "ollama:qwen3-vl:8b-instruct"
        self.settings.stt = self.stt_var.get().strip() or "whisper:small"
        self.settings.stt_language = "en"
        self.engine.set_language("en")
        self.settings.hotkey = self.hk_var.get().strip() or "ctrl+space"
        self.settings.cursor_speed = self.speed_var.get().strip() or "default"
        self.settings.speak_replies = bool(self.speak_var.get())
        self.settings.show_companion = bool(self.companion_var.get())
        self.settings.confirmations = bool(self.confirm_var.get())
        self.settings.high_stakes_guard = bool(self.high_stakes_var.get())
        self.settings.human_override = bool(self.override_var.get())
        self.settings.wake_word_only = bool(self.wake_word_var.get())
        if re.match(r"^#[0-9a-fA-F]{6}$", self.ov_bg_var.get().strip()):
            self.settings.overlay_bg_color = self.ov_bg_var.get().strip()
        if re.match(r"^#[0-9a-fA-F]{6}$", self.ov_fg_var.get().strip()):
            self.settings.overlay_text_color = self.ov_fg_var.get().strip()
        try:
            pct = max(35, min(100, int(self.ov_op_var.get().strip())))
            self.settings.overlay_opacity = round(pct / 100.0, 2)
        except Exception:
            pass
        new_always_on = bool(self.always_on_var.get())
        new_autostart = bool(self.autostart_var.get())
        if new_autostart != self.settings.auto_start:
            set_windows_autostart(new_autostart)
            self.settings.auto_start = new_autostart

        vendor = self.settings.provider_vendor()
        key_val = self.key_var.get().strip()
        if vendor in KEY_ENV_MAP and key_val:
            self.settings.api_keys[vendor] = key_val

        save_settings(self.settings)
        self.speaker.enabled = self.settings.speak_replies
        self.companion.set_enabled(self.settings.show_companion)
        self.companion.set_speed(self.settings.cursor_speed)
        self._apply_overlay_style()
        self.ptt.hotkey = self.settings.hotkey
        self._apply_always_on(new_always_on, persist=True)
        self._refresh_footer()
        self._toggle_settings()
        self._set_header_status("Settings saved", EMERALD)
        if self.settings.stt != old_stt or self.settings.provider != old_prov:
            self._set_header_status("Warming up model…", AMBER)
            self.engine.warmup_async()

    def _set_header_status(self, text: str, color: str) -> None:
        self.status_lbl.configure(text=text)
        self.status_dot.configure(fg=color)

    # ------------------------------------------------------------ Task UI

    def _reset_now_card(self, title: str) -> None:
        self.task_title_lbl.configure(text=title)
        self._task_start_t = time.monotonic()
        self.elapsed_lbl.configure(text="0:00")
        self.thought_lbl.pack_forget()
        for w in self.steps_frame.winfo_children():
            w.destroy()
        self.reply_lbl.pack_forget()
        self._position_popover()

    def _apply_overlay_style(self) -> None:
        self.guide_ink.set_style(
            self.settings.overlay_bg_color,
            self.settings.overlay_text_color,
            self.settings.overlay_accent_color,
            self.settings.overlay_opacity,
        )
        self.toast.set_style(
            self.settings.overlay_bg_color,
            self.settings.overlay_text_color,
            self.settings.overlay_accent_color,
            self.settings.overlay_opacity,
        )

    def _refresh_mute_pill(self) -> None:
        if not hasattr(self, "mute_pill"):
            return
        if self.settings.mic_muted:
            self.mute_pill.configure(text="🔇 Muted", fg="#FFFFFF", bg=ROSE)
        else:
            self.mute_pill.configure(text="🔊 Mic", fg=TEXT_MUTED, bg="#16241D")

    def _toggle_mic_mute(self) -> None:
        self.settings.mic_muted = not self.settings.mic_muted
        if self.settings.mic_muted and self.mic.recording:
            self.mic.stop()
            self._draw_mic_button(False)
        save_settings(self.settings)
        self._refresh_mute_pill()
        if self.settings.mic_muted:
            self._set_header_status("Mic muted (text active)", AMBER)
        else:
            self._set_header_status("Always-On Ready" if self.settings.always_on_mic else "Waiting for you", EMERALD if self.settings.always_on_mic else AMBER)

    def _refresh_live_pill(self) -> None:
        on = bool(self.settings.always_on_mic and self.vad.running)
        if on:
            self.live_pill.configure(text="🎙 Live ON", fg="#052E16", bg=CORAL)
        else:
            self.live_pill.configure(text="🎙 Live", fg=TEXT_MUTED, bg="#16241D")

    def _toggle_always_on(self) -> None:
        self._apply_always_on(not self.settings.always_on_mic, persist=True)

    def _apply_always_on(self, enable: bool, *, persist: bool = True) -> None:
        if enable:
            ok, err = self.vad.start()
            if not ok:
                self.settings.always_on_mic = False
                self._set_header_status("Mic error", ROSE)
                self._add_step_row(err, "error")
            else:
                self.settings.always_on_mic = True
                self._set_header_status("Always-On Ready", EMERALD)
                hint = 'Say "FreeDive …"' if self.settings.wake_word_only else "Speak anytime — I'm listening"
                self.task_title_lbl.configure(text=hint)
        else:
            self.vad.stop()
            self.settings.always_on_mic = False
            self._set_header_status("Waiting for you", AMBER)
        if hasattr(self, "always_on_var"):
            self.always_on_var.set(self.settings.always_on_mic)
        if persist:
            save_settings(self.settings)
        self._refresh_live_pill()

    def _on_vad_speech_start(self) -> None:
        self._set_header_status("Listening…", CORAL)
        self._draw_mic_button(True)

    def _on_vad_utterance(self, pcm: bytes, rate: int) -> None:
        self._vad_transcribing = True
        self.root.after(0, lambda: (self._draw_mic_button(False), self._set_header_status("Transcribing…", CORAL)))
        t0 = time.perf_counter()

        def _on_done(text: str, err: str | None) -> None:
            self._vad_transcribing = False
            dt = time.perf_counter() - t0
            self.root.after(0, lambda: self._handle_vad_transcript(text, err, dt))

        self.engine.transcribe_async(pcm, rate, _on_done)

    def _handle_vad_transcript(self, text: str, err: str | None, dt: float) -> None:
        if err or not text:
            if self.settings.always_on_mic:
                self._set_header_status("Always-On Ready", EMERALD)
            return
        clean = self.engine.filter_english_transcript(text)
        if not clean or len(clean) < 3 or self.speaker.is_recent_echo(clean):
            if self.settings.always_on_mic:
                self._set_header_status("Always-On Ready", EMERALD)
            return
        if self.settings.wake_word_only:
            m_wake = re.match(r"^(?:hey\s+|ok\s+|okay\s+)?(?:free\s*dive|free\s*fall)[,:\s]*(.*)$", clean, re.I)
            if not m_wake:
                self._set_header_status("Always-On Ready", EMERALD)
                return
            clean = m_wake.group(1).strip() or "Hey FreeDive"
        self._handle_transcript(clean, None, dt, from_vad=True)

    def _stop_watch_clicked(self) -> None:
        self.engine.stop_watch()
        self._set_header_status("Monitor stopped", AMBER)

    def _cb_thought(self, text: str) -> None:
        def _u():
            self.thought_lbl.configure(text=f"💭 {text}")
            if not self.thought_lbl.winfo_ismapped():
                self.thought_lbl.pack(fill="x", pady=(6, 0), before=self.steps_frame)
            self._position_popover()

        self.root.after(0, _u)

    def _cb_watch_status(self, active: bool, label: str) -> None:
        def _u():
            if active:
                self.watch_lbl.configure(text=f"👁 {label}")
                if not self.watch_bar.winfo_ismapped():
                    self.watch_bar.pack(fill="x", pady=(0, 8), before=self.now_card.master)
            else:
                self.watch_bar.pack_forget()
            self._position_popover()

        self.root.after(0, _u)

    def _add_step_row(self, text: str, status: str, elapsed_s: float | None = None) -> None:
        row = tk.Frame(self.steps_frame, bg=BG_CARD)
        row.pack(fill="x", pady=2)
        if status == "done":
            icon, fg = "✓", CORAL
        elif status == "error":
            icon, fg = "!", ROSE
        else:
            icon, fg = "○", AMBER
        tk.Label(row, text=icon, fg=fg, bg=BG_CARD, font=("Segoe UI Bold", 9), width=2).pack(side="left")
        tk.Label(
            row,
            text=text,
            fg=TEXT_PRIMARY if status != "error" else ROSE,
            bg=BG_CARD,
            font=("Segoe UI", 9),
            anchor="w",
            wraplength=250,
            justify="left",
        ).pack(side="left", fill="x", expand=True)
        if elapsed_s is not None and elapsed_s > 0:
            tk.Label(row, text=f"{elapsed_s:.1f} s", fg=TEXT_MUTED, bg=BG_CARD, font=("Consolas", 8)).pack(
                side="right"
            )
        # Keep card compact (at most 7 rows)
        children = self.steps_frame.winfo_children()
        if len(children) > 7:
            children[0].destroy()
        self._position_popover()

    def _timer_tick(self) -> None:
        fg = get_foreground_hwnd()
        if fg and fg != self._own_hwnd:
            self._last_user_hwnd = fg
        if self._task_start_t is not None and self.engine.busy:
            secs = int(time.monotonic() - self._task_start_t)
            self.elapsed_lbl.configure(text=f"{secs // 60}:{secs % 60:02d}")
        self.root.after(300, self._timer_tick)

    # -------------------------------------------------------- Voice & Input

    def _try_resolve_pending_confirm(self, text: str) -> bool:
        """Allow voice or text ('yes'/'confirm'/'approve' vs 'no'/'cancel') to answer a pending ConfirmPill."""
        if not self.confirm_pill.active:
            return False
        low = re.sub(r"[^a-z\s]", "", (text or "").lower()).strip()
        if low in ("yes", "yeah", "yep", "confirm", "approve", "ok", "okay", "go ahead", "do it", "proceed", "allow"):
            self.confirm_pill.resolve_external(True)
            return True
        if low in ("no", "nope", "cancel", "stop", "deny", "abort", "dont", "do not"):
            self.confirm_pill.resolve_external(False)
            return True
        return False

    def _submit_text(self) -> None:
        if self._has_placeholder:
            return
        text = self.ask_var.get().strip()
        if not text:
            return
        self.ask_entry.delete(0, "end")
        if self._try_resolve_pending_confirm(text):
            return
        self.speaker.stop()
        # Mid-task steering: keep current card & steps intact when steering an active run!
        if not self.engine.busy:
            self.guide_ink.clear()
            self._reset_now_card(text)
            if self.settings.mode == "drive" and self._last_user_hwnd:
                focus_hwnd(self._last_user_hwnd)
        self.engine.run_task(text, target_hwnd=self._last_user_hwnd)

    def _toggle_mic_button(self) -> None:
        if self.settings.mic_muted:
            self._toggle_mic_mute()
            return
        if self.mic.recording:
            self._mic_toggled = False
            self._stop_listening_and_run()
        else:
            self._mic_toggled = True
            self._start_listening()

    def _start_listening(self) -> None:
        if self.settings.mic_muted or self.mic.recording:
            return
        self.speaker.stop()
        ok, err = self.mic.start()
        if not ok:
            self._set_header_status("Mic error", ROSE)
            self.companion.set_state("error", "Mic unavailable")
            self._add_step_row(err, "error")
            return
        self._draw_mic_button(True)
        self._set_header_status("Listening…", CORAL)
        self.companion.set_state("listening", "Listening")

    def _stop_listening_and_run(self) -> None:
        if not self.mic.recording:
            return
        pcm = self.mic.stop()
        self._mic_toggled = False
        self._draw_mic_button(False)
        if len(pcm) < 3200:
            self._set_header_status("Waiting for you", AMBER)
            self.companion.set_state("idle")
            return
        self._set_header_status("Transcribing…", CORAL)
        self.companion.set_state("thinking", "Transcribing…")
        t0 = time.perf_counter()

        def _on_transcribed(text: str, err: str | None) -> None:
            dt = time.perf_counter() - t0
            self.root.after(0, lambda: self._handle_transcript(text, err, dt))

        self.engine.transcribe_async(pcm, self.mic.rate, _on_transcribed)

    def _handle_transcript(self, text: str, err: str | None, dt: float, *, from_vad: bool = False) -> None:
        if err:
            self._set_header_status("Speech error", ROSE)
            self.companion.set_state("error", "Speech error")
            self._reset_now_card("Voice input failed")
            self._add_step_row(err, "error", dt)
            return
        if not text:
            self._set_header_status("Always-On Ready" if self.settings.always_on_mic else "Heard nothing", EMERALD if self.settings.always_on_mic else AMBER)
            self.companion.set_state("idle")
            return
        # Voice confirmation approval ("Yes" / "Confirm" / "No" / "Cancel")
        if self._try_resolve_pending_confirm(text):
            return
        # Check 0ms Intent Gate before resetting the UI card so ignored ambient speech never flashes!
        norm_p = self.engine.normalize_english_intent(text)
        kind, _canned = self.engine.classify_intent(norm_p, from_vad=from_vad)
        if kind == "ignore":
            if self.settings.always_on_mic:
                self._set_header_status("Always-On Ready", EMERALD)
            return
        # Mid-task steering: keep current card & completed steps visible when steering!
        if not self.engine.busy:
            self.guide_ink.clear()
            self._reset_now_card(text)
            self._add_step_row(f'Heard "{text}"', "done", dt)
            if self.settings.mode == "drive" and self._last_user_hwnd:
                focus_hwnd(self._last_user_hwnd)
        self.engine.run_task(text, target_hwnd=self._last_user_hwnd, from_vad=from_vad)

    def _on_mic_level(self, level: float) -> None:
        self.companion.set_mic_level(level)

    def _on_stop_clicked(self) -> None:
        if self.mic.recording:
            self.mic.stop()
            self._draw_mic_button(False)
        self.speaker.stop()
        self.confirm_pill.resolve_external(False)
        self.guide_ink.clear_annotations()
        self.toast.hide()
        self.engine.stop_current("stopped by user")
        self._set_header_status("Stopped", AMBER)
        self.companion.set_state("paused", "Stopped")

    # ---------------------------------------------------- Engine Callbacks

    def _cb_state(self, state: str, label: str) -> None:
        def _u():
            color = {"thinking": CORAL, "working": CORAL, "done": EMERALD, "error": ROSE, "paused": AMBER}.get(
                state, AMBER
            )
            self._set_header_status(label or state.capitalize(), color)
            self.companion.set_state(state, label)

        self.root.after(0, _u)

    def _cb_step(self, text: str, status: str, elapsed_s: float) -> None:
        self.root.after(0, lambda: self._add_step_row(text, status, elapsed_s))

    def _cb_say(self, text: str) -> None:
        # Trigger TTS immediately on caller thread so LocalSpeaker.speaking flips True BEFORE engine._busy becomes False!
        self.speaker.speak(text)

        def _u():
            self.reply_lbl.configure(text=text)
            self.reply_lbl.pack(fill="x", pady=(8, 0))
            self._position_popover()
            self.toast.show(text)

        self.root.after(0, _u)

    def _cb_fly(self, x: float, y: float, label: str) -> None:
        self.root.after(0, lambda: self.companion.fly_to(x, y, label))

    def _cb_draw(self, verb: str, args: dict[str, Any]) -> None:
        def _u():
            if verb == "clear":
                self.guide_ink.clear_annotations()
            elif verb == "point":
                self.guide_ink.draw_point(args["x"], args["y"], args.get("label", ""))
            elif verb == "circle":
                self.guide_ink.draw_circle(args["x"], args["y"], args["r"], args.get("label", ""))
            elif verb == "highlight":
                self.guide_ink.highlight_bbox(args["x"], args["y"], args["w"], args["h"], args.get("label", ""))
            elif verb == "arrow":
                self.guide_ink.draw_arrow(args["x1"], args["y1"], args["x2"], args["y2"], args.get("label", ""))
            elif verb == "note":
                self.guide_ink.show_note(args["x"], args["y"], args.get("text", ""))
            elif verb == "show_card":
                self.guide_ink.show_summary_card(args.get("title", "FreeDive"), args.get("text", ""))
            elif verb == "trail":
                self.guide_ink.draw_flight_trail(args["x1"], args["y1"], args["x2"], args["y2"])

        self.root.after(0, _u)

    def _cb_style_change(self, style: dict[str, Any]) -> None:
        def _u():
            self._apply_overlay_style()
            if hasattr(self, "ov_bg_var"):
                self.ov_bg_var.set(self.settings.overlay_bg_color)
                self.ov_fg_var.set(self.settings.overlay_text_color)
                self.ov_op_var.set(str(int(round(self.settings.overlay_opacity * 100))))

        self.root.after(0, _u)

    def _cb_speed_change(self, speed: str) -> None:
        def _u():
            self.companion.set_speed(speed)
            if hasattr(self, "speed_var"):
                self.speed_var.set(speed)

        self.root.after(0, _u)

    def _cb_log(self, msg: str) -> None:
        import logging

        logging.getLogger("freedive").info(msg)

    def _cb_confirm(self, action_text: str, reason: str, cb) -> None:
        self.root.after(0, lambda: self.confirm_pill.ask(action_text, reason, cb))

    def _cb_task_done(self, status: str, summary: str) -> None:
        if status == "stopped":
            self.speaker.stop()

        def _u():
            self._task_start_t = None
            if status == "error":
                self._add_step_row(summary, "error")
                self._set_header_status("Error", ROSE)
            elif status == "stopped":
                self._set_header_status("Always-On Ready" if self.settings.always_on_mic else "Waiting for you", EMERALD if self.settings.always_on_mic else AMBER)
            else:
                self._set_header_status("Done", EMERALD)
                if summary and summary.lower() not in ("done", "summary") and not self.reply_lbl.winfo_ismapped():
                    self.reply_lbl.configure(text=summary)
                    self.reply_lbl.pack(fill="x", pady=(8, 0))
                    self._position_popover()

        self.root.after(0, _u)

    def _cb_stt_ready(self, spec: str, ok: bool, err: str) -> None:
        def _u():
            if ok:
                if self.settings.always_on_mic:
                    self._set_header_status("Always-On Ready", EMERALD)
                else:
                    self._set_header_status("Waiting for you", AMBER)
                self.task_title_lbl.configure(text=f"Online — speak anytime or hold {self._hotkey_label()}")
            else:
                self._set_header_status("Voice check needed", ROSE)
                self._add_step_row(f"STT ({spec}): {err}", "error")

        self.root.after(0, _u)

    # ---------------------------------------------------- Tray & Lifecycle

    def show_popover(self) -> None:
        self._position_popover()
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide_popover(self) -> None:
        self.root.withdraw()

    def toggle_popover(self) -> None:
        if self.root.state() == "withdrawn":
            self.show_popover()
        else:
            self.hide_popover()

    def _start_tray(self) -> None:
        icon_img = create_tray_icon_image(64, CORAL)
        menu = pystray.Menu(
            pystray.MenuItem("Show / Hide FreeDive", lambda _i, _it: self.root.after(0, self.toggle_popover), default=True),
            pystray.MenuItem("Toggle Always-On Voice (Live Mic)", lambda _i, _it: self.root.after(0, self._toggle_always_on)),
            pystray.MenuItem("Stop Screen Monitor", lambda _i, _it: self.root.after(0, self._stop_watch_clicked)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Mode: Background (Own Cursor)", lambda _i, _it: self.root.after(0, lambda: self._set_mode("background"))),
            pystray.MenuItem("Mode: Drive (Real Mouse)", lambda _i, _it: self.root.after(0, lambda: self._set_mode("drive"))),
            pystray.MenuItem("Mode: Guide", lambda _i, _it: self.root.after(0, lambda: self._set_mode("guide"))),
            pystray.MenuItem("Mode: Dry-run", lambda _i, _it: self.root.after(0, lambda: self._set_mode("dry-run"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Clear Guide Drawings", lambda _i, _it: self.root.after(0, self.guide_ink.clear)),
            pystray.MenuItem("Quit FreeDive", lambda _i, _it: self.root.after(0, self.quit_app)),
        )
        self._tray_icon = pystray.Icon("freedive", icon_img, "FreeDive — Hold Ctrl+Space to talk", menu)
        threading.Thread(target=self._tray_icon.run, daemon=True, name="freefall-tray").start()

    def quit_app(self) -> None:
        try:
            self.vad.stop()
            self.ptt.stop()
            self.speaker.stop()
            self.engine.shutdown()
            self.companion.destroy()
            self.guide_ink.destroy()
            self.toast.destroy()
            self.confirm_pill.destroy()
            if self._tray_icon:
                self._tray_icon.stop()
        except Exception:
            pass
        try:
            self.root.quit()
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    app = FreeDiveDesktopApp()
    app.run()


if __name__ == "__main__":
    main()
