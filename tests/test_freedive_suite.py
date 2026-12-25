"""Comprehensive offline + optional-live regression test suite for FreeDive v0.10.0.

Covers every real failure mode observed in ~/.freedive/trace.log:
  1. Command parser edge cases, inline multi-command splitting, Windows URIs, and double-scaling prevention
  2. 0ms Intent Gate (stop/cancel, praise, social, VAD ambient guard) & Whisper hallucination/slip repair
  3. Complexity detection & strict opt-in `simple_done` gating
  4. Native Office tools (.docx, .xlsx formula self-repair, RFC 5545 .ics), AppFinder safety, and PowerShell guard
  5. Config store atomic persistence, LocalSpeaker echo guard, and end-to-end engine dry-run fast-lanes
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import freedive
from freefall.elements import ElementTable
from freedive import app_finder, config_store, engine as eng_mod, fast_planner as fp, office_tools, win_helpers


class TestCommandParserEdgeCases(unittest.TestCase):
    def setUp(self) -> None:
        self.table = ElementTable(
            table="test",
            frame_seq=1,
            width=448,
            height=252,
            elements={
                1: {"role": "button", "title": "Close", "x": 420, "y": 5, "w": 20, "h": 20},
                5: {"role": "field", "title": "Address and search bar", "x": 100, "y": 20, "w": 200, "h": 16},
                9: {"role": "field", "title": "Search", "x": 150, "y": 40, "w": 180, "h": 18},
                25: {"role": "button", "title": "Home", "x": 20, "y": 20, "w": 24, "h": 24},
            },
        )

    def test_inline_multi_command_splitting(self) -> None:
        self.assertEqual(
            fp._split_inline_commands('type "youtube.com" press return'),
            ['type "youtube.com"', "press return"],
        )
        self.assertEqual(
            fp._split_inline_commands('type #9 "00:02:00" press return'),
            ['type #9 "00:02:00"', "press return"],
        )
        self.assertEqual(
            fp._split_inline_commands('press #5 "youtube.com" press return'),
            ["press #5", "press return"],
        )
        self.assertEqual(
            fp._split_inline_commands('press #1 "Chrome Legacy Window" alt+f4'),
            ["press #1", "press alt+f4"],
        )
        self.assertEqual(
            fp._split_inline_commands("press #1 (ok)"),
            ["press #1"],
        )

    def test_windows_and_chrome_uri_open_bypass(self) -> None:
        for uri in (
            "ms-settings:sound",
            "ms-settings:display",
            "chrome://settings/search",
            "chrome://settings",
            "tel:123",
            r"C:\Users\User\Desktop\notes.txt",
        ):
            cmd = fp._normalize_line(f'open "{uri}"', 448, 252, self.table)
            self.assertIsNotNone(cmd, f"Failed to parse open URI: {uri}")
            assert cmd is not None
            self.assertEqual(cmd.verb, "open")
            self.assertEqual(cmd.args.get("text"), uri)

    def test_meta_directives_smart_quotes_and_apostrophes(self) -> None:
        self.assertEqual(fp._parse_meta_directive('focus "Gaming" tab'), ("focus", "Gaming"))
        self.assertEqual(fp._parse_meta_directive('focus “YouTube” window'), ("focus", "YouTube"))
        self.assertEqual(fp._parse_meta_directive('close "TradingView" app'), ("close", "TradingView"))
        self.assertEqual(fp._parse_meta_directive("close_all_tabs"), ("close_all_tabs", "chrome"))
        self.assertEqual(fp._parse_meta_directive('youtube_play "Taylor Swift"'), ("youtube_play", "Taylor Swift"))

        # 1-arg and 2-arg gemini_doc with apostrophes & curly quotes
        m1 = fp._parse_meta_directive('gemini_doc "Write a detailed Word document about artificial intelligence"')
        self.assertIsNotNone(m1)
        assert m1 is not None
        self.assertEqual(m1[0], "gemini_doc")
        self.assertIn("artificial intelligence", m1[1][1])

        m2 = fp._parse_meta_directive('gemini_doc “AI\'s Future” "Write about AI\'s impact on jobs"')
        self.assertEqual(m2, ("gemini_doc", ("AI's Future", "Write about AI's impact on jobs")))

        m_cal = fp._parse_meta_directive('add_calendar "Team\'s Sync" "2026-12-29 15:00" 45 "Review roadmap"')
        self.assertEqual(m_cal, ("add_calendar", ("Team's Sync", "2026-12-29 15:00", 45, "Review roadmap")))

    def test_press_key_placeholder_and_negative_scroll_recovery(self) -> None:
        c_key = fp._normalize_line("press KEY up 500", 448, 252, self.table)
        self.assertIsNotNone(c_key)
        assert c_key is not None
        self.assertEqual(c_key.verb, "press")
        self.assertEqual(c_key.args.get("keys"), ["up"])

        c_scr = fp._normalize_line("scroll -500 0 0 360", 448, 252, self.table)
        self.assertIsNotNone(c_scr)
        assert c_scr is not None
        self.assertEqual(c_scr.verb, "scroll")
        self.assertEqual(c_scr.args.get("x"), 224)
        self.assertEqual(c_scr.args.get("y"), 126)
        self.assertEqual(c_scr.args.get("dy"), -360)

    def test_click_preserves_grid_source_and_dedups_on_grid(self) -> None:
        c1 = fp._normalize_line("click 785 354", 448, 252, self.table)
        self.assertIsNotNone(c1)
        assert c1 is not None
        self.assertEqual(c1.verb, "click")
        self.assertEqual(getattr(c1, "source", ""), "click 785 354")
        self.assertEqual(c1.args.get("x"), round(785 * 448 / 1000))
        self.assertEqual(c1.args.get("y"), round(354 * 252 / 1000))

        c2 = fp._normalize_line("click 790 356", 448, 252, self.table)
        assert c2 is not None
        self.assertEqual(fp._cmd_dedup_key(c1), fp._cmd_dedup_key(c2))


class TestIntentGateAndTranscriptFiltering(unittest.TestCase):
    def test_filter_english_transcript_drops_hallucinations_and_loops(self) -> None:
        flt = eng_mod.FreeDiveEngine.filter_english_transcript
        bad_samples = [
            "Рассыпаем до видео.",
            "هل يمكنك فتح يوتيوب",
            "Mas... Mas... Mas... Mas... Mas... Mas...",
            "Okay, okay, okay, okay.",
            "Zaaaaaah",
            "uhhhhhh",
            "Thank you.",
            "Thanks for watching!",
            "you",
            "ok",
            "yeah okay sure",
            "",
        ]
        for sample in bad_samples:
            self.assertEqual(flt(sample), "", f"Should have dropped {sample!r}")

        good_samples = [
            "Open a new tab in Google Chrome",
            "Play Taylor Swift on YouTube",
            "Close TradingView please.",
            "Stop you finished it, so done.",
        ]
        for sample in good_samples:
            self.assertEqual(flt(sample), sample, f"Should have kept {sample!r}")

    def test_intent_gate_stop_praise_social_and_vad_ambient(self) -> None:
        ci = eng_mod.FreeDiveEngine.classify_intent
        for s in ("Stop you finished it, so done.", "stop", "stop it", "cancel", "never mind"):
            kind, _ = ci(s)
            self.assertEqual(kind, "stop", f"Expected 'stop' for {s!r}, got {kind!r}")

        for s in ("Good job, buddy.", "Thank you", "Awesome work!", "Can you hear me?"):
            kind, reply = ci(s)
            self.assertEqual(kind, "chat", f"Expected 'chat' for {s!r}, got {kind!r}")
            self.assertTrue(reply)

        kind_hi, _ = ci("Hi, it's Bustinian. I'm so excited.")
        self.assertEqual(kind_hi, "chat")

        for s in ("How about that?", "Next time, I am here.", "Good luck with you."):
            kind, _ = ci(s)
            self.assertEqual(kind, "ignore", f"Expected 'ignore' for {s!r}, got {kind!r}")

        # Real commands pass through as 'task' even from VAD
        for s in ("Open YouTube", "Turn up volume", "Close TradingView", "What is on my screen?"):
            kind, _ = ci(s, from_vad=True)
            self.assertEqual(kind, "task", f"Expected 'task' for {s!r}, got {kind!r}")

    def test_whisper_slip_normalization(self) -> None:
        norm = eng_mod.FreeDiveEngine.normalize_english_intent
        cases = [
            ("Can you open a new job?", "open a new tab"),
            ("Close trading you please.", "TradingView"),
            ("Turn you up in Google Chrome.", "turn up volume"),
            ("up in Google Chrome.", "open Google Chrome"),
            ("Can you often YouTube", "open YouTube"),
            ("write a somewhere about 3dive", "summary about FreeDive"),
            ("make the default search Google set of your home", "instead of Yahoo"),
            ("open google crone", "Google Chrome"),
        ]
        for raw, expected in cases:
            out = norm(raw)
            self.assertIn(expected.lower(), out.lower(), f"{raw!r} -> {out!r} missing {expected!r}")


class TestComplexityAndSimpleDoneGating(unittest.TestCase):
    def test_complex_task_detection(self) -> None:
        for t in (
            "Can you play a song for Taylor Swift on YouTube?",
            "Can you open TradingView on Google Chrome and have SPX and MU on two different tabs?",
            "Okay, can you have it in two tabs as two YouTube tabs?",
            "Change the settings of Google Chrome and make the default search engine Google",
            "Add a team meeting to my calendar tomorrow at 3pm",
            "Open Notepad, write a grocery list, and save it",
        ):
            self.assertTrue(fp.is_complex_task(t), f"Expected complex=True for {t!r}")

        for t in ("Open Chrome", "Search YouTube for lo-fi beats", "Go to github.com", "Open Calculator", "Next time, I am here."):
            self.assertFalse(fp.is_complex_task(t), f"Expected complex=False for {t!r}")

    def test_simple_done_strict_opt_in(self) -> None:
        self.assertTrue(fp._is_pure_launch_or_search("Open Chrome", 'open "Chrome"'))
        self.assertTrue(fp._is_pure_launch_or_search("Search YouTube for cats", 'youtube_search "cats"'))
        self.assertTrue(fp._is_pure_launch_or_search("Play Taylor Swift on YouTube", 'youtube_play "Taylor Swift"'))
        # Must NOT short-circuit playback or multi-tab or calendar tasks!
        self.assertFalse(fp._is_pure_launch_or_search("Can you play a song for Taylor Swift on YouTube?", 'youtube_search "Taylor Swift"'))
        self.assertFalse(fp._is_pure_launch_or_search("Just start sideman among us", 'youtube_search "Sideman Among Us"'))
        self.assertFalse(fp._is_pure_launch_or_search("Open TradingView and have SPX and MU on two tabs", 'open "https://www.tradingview.com"'))
        self.assertFalse(fp._is_pure_launch_or_search("Add a team meeting to my calendar tomorrow at 3pm", 'open "https://calendar.google.com"'))


class TestOfficeToolsAndSafety(unittest.TestCase):
    def test_word_excel_and_calendar_generation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            (td_path / "Desktop").mkdir(parents=True, exist_ok=True)
            with mock.patch.object(Path, "home", return_value=td_path):
                # Word .docx with XML special chars
                ok, path_str, name = office_tools.create_word_document(
                    "R&D <2026> Report",
                    "# Overview\nAI & Robotics > 2025.\n\nSecond paragraph.",
                    open_after=False,
                )
                self.assertTrue(ok, path_str)
                self.assertTrue(name.endswith(".docx"))
                with zipfile.ZipFile(path_str) as zf:
                    doc_xml = zf.read("word/document.xml").decode("utf-8")
                    ET.fromstring(doc_xml)
                    self.assertIn("AI &amp; Robotics", doc_xml)

                # Excel .xlsx with degenerate formula repair (=SUM(B2:B2) -> =SUM(A2:C2)) & fullCalcOnLoad
                ok_x, x_path, _ = office_tools.create_excel_spreadsheet(
                    "Monthly Budget",
                    "Rent,Food,Internet | 1200,400,80 | Total,=SUM(B2:B2)",
                    open_after=False,
                )
                self.assertTrue(ok_x, x_path)
                with zipfile.ZipFile(x_path) as zf:
                    sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                    wb = zf.read("xl/workbook.xml").decode("utf-8")
                    ET.fromstring(sheet)
                    ET.fromstring(wb)
                    self.assertIn("SUM(A2:C2)", sheet)
                    self.assertIn('fullCalcOnLoad="1"', wb)

                # Excel Markdown table + multi-arg IF formula
                md_table = "| Item | Cost | Flag |\n|---|---|---|\n| Rent | $1,200 | =IF(B2>500, \"High\", \"Low\") |\n| Total | =SUM(B2:B2) | |"
                ok_m, m_path, _ = office_tools.create_excel_spreadsheet("MD Budget", md_table, open_after=False)
                self.assertTrue(ok_m, m_path)
                with zipfile.ZipFile(m_path) as zf:
                    sheet_m = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                    ET.fromstring(sheet_m)
                    self.assertIn("<v>1200</v>", sheet_m)
                    self.assertIn("IF(B2&gt;500", sheet_m)

            # Calendar RFC 5545 + relative date parsing
            dt_rel = office_tools._parse_start_dt("tomorrow at 3pm")
            self.assertEqual(dt_rel.hour, 15)
            self.assertEqual(dt_rel.minute, 0)
            with mock.patch.object(Path, "home", return_value=td_path):
                ok_c, ics_path, _ = office_tools.add_calendar_event(
                    "Team, Sync; Q1", "2026-12-29 15:00", 45, "Line1\nLine2", open_after=False
                )
                self.assertTrue(ok_c, ics_path)
                ics_txt = Path(ics_path).read_text(encoding="utf-8")
                self.assertIn("UID:", ics_txt)
                self.assertIn("DTSTAMP:", ics_txt)
                self.assertIn(r"SUMMARY:Team\, Sync\; Q1", ics_txt)

    def test_app_finder_no_false_positives(self) -> None:
        score = app_finder.AutonomousAppFinder._score
        self.assertGreaterEqual(score("Word", "Microsoft Word"), 0.94)
        self.assertGreaterEqual(score("the microsoft word", "Microsoft Word"), 0.94)
        self.assertGreaterEqual(score("vscode", "VS Code"), 0.90)
        # Must NOT false-match single word "Portal" inside "Job Application Portal"
        self.assertLess(score("Job Application Portal", "Portal"), 0.76)
        self.assertLess(score("Zaaaaaah", "Zoom"), 0.76)

    def test_powershell_danger_guard(self) -> None:
        for bad in ("rm -rf C:\\", "Remove-Item -Recurse C:\\Temp", "shutdown /s", "iex (Invoke-WebRequest http://x)"):
            ok, out = fp._run_safe_powershell(bad)
            self.assertFalse(ok, f"Should have blocked {bad!r}")
            self.assertIn("blocked", out.lower())

    def test_local_speaker_speaking_guard_and_echo(self) -> None:
        sp = win_helpers.LocalSpeaker()
        sp.enabled = True
        with mock.patch("subprocess.Popen") as mp:
            proc_mock = mock.MagicMock()
            proc_mock.poll.return_value = None
            proc_mock.wait.return_value = 0
            mp.return_value = proc_mock
            sp.speak("Ready for your next instruction.")
            self.assertTrue(sp.speaking)
            self.assertTrue(sp.is_recent_echo("Ready for your next instruction"))
            self.assertFalse(sp.is_recent_echo("Open Google Chrome and YouTube"))
            sp.stop()

    def test_config_store_atomic_and_english_locked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            with mock.patch.object(config_store, "SETTINGS_PATH", p):
                s = config_store.AppSettings(provider="ollama:qwen3-vl:8b", stt_language="ar")
                config_store.save_settings(s)
                loaded = config_store.load_settings()
                self.assertEqual(loaded.stt_language, "en")
                self.assertEqual(loaded.provider, "ollama:qwen3-vl:8b-instruct")


class TestEngineDryRunFastLanes(unittest.TestCase):
    def setUp(self) -> None:
        self.steps: list[tuple[str, str]] = []
        self.done: list[tuple[str, str]] = []
        self.says: list[str] = []
        s = config_store.AppSettings(mode="dry-run")
        self.engine = eng_mod.FreeDiveEngine(
            s,
            on_state=lambda *_a: None,
            on_step=lambda text, status, _dt: self.steps.append((text, status)),
            on_log=lambda _m: None,
            on_say=lambda t: self.says.append(t),
            on_fly=lambda *_a: None,
            on_draw=lambda *_a: None,
            on_confirm_request=lambda *_a: None,
            on_stt_ready=lambda *_a: None,
            on_task_done=lambda st, summary: self.done.append((st, summary)),
        )

    def tearDown(self) -> None:
        self.engine.shutdown()

    def _run_sync(self, text: str) -> None:
        fut = asyncio.run_coroutine_threadsafe(self.engine._run_task_serialized(text), self.engine._loop)
        fut.result(timeout=8.0)

    def test_version_is_0_10_0(self) -> None:
        self.assertEqual(freedive.__version__, "0.10.0")

    def test_fast_lanes_all_execute_without_llm(self) -> None:
        cases = [
            ("Can you open a new job?", "new tab"),
            ("Turn you up in Google Chrome.", "volume up"),
            ("Can you play a song for Taylor Swift on YouTube?", "taylor swift"),
            ("Can you add a new tab and open YouTube in it?", "youtube"),
            ("Close trading you please.", "tradingview"),
            ("Can you close all the tabs in Google Chrome?", "close all tabs"),
        ]
        for prompt, expected_sub in cases:
            self.steps.clear()
            self.done.clear()
            self._run_sync(prompt)
            self.assertTrue(self.done, f"No completion for {prompt!r}")
            self.assertIn(expected_sub, self.done[-1][1].lower(), f"{prompt!r} -> {self.done[-1]}")

    def test_intent_gate_short_circuits_in_run_task(self) -> None:
        self.done.clear()
        self.says.clear()
        self.engine.run_task("Stop you finished it, so done.")
        self.assertEqual(self.done[-1][0], "stopped")

        self.done.clear()
        self.says.clear()
        self.engine.run_task("Good job, buddy.")
        self.assertEqual(self.done[-1][0], "done")
        self.assertTrue(self.says)


if __name__ == "__main__":
    unittest.main()
