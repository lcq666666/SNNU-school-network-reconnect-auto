"""Qt shell P2: theme modes, preference compatibility, offscreen smoke."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

import campus_ui_prefs as prefs


@pytest.mark.parametrize("hour,expected", [
    (0, "dark"), (6, "dark"), (7, "light"), (12, "light"),
    (18, "light"), (19, "dark"), (23, "dark"),
])
def test_auto_theme_hour_rule(hour, expected):
    assert prefs.theme_for_hour(hour) == expected
    assert prefs.resolve_theme("auto", hour) == expected


def test_resolve_theme_manual_modes_ignore_hour():
    assert prefs.resolve_theme("light", 23) == "light"
    assert prefs.resolve_theme("dark", 12) == "dark"


def test_theme_preference_auto_roundtrip_and_legacy_values(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "data_directory", lambda: tmp_path)
    assert prefs.load_theme_mode(default="auto") == "auto"
    assert prefs.save_theme("auto") is True
    assert prefs.load_theme_mode() == "auto"
    # Old Tk shell only understands light/dark: auto must resolve, not leak.
    assert prefs.load_theme() in ("light", "dark")
    # Values written by older versions stay valid.
    assert prefs.save_theme("dark") is True
    assert prefs.load_theme_mode() == "dark"
    assert prefs.load_theme() == "dark"
    assert prefs.save_theme("solarized") is False


@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _window(qapp, mode="light", hour=12):
    from campus_qt_ui import CampusMainWindow

    saved = []
    window = CampusMainWindow(
        theme_mode=mode,
        persist_theme=lambda m: saved.append(m) or True,
        hour_provider=lambda: hour,
    )
    window.show()
    qapp.processEvents()
    return window, saved


def test_qt_window_builds_and_switches_pages(qapp):
    window, _saved = _window(qapp)
    try:
        assert window.current_page == "overview"
        for page in ("priority", "guard", "settings", "overview"):
            window.show_page(page)
            qapp.processEvents()
            assert window.current_page == page
        with pytest.raises(ValueError):
            window.show_page("nope")
    finally:
        window.close()


def test_qt_theme_switching_and_auto(qapp):
    window, saved = _window(qapp, mode="auto", hour=23)
    try:
        assert window.theme_mode == "auto"
        assert window.effective_theme == "dark"
        window.set_theme_mode("light")
        assert window.effective_theme == "light"
        window.set_theme_mode("dark")
        assert window.effective_theme == "dark"
        assert saved == ["light", "dark"]
        with pytest.raises(ValueError):
            window.set_theme_mode("neon")
    finally:
        window.close()


def test_qt_overview_distinguishes_windows_route_from_physical_egress(qapp):
    from campus_ui_state import UiState

    window, _saved = _window(qapp)
    try:
        kicker = window._overview_widgets["kicker"]
        window.render(UiState(windows_egress_alias="Meta"))
        assert kicker.text() == "Windows 选路 · Meta（物理出口待确认）"
        window.render(UiState(active_path="wifi", windows_egress_alias="WLAN"))
        assert kicker.text() == "当前出口 · SNNU WI-FI"
        window.render(UiState())
        assert kicker.text() == "当前出口 · 待确认"
    finally:
        window.force_close()


def test_qt_overview_renders_snapshot_and_emits_commands(qapp):
    from campus_qt_ui import demo_state
    from campus_ui_state import OVERALL_OFFLINE, UiState

    window, _saved = _window(qapp)
    try:
        window.render(UiState(overall=OVERALL_OFFLINE, headline="全部不可用"))
        qapp.processEvents()
        assert window._overview_widgets["big"].text() == "离线"
        window.render(demo_state())
        assert window._overview_widgets["big"].text() == "网络正常"
        seen = []
        window.command_requested.connect(seen.append)
        window.command_requested.emit("detect_now")
        assert seen == ["detect_now"]
    finally:
        window.close()
