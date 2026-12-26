"""Location of the user's data (database, config, caches) on each platform.

Set SHAREFOLIO_DATA_DIR to use a different folder, e.g. when testing.
"""

import os
import sys
from pathlib import Path

APP_NAME = "Sharefolio"


def _default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Roaming") / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else Path.home() / ".local" / "share") / APP_NAME


_override = os.environ.get("SHAREFOLIO_DATA_DIR")
APP_DATA_DIR = Path(_override).expanduser() if _override else _default_data_dir()
APP_DATA_DIR.mkdir(parents=True, exist_ok=True)

# Folder holding templates/, static/ and translations.json. PyInstaller unpacks
# them to sys._MEIPASS.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
