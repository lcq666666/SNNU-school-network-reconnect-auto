"""Qt guard/settings pages P4: mapping, validation, offscreen smoke."""
from __future__ import annotations

import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from campus_qt_settings import (
    NUMBER_KEYS,
    OLD_SAVE_KEYS,
    SETTINGS_SPEC,
    CredentialsDialog,
    GuardPage,
    ProxyCompatDialog,
    SettingsPage,
    checklist_markdown,
    settings_payload,
    validate_number,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_spec_covers_every_old_save_key():
    spec_keys = {spec.key for spec in SETTINGS_SPEC}
    assert OLD_SAVE_KEYS <= spec_keys
    assert len(spec_keys) == len(SETTINGS_SPEC)


def test_checklist_doc_matches_spec():
    doc = Path("docs/P4旧设置逐项对照清单.md").read_text(encoding="utf-8")
    assert doc == checklist_markdown()
    for spec in SETTINGS_SPEC:
        assert f"`{spec.key}`" in doc
        assert spec.new_location in doc


def test_validate_number_ranges():
    assert validate_number("interval", "15") == (True, 15, "")
    assert validate_number("interval", "4")[0] is False
    assert validate_number("interval", "121")[0] is False
    assert validate_number("threshold", "abc")[0] is False
    assert validate_number("cooldown", "")[0] is False
    for key in NUMBER_KEYS:
        assert validate_number(key, "999999")[0] is False


def test_settings_payload_old_rules():
    assert settings_payload("ssid", "  ") == {"ssid": "SNNU"}
    assert settings_payload("ssid", " Dorm ") == {"ssid": "Dorm"}
    assert settings_payload("proxy_endpoint", "") == {
        "proxy_endpoint": None}
    assert settings_payload("yys", "") == {"yys": ""}
    assert settings_payload("clash_auto_proxy", None) == {
        "clash_auto_proxy": None}


def test_guard_switches_emit_save_and_log(app):
    page = GuardPage({"lifeline_enabled": True}, events=("事件一",))
    seen = []
    page.command_requested.connect(lambda c, p: seen.append((c, p)))
    page.switches["autostart"].button.click()
    assert seen[-1] == ("save_settings", {"autostart": True})
    assert "已保存" in page.toast.text()
    page.command_requested.emit("open_log", None)
    assert seen[-1] == ("open_log", None)
    assert page.reboot_row.is_checked() is False
    assert page.session_row.is_checked() is True


def test_settings_illegal_number_emits_nothing(app):
    page = SettingsPage({"interval": 15})
    seen = []
    page.command_requested.connect(lambda c, p: seen.append((c, p)))
    assert page.apply_number_text("interval", "abc") is False
    assert page.apply_number_text("interval", "999") is False
    assert seen == []
    assert "未保存" in page.toast.text()
    assert page.apply_number_text("interval", "20") is True
    assert seen == [("save_settings", {"interval": 20})]


@pytest.mark.parametrize(("text", "commit_key"), [
    ("999", Qt.Key.Key_Return),
    ("abc", Qt.Key.Key_Tab),
    ("", Qt.Key.Key_Return),
    ("999", Qt.Key.Key_Up),
])
def test_settings_rejects_entire_invalid_keyboard_edit(app, text, commit_key):
    page = SettingsPage({"interval": 15})
    page.set_advanced_visible(True)
    page.show()
    app.processEvents()
    spin = page._controls["interval"]
    edits = []
    page.command_requested.connect(lambda command, payload: edits.append((command, payload)))
    try:
        spin.setFocus()
        spin.selectAll()
        if text:
            QTest.keyClicks(spin.lineEdit(), text)
        else:
            QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Backspace)
        page.refresh({"interval": 15})
        assert spin.text() == text

        QTest.keyClick(spin.lineEdit(), commit_key)
        app.processEvents()
        assert edits == []
        assert spin.text() == "15"
        assert "未保存" in page.toast.text()

        spin.setFocus()
        spin.selectAll()
        QTest.keyClicks(spin.lineEdit(), "20")
        QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Up)
        QTest.keyClick(spin.lineEdit(), Qt.Key.Key_Return)
        assert edits == [("save_settings", {"interval": 21})]
        assert spin.text() == "21"
    finally:
        page.close()


def test_settings_advanced_toggle_and_daily(app):
    page = SettingsPage({"yys": "unicom"})
    assert page.advanced.isHidden() is True
    page.set_advanced_visible(True)
    assert page.advanced.isHidden() is False
    seen = []
    page.command_requested.connect(lambda c, p: seen.append((c, p)))
    page.update_row.button.click()
    assert seen[-1][0] == "save_settings"
    assert "update_check_enabled" in seen[-1][1]


def test_credentials_dialog_masks_password(app):
    dialog = CredentialsDialog("student01")
    assert dialog.password_edit.echoMode() == QLineEdit.EchoMode.Password
    got = []
    dialog.submitted.connect(lambda u, p: got.append((u, p)))
    dialog.password_edit.setText("secret")
    dialog._on_save()
    assert got == [("student01", "secret")]
    assert dialog.password_edit.text() == ""


def test_proxy_dialog_commands(app):
    dialog = ProxyCompatDialog(report="系统代理：已开启")
    seen = []
    dialog.command_requested.connect(lambda c, p: seen.append(c))
    dialog.report_button.click()
    assert dialog.report_label.isHidden() is False
    dialog.command_requested.emit("proxy_recheck", None)
    assert seen == ["proxy_recheck"]


def test_main_window_wires_guard_and_settings(app):
    from campus_qt_ui import CampusMainWindow

    window = CampusMainWindow(theme_mode="light",
                              persist_theme=lambda mode: True)
    window.show_page("guard")
    assert window.current_page == "guard"
    window.show_page("settings")
    assert window.current_page == "settings"
    seen = []
    window.settings_command_requested.connect(
        lambda c, p: seen.append((c, p)))
    window.settings_page.apply_number_text("threshold", "5")
    assert seen == [("save_settings", {"threshold": 5})]
