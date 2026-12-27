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

    def test_version_is_1_1_0(self) -> None:
        self.assertEqual(freedive.__version__, "1.1.0")

    def test_v110_apex_intelligence_and_log_regressions(self) -> None:
        from freedive import web_intel

        # 1. YouTube video ID extractor + XML/JSON3 caption cleaner + speakable TL;DR
        self.assertEqual(web_intel.extract_youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=60s"), "dQw4w9WgXcQ")
        self.assertEqual(web_intel.extract_youtube_video_id("https://youtu.be/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(web_intel.extract_youtube_video_id("https://www.youtube.com/shorts/dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(web_intel.extract_youtube_video_id("https://www.google.com/maps"))

        xml_sample = '<transcript><text start="0" dur="3">Turn the crown &amp; clockwise 30 times.</text><text start="3" dur="2">Stop gently.</text></transcript>'
        self.assertEqual(web_intel._clean_xml_captions(xml_sample), "Turn the crown & clockwise 30 times. Stop gently.")
        json3_sample = '{"events":[{"segs":[{"utf8":"Wind"},{"utf8":" clockwise."}]},{"segs":[{"utf8":"Done."}]}]}'
        self.assertEqual(web_intel._clean_xml_captions(json3_sample), "Wind clockwise. Done.")
        self.assertIn("Turn crown clockwise", web_intel.speakable_tldr("• Turn crown clockwise 30 times.\n• Set the time."))

        # 2. Self-UI echo & ambient fragments from freedive.log are dropped in 0ms
        self.assertEqual(
            eng_mod.FreeDiveEngine.classify_intent("Control Space, I share this mic Press to talk, Control Space, I share this mic")[0],
            "ignore",
        )
        self.assertEqual(eng_mod.FreeDiveEngine.classify_intent("to you, Tom.")[0], "ignore")
        self.assertEqual(eng_mod.FreeDiveEngine.classify_intent("Can you take us?")[0], "ignore")

        # 3. Real 2026-12-26 / 2026-12-27 log utterances route instantly via Apex fast-lanes
        v110_cases = [
            (
                "Listen, I need you to open a YouTube video on how to wind the watch, or like how to wind an automatic watch and give me a summary. I don't want to watch the videos there. Give me a really concise summary and if you don't have a model built in, use Antigravity or the Gemini.",
                "how to wind an automatic watch",
            ),
            (
                "Open YouTube, open Mr. Beast and make open the latest YouTube video for Mr. Beast and make it the 10th minute, minute number 10 and start it from minute number 10.",
                'playing "mrbeast" latest video on youtube from 10:00',
            ),
            ("Open your tube and set MrBeast", 'searched youtube for "mrbeast"'),
            ("Open Google Maps and Google Chrome.", "google maps"),
            ("I'll open Google Chrome.", "google chrome"),
            ("Summarize this page please.", "current page/video"),
        ]
        for prompt, expected_sub in v110_cases:
            self.done.clear()
            self._run_sync(prompt)
            self.assertTrue(self.done, f"No completion for {prompt!r}")
            self.assertIn(expected_sub, self.done[-1][1].lower(), f"{prompt!r} -> {self.done[-1]}")

    def test_v104_all_human_benchmark_classifiers_and_grids(self) -> None:
        import numpy as np
        from freedive import reflex_runner

        # 1. URL-based classification across ALL 8 Human Benchmark tests
        url_cases = [
            ("https://humanbenchmark.com/tests/reactiontime", "reactiontime"),
            ("https://humanbenchmark.com/tests/aim", "aim"),
            ("https://humanbenchmark.com/tests/number-memory", "number-memory"),
            ("https://humanbenchmark.com/tests/verbal-memory", "verbal-memory"),
            ("https://humanbenchmark.com/tests/chimp", "chimp"),
            ("https://humanbenchmark.com/tests/sequence", "sequence"),
            ("https://humanbenchmark.com/tests/memory", "visual-memory"),
            ("https://humanbenchmark.com/tests/typing", "typing"),
            # Dashboard / homepage MUST return unknown (never hijack with Reaction Time!)
            ("https://humanbenchmark.com/dashboard", "unknown"),
            ("https://humanbenchmark.com/", "unknown"),
            ("https://www.google.com/search?q=memory+exam", "unknown"),
        ]
        for url, expected in url_cases:
            got = reflex_runner.classify_human_benchmark_page(url, [], [])
            self.assertEqual(got, expected, f"URL={url!r} -> {got!r} != {expected!r}")

        # 2. Heading / UIA-only classification when URL bar is unavailable
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Number Memory", "The average person can remember 7 numbers"], ["Start"]),
            "number-memory",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Verbal Memory Test"], ["SEEN", "NEW"]),
            "verbal-memory",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Sequence Memory Test", "Memorize the pattern"], ["Start"]),
            "sequence",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Visual Memory Test", "Memorize the squares"], ["Start"]),
            "visual-memory",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Are You Smarter Than a Chimpanzee?"], ["Start Test"]),
            "chimp",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Typing Test", "Start typing to begin."], []),
            "typing",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Aim Trainer", "Hit 30 targets as quickly as you can"], []),
            "aim",
        )
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Reaction Time Test", "When the red box turns green"], []),
            "reactiontime",
        )
        # Unrelated page with generic text MUST NOT hijack!
        self.assertEqual(
            reflex_runner.classify_human_benchmark_page("", ["Welcome to YouTube"], ["Home", "Shorts"]),
            "unknown",
        )

        # 3. Whisper slip normalization for new benchmark phrases
        self.assertEqual(eng_mod.FreeDiveEngine.normalize_english_intent("Do the shrimp test"), "Do the chimp test")
        self.assertEqual(
            eng_mod.FreeDiveEngine.normalize_english_intent("Start sequence of memory"),
            "Start sequence memory",
        )

        # 4. Synthetic 3x3 (Sequence Memory) and 4x4 (Visual Memory) tile grid detection + lit cell brightness
        for n_grid, lit_cells in [(3, {(1, 2)}), (4, {(0, 1), (2, 3), (3, 0)})]:
            frame = np.zeros((720, 1280, 4), dtype=np.uint8)
            frame[:, :, :3] = (240, 240, 240)
            # Blue playfield (#2B87D1 -> BGR 209, 135, 43)
            frame[80:620, :, 0] = 209
            frame[80:620, :, 1] = 135
            frame[80:620, :, 2] = 43
            tile_sz = 72
            gap = 14
            total = n_grid * tile_sz + (n_grid - 1) * gap
            x0 = (1280 - total) // 2
            y0 = 210
            for r_i in range(n_grid):
                for c_i in range(n_grid):
                    ty0 = y0 + r_i * (tile_sz + gap)
                    tx0 = x0 + c_i * (tile_sz + gap)
                    if (r_i, c_i) in lit_cells:
                        frame[ty0 : ty0 + tile_sz, tx0 : tx0 + tile_sz, :3] = (255, 255, 255)
                    else:
                        # Dark blue tile (#2573C1 -> BGR 193, 115, 37)
                        frame[ty0 : ty0 + tile_sz, tx0 : tx0 + tile_sz, 0] = 193
                        frame[ty0 : ty0 + tile_sz, tx0 : tx0 + tile_sz, 1] = 115
                        frame[ty0 : ty0 + tile_sz, tx0 : tx0 + tile_sz, 2] = 37
            pf = reflex_runner.detect_blue_playfield(frame)
            self.assertIsNotNone(pf)
            assert pf is not None
            grid = reflex_runner.detect_tile_grid_in_frame(frame, pf)
            self.assertIsNotNone(grid, f"Failed to detect {n_grid}x{n_grid} grid")
            assert grid is not None
            rb, cb = grid
            self.assertEqual(len(rb), n_grid)
            self.assertEqual(len(cb), n_grid)
            bright = reflex_runner._sample_cell_brightness(frame, rb, cb)
            detected_lit = {(int(r_i), int(c_i)) for r_i, c_i in np.argwhere(bright > 205.0)}
            self.assertEqual(detected_lit, lit_cells)

        # 5. Yellow Start / Start Test (#FFD154) CTA button pixel fallback detector
        yframe = np.zeros((720, 1280, 4), dtype=np.uint8)
        yframe[80:620, :, 0] = 209
        yframe[80:620, :, 1] = 135
        yframe[80:620, :, 2] = 43
        # Draw #FFD154 button centered at (640, 450), size 140x48 (BGR = 84, 209, 255)
        yframe[426:474, 570:710, 0] = 84
        yframe[426:474, 570:710, 1] = 209
        yframe[426:474, 570:710, 2] = 255
        ypf = reflex_runner.detect_blue_playfield(yframe)
        self.assertIsNotNone(ypf)
        assert ypf is not None
        ypt = reflex_runner._find_yellow_button_in_frame(yframe, ypf)
        self.assertIsNotNone(ypt)
        assert ypt is not None
        self.assertLessEqual(abs(ypt[0] - 640), 2)
        self.assertLessEqual(abs(ypt[1] - 450), 2)

    def test_v101_log_bug_regressions(self) -> None:
        # 1. _send_hotkey uses backend.post(OSEvent(...)), NEVER backend.press()!
        posted = []
        fake_backend = mock.MagicMock()
        fake_backend.post.side_effect = lambda ev: posted.append((ev.kind, ev.key))
        eng_mod._send_hotkey(["ctrl", "t"], backend=fake_backend)
        self.assertEqual(posted, [("key_down", "control"), ("key_down", "t"), ("key_up", "t"), ("key_up", "control")])

        # 2. Chromium ARIA buttons with enabled=False still parse cleanly for `press #35`
        t_dis = ElementTable(
            table="wa",
            frame_seq=1,
            width=448,
            height=252,
            elements={35: {"role": "button", "title": "New chat", "x": 100, "y": 40, "w": 30, "h": 30, "enabled": False}},
        )
        c35 = fp._normalize_line("press #35", 448, 252, t_dis)
        self.assertIsNotNone(c35)
        assert c35 is not None
        self.assertEqual(c35.verb, "el_press")
        self.assertEqual(c35.args.get("el"), 35)

        # 2b. Trailing commentary after `click #30 link "Human Benchmark" to navigate...` strips cleanly!
        t_hb = ElementTable(
            table="hb",
            frame_seq=1,
            width=448,
            height=252,
            elements={30: {"role": "link", "title": "Human Benchmark", "x": 120, "y": 90, "w": 120, "h": 20}},
        )
        c30 = fp._normalize_line('click #30 link "Human Benchmark" to navigate directly to the site', 448, 252, t_hb)
        self.assertIsNotNone(c30)
        assert c30 is not None
        self.assertEqual(c30.verb, "el_press")
        self.assertEqual(c30.args.get("el"), 30)

        # 2c. Reflex Aim Trainer target centroid detection on synthetic Human Benchmark frame
        import numpy as np
        from freedive import reflex_runner

        frame = np.zeros((720, 1280, 4), dtype=np.uint8)
        frame[:, :, :3] = (240, 240, 240)  # browser chrome/page background
        # Blue playfield (#2B87D1 -> BGR 209, 135, 43) at y=100..580, x=0..1280
        frame[100:580, :, 0] = 209
        frame[100:580, :, 1] = 135
        frame[100:580, :, 2] = 43
        # Simulate BOTH thin header text AND a huge 400x80px white "Aim Trainer" start-screen heading!
        frame[125:140, 560:720, :3] = (255, 255, 255)
        frame[210:285, 440:840, :3] = (255, 255, 255)
        # Draw a 90px circular white bullseye target centered at (820, 390)
        yy, xx = np.ogrid[:720, :1280]
        dist = np.sqrt((xx - 820) ** 2 + (yy - 390) ** 2)
        bullseye = (dist <= 45) & ((dist >= 34) | ((dist <= 24) & (dist >= 14)) | (dist <= 7))
        frame[bullseye, :3] = (248, 248, 248)
        pf = reflex_runner.detect_blue_playfield(frame)
        self.assertIsNotNone(pf)
        assert pf is not None
        pt = reflex_runner.find_aim_target_in_frame(frame, pf)
        self.assertIsNotNone(pt)
        assert pt is not None
        self.assertLessEqual(abs(pt[0] - 820), 4, f"Target X off: {pt}")
        self.assertLessEqual(abs(pt[1] - 390), 4, f"Target Y off: {pt}")

        # 3. Incomplete fragment "Can you?" is ignored in 0ms
        self.assertEqual(eng_mod.FreeDiveEngine.classify_intent("Can you?")[0], "ignore")

        # 4. Real user utterances from freedive.log execute via instant fast-lanes
        extra_cases = [
            ("Then you open a new tab.", "new tab"),
            ("up in a new tab and have Google on.", "google"),
            ("Open a new tab and have Google on.", "google"),
            ("Can you open Google Chrome and open TradingView?", "tradingview"),
            ("Can you open Gemini up?", "gemini"),
            ("Can you open Gemini app?", "gemini"),
            ("Can you go to minute 5?", "minute 5"),
            ("Open Google Crop.", "google chrome"),
            ("Can you search YouTube and type MrBeast?", 'searched youtube for "mrbeast"'),
            ("Can you play a song for Tidal Swift?", 'playing "taylor swift" on youtube'),
            ("Can you open YouTube Taylor Swift?", 'searched youtube for "taylor swift"'),
            ("YouTube Taylor Swift please.", 'searched youtube for "taylor swift"'),
            ("Can you search for Taylor Swift and play the first music?", 'playing "taylor swift" on youtube'),
            ("Can you open Word documents?", "microsoft word"),
        ]
        for prompt, expected_sub in extra_cases:
            self.done.clear()
            self._run_sync(prompt)
            self.assertTrue(self.done, f"No completion for {prompt!r}")
            self.assertIn(expected_sub, self.done[-1][1].lower(), f"{prompt!r} -> {self.done[-1]}")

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


class TestSkydiveUpgrades(unittest.TestCase):
    def test_mid_task_steering_without_restart(self) -> None:
        steps: list[str] = []
        s = config_store.AppSettings(mode="dry-run")
        eng = eng_mod.FreeDiveEngine(
            s,
            on_state=lambda *_a: None,
            on_step=lambda text, _st, _dt: steps.append(text),
            on_log=lambda _m: None,
            on_say=lambda _t: None,
            on_fly=lambda *_a: None,
            on_draw=lambda *_a: None,
            on_confirm_request=lambda *_a: None,
            on_stt_ready=lambda *_a: None,
            on_task_done=lambda *_a: None,
        )
        try:
            eng._busy = True
            eng.run_task("No, click the other file")
            pulled = eng.pull_steering()
            self.assertEqual(pulled, ["No, click the other file"])
            self.assertEqual(eng.pull_steering(), [])
            self.assertTrue(any("Steered:" in st for st in steps))
        finally:
            eng._busy = False
            eng.shutdown()

    def test_teach_mode_detection_and_uia_annotations(self) -> None:
        for t in (
            "Show me where the save button is",
            "Where is the search bar?",
            "Highlight the settings menu",
            "Point out the download icon",
            "Teach me how to export a PDF",
        ):
            self.assertTrue(fp.is_teach_request(t), f"Expected teach=True for {t!r}")
        for t in ("Open Chrome", "Click Save", "Play Taylor Swift on YouTube"):
            self.assertFalse(fp.is_teach_request(t), f"Expected teach=False for {t!r}")

        self.assertEqual(fp._parse_meta_directive('highlight #5 "Search bar"'), ("ui_highlight", (5, "Search bar")))
        self.assertEqual(fp._parse_meta_directive('circle #9 "Save"'), ("ui_circle", (9, "Save")))
        self.assertEqual(fp._parse_meta_directive('arrow #1 "Click here"'), ("ui_arrow", (1, "Click here")))
        self.assertEqual(fp._parse_meta_directive('show_note #5 "Type URL here"'), ("ui_show_note", (5, "Type URL here")))
        self.assertEqual(fp._parse_meta_directive('show_note 500 300 "Helpful tip"'), ("xy_show_note", (500, 300, "Helpful tip")))
        self.assertEqual(fp._parse_meta_directive("clear_annotations"), ("clear_annotations", None))

    def test_overlay_style_and_cursor_speed_commands(self) -> None:
        self.assertEqual(win_helpers.parse_color_name("dark gray"), "#1F2428")
        self.assertEqual(win_helpers.parse_color_name("yellow"), "#FACC15")
        self.assertEqual(win_helpers.parse_color_name("#123abc"), "#123ABC")

        styles: list[dict] = []
        speeds: list[str] = []
        draws: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            with mock.patch.object(config_store, "SETTINGS_PATH", p):
                s = config_store.AppSettings(mode="dry-run")
                eng = eng_mod.FreeDiveEngine(
                    s,
                    on_state=lambda *_a: None,
                    on_step=lambda *_a: None,
                    on_log=lambda _m: None,
                    on_say=lambda _t: None,
                    on_fly=lambda *_a: None,
                    on_draw=lambda verb, _a: draws.append(verb),
                    on_confirm_request=lambda *_a: None,
                    on_stt_ready=lambda *_a: None,
                    on_task_done=lambda *_a: None,
                    on_style_change=lambda st: styles.append(st),
                    on_speed_change=lambda sp: speeds.append(sp),
                )
                try:
                    eng.run_task("Change the text background to dark gray")
                    self.assertEqual(eng.settings.overlay_bg_color, "#1F2428")
                    self.assertTrue(styles)

                    eng.run_task("Set overlay opacity to 80%")
                    self.assertEqual(eng.settings.overlay_opacity, 0.8)

                    eng.run_task("Set cursor speed to slow")
                    self.assertEqual(eng.settings.cursor_speed, "slow")
                    self.assertEqual(speeds[-1], "slow")

                    eng.run_task("Clear all annotations")
                    self.assertIn("clear", draws)
                finally:
                    eng.shutdown()

    def test_high_stakes_safeguard_detection(self) -> None:
        from freefall.commands import Command

        c_send = Command("el_press", {"el": 4}, "press #4", 0)
        self.assertIsNotNone(fp.detect_high_stakes_action(c_send, "Send message", "WhatsApp - Google Chrome"))
        self.assertIsNotNone(fp.detect_high_stakes_action(c_send, "Place your order", "Amazon Checkout"))
        self.assertIsNotNone(fp.detect_high_stakes_action(c_send, "Delete permanently", "File Explorer"))
        self.assertIsNone(fp.detect_high_stakes_action(c_send, "Search", "Google Chrome"))

        c_sdel = Command("press", {"keys": ["shift", "delete"]}, "press shift+delete", 0)
        self.assertIsNotNone(fp.detect_high_stakes_action(c_sdel, "", "Documents"))

        c_ce = Command("press", {"keys": ["ctrl", "return"]}, "press ctrl+return", 0)
        self.assertIsNotNone(fp.detect_high_stakes_action(c_ce, "", "Inbox - Gmail - Google Chrome"))
        self.assertIsNone(fp.detect_high_stakes_action(c_ce, "", "Untitled - Notepad"))

    def test_agent_input_shield_and_settings_persistence(self) -> None:
        win_helpers.mark_agent_input(0.25)
        self.assertTrue(win_helpers.is_agent_injecting())

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            with mock.patch.object(config_store, "SETTINGS_PATH", p):
                s = config_store.AppSettings(
                    cursor_speed="slow",
                    mic_muted=True,
                    high_stakes_guard=True,
                    human_override=True,
                    overlay_bg_color="#1F2428",
                    overlay_text_color="#FACC15",
                    overlay_opacity=0.82,
                )
                config_store.save_settings(s)
                loaded = config_store.load_settings()
                self.assertEqual(loaded.cursor_speed, "slow")
                self.assertTrue(loaded.mic_muted)
                self.assertEqual(loaded.overlay_bg_color, "#1F2428")
                self.assertEqual(loaded.overlay_text_color, "#FACC15")
                self.assertAlmostEqual(loaded.overlay_opacity, 0.82, places=2)


if __name__ == "__main__":
    unittest.main()
