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
    from . import __version__
    from .app import main

    _root_logger.info("Launching FreeDive v%s", __version__)
    main()
except Exception:
    _root_logger.exception("Fatal startup error")
    raise
