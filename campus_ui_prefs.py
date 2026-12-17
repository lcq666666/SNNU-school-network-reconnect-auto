"""Presentation-only UI preferences. Never read by the network state machine.

Stored in a file of its own so the existing config schema, credentials and
guard/autostart settings stay untouched across upgrades.

Theme modes: ``light`` (A daytime), ``dark`` (B nighttime) and ``auto``
(daytime 07:00-19:00, nighttime otherwise). Values written by older
versions (``light`` / ``dark``) stay valid.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from campus_install import atomic_json, data_directory

THEME_FILE = "ui-theme.json"
VALID_MODES = ("light", "dark", "auto")
DAY_START_HOUR = 7
DAY_END_HOUR = 19


def _path() -> Path:
    return Path(data_directory()) / THEME_FILE


def theme_for_hour(hour: int) -> str:
    """Pure auto-theme rule: 07:00-19:00 is daytime, the rest nighttime."""
    return "light" if DAY_START_HOUR <= hour % 24 < DAY_END_HOUR else "dark"


def resolve_theme(mode: str, hour: int | None = None) -> str:
    """Resolve a stored mode to the effective ``light`` / ``dark`` theme."""
    if mode in ("light", "dark"):
        return mode
    if hour is None:
        hour = datetime.now().hour
    return theme_for_hour(hour)


def load_theme_mode(default: str = "light") -> str:
    """Read the saved mode (light/dark/auto); fall back to ``default``."""
    if default not in VALID_MODES:
        default = "light"
    try:
        raw = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default
    mode = raw.get("theme") if isinstance(raw, dict) else None
    return mode if mode in VALID_MODES else default


def load_theme() -> str:
    """Effective theme for callers that only understand light/dark.

    Keeps the old Tk shell working when the Qt shell saved ``auto``:
    the stored mode is resolved by the current hour instead of being
    passed through.
    """
    return resolve_theme(load_theme_mode())


def save_theme(mode: str) -> bool:
    """Persist an appearance choice. Returns False for invalid modes or IO errors."""
    if mode not in VALID_MODES:
        return False
    try:
        atomic_json(_path(), {"theme": mode})
    except OSError:
        return False
    return True
