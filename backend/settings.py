"""The user's settings, stored in config.json in the data folder.

The app and the MCP server that Claude starts are separate processes. Always read
settings through these functions, never keep a copy: the other process may have
changed them. A stale base currency would store wrong FX rates.
"""

import json
import locale
import os
import threading
import time

import db
import price_cache
from configs import SUPPORTED_CURRENCIES
from i18n import SUPPORTED_LANGUAGES
from paths import APP_DATA_DIR

THEMES = ["light", "dark"]

CONFIG_FILE = APP_DATA_DIR / "config.json"

_lock = threading.Lock()
_config: dict = {}
_config_version: tuple[int, int] | None = None


def _detect_base_currency() -> str:
    try:
        loc = (locale.getdefaultlocale()[0] or "").upper()
        if "_AU" in loc:
            return "AUD"
        if "_CA" in loc:
            return "CAD"
        if "_TW" in loc or loc.startswith("ZH_HANT"):
            return "TWD"
    except Exception:
        pass
    try:
        if time.tzname[0].upper() in ("AEST", "AEDT", "ACST", "ACDT", "AWST"):
            return "AUD"
    except Exception:
        pass
    return "USD"


def _detect_language() -> str:
    try:
        loc = (locale.getdefaultlocale()[0] or "").upper()
        if "ZH_TW" in loc or "ZH_HANT" in loc or "ZH_HK" in loc:
            return "zh_Hant"
    except Exception:
        pass
    return "en"


_DEFAULT_BASE_CURRENCY = _detect_base_currency()
_DEFAULT_LANGUAGE = _detect_language()


def _load() -> dict:
    global _config, _config_version
    with _lock:
        try:
            stat = CONFIG_FILE.stat()
        except FileNotFoundError:
            _config, _config_version = {}, None
            return _config
        version = (stat.st_mtime_ns, stat.st_size)
        if version != _config_version:
            with CONFIG_FILE.open() as f:
                _config = json.load(f)
            _config_version = version
        return _config


def _save(**changes) -> None:
    config = {**_load(), **changes}
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Swap in a finished file, so the other process never reads half of one
    temp_file = CONFIG_FILE.with_suffix(f".{os.getpid()}.tmp")
    with temp_file.open("w") as f:
        json.dump(config, f, indent=2)
    os.replace(temp_file, CONFIG_FILE)


def base_currency() -> str:
    return _load().get("base_currency", _DEFAULT_BASE_CURRENCY)


def language() -> str:
    value = _load().get("language", _DEFAULT_LANGUAGE)
    return value if value in SUPPORTED_LANGUAGES else "en"


def theme() -> str:
    return "dark" if _load().get("theme") == "dark" else "light"


def set_theme(value: str) -> None:
    if value not in THEMES:
        raise ValueError(value)
    _save(theme=value)


def set_language(value: str) -> None:
    if value not in SUPPORTED_LANGUAGES:
        raise ValueError(value)
    _save(language=value)


def set_base_currency(value: str) -> None:
    """Change the base currency and convert all entered FX rates to it.

    Raises LookupError, changing nothing, if a needed rate has not been downloaded.
    """
    if value not in SUPPORTED_CURRENCIES:
        raise ValueError(value)
    db.rebase_fx(base_currency(), value,
                 price_cache.load()[1] if price_cache.is_ready() else None,
                 before_commit=lambda: _save(base_currency=value))
