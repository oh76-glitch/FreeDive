import logging
from logging.handlers import RotatingFileHandler
import sys
import threading
import traceback
from pathlib import Path

_log_dir = Path.home() / ".freedive"
_log_dir.mkdir(parents=True, exist_ok=True)
_log_path = _log_dir / "freedive.log"

_handler = RotatingFileHandler(_log_path, maxBytes=1_500_000, backupCount=2, encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
_root_logger = logging.getLogger("freedive")
_root_logger.setLevel(logging.INFO)
if not _root_logger.handlers:
    _root_logger.addHandler(_handler)


def _sys_excepthook(exc_type, exc_val, exc_tb):
    _root_logger.error("Uncaught exception:\n%s", "".join(traceback.format_exception(exc_type, exc_val, exc_tb)))
    sys.__excepthook__(exc_type, exc_val, exc_tb)


def _thread_excepthook(args):
    _root_logger.error(
        "Uncaught thread exception in %s:\n%s",
        getattr(args.thread, "name", "unknown"),
        "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)),
    )


sys.excepthook = _sys_excepthook
threading.excepthook = _thread_excepthook

if sys.stdout is None or sys.stderr is None:
    _log_file = _log_path.open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

try:
    import ctypes
    from . import __version__

    # Single-instance Windows Named Mutex guard: prevents duplicate FreeDive processes fighting over mic/mouse/GPU!
    _mutex_name = "Local\\FreeDive_SingleInstance_Mutex_v1"
    _mutex_handle = ctypes.windll.kernel32.CreateMutexW(None, False, _mutex_name)
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        _root_logger.info("FreeDive is already running — focusing existing window and exiting duplicate instance.")
        try:
            hwnd_existing = ctypes.windll.user32.FindWindowW(None, "FreeDive")
            if hwnd_existing:
                ctypes.windll.user32.ShowWindow(hwnd_existing, 9)  # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(hwnd_existing)
        except Exception:
            pass
        sys.exit(0)

    from .app import main

    _root_logger.info("Launching FreeDive v%s", __version__)
    main()
except SystemExit:
    raise
except Exception:
    _root_logger.exception("Fatal startup error")
    raise
