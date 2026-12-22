import sys
import traceback
from pathlib import Path

_log_dir = Path.home() / ".freedive"
_log_dir.mkdir(parents=True, exist_ok=True)
_log_path = _log_dir / "freedive.log"

if sys.stdout is None or sys.stderr is None:
    _log_file = _log_path.open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

try:
    from .app import main

    main()
except Exception:
    _log_path.open("a", encoding="utf-8").write(traceback.format_exc() + "\n")
    raise
