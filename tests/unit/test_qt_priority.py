"""Qt priority page P3: pure mapping logic plus offscreen smoke."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from campus_qt_priority import (
    BackupWifiEntry,
    add_entries,
    config_from_entries,
    entries_from_config,
    last_success_text,
    move_entry,
    remove_entry,
    set_entry_enabled,
    visible_text,
)

ENTRIES = [
    BackupWifiEntry("手机热点", enabled=True, visible=True),
    BackupWifiEntry("办公室网络", enabled=False, visible=False,
                    last_success="12 月 15 日"),
    BackupWifiEntry("宿舍路由器", enabled=True),
]


def test_entries_from_config_uses_existing_keys_and_snapshot():
    rows = entries_from_config(
        ["手机热点", "SNNU", "办公室网络", "手机热点", ""],
        ["办公室网络", "不存在的网络"],
        visible={"手机热点": True, "办公室网络": False},
        last_success={"办公室网络": "12 月 15 日"},
    )
    assert [row.name for row in rows] == ["手机热点", "办公室网络"]
    assert rows[0].enabled is True and rows[0].visible is True
    assert rows[0].last_success is None
    assert rows[1].enabled is False and rows[1].visible is False
    assert rows[1].last_success == "12 月 15 日"


def test_config_from_entries_roundtrip():
    assert config_from_entries(ENTRIES) == {
        "backup_wifi_profiles": ["手机热点", "办公室网络", "宿舍路由器"],
        "backup_wifi_disabled": ["办公室网络"],
    }
    moved = move_entry(ENTRIES, 2, 0)
    assert config_from_entries(moved)["backup_wifi_profiles"] == [
        "宿舍路由器", "手机热点", "办公室网络"]
    assert config_from_entries(moved)["backup_wifi_disabled"] == [
        "办公室网络"]


def test_move_entry_clamps_and_toggle_remove():
    assert [e.name for e in move_entry(ENTRIES, 0, 99)] == [
        "办公室网络", "宿舍路由器", "手机热点"]
    assert move_entry([], 0, 1) == []
    toggled = set_entry_enabled(ENTRIES, "办公室网络", True)
    assert config_from_entries(toggled)["backup_wifi_disabled"] == []
    assert [e.name for e in remove_entry(ENTRIES, "手机热点")] == [
        "办公室网络", "宿舍路由器"]


def test_add_entries_dedupes_and_skips_campus():
    added = add_entries(ENTRIES, ["宿舍路由器", "图书馆访客", "SNNU",
                                  "图书馆访客", "  "])
    assert [e.name for e in added] == [
        "手机热点", "办公室网络", "宿舍路由器", "图书馆访客"]
    assert added[-1].enabled is True
    assert added[-1].visible is None  # unknown, never guessed


def test_row_text_never_invents_visibility_or_history():
    assert visible_text(BackupWifiEntry("x")) == "附近可见：未知"
    assert visible_text(BackupWifiEntry("x", visible=True)) == "附近可见"
    assert visible_text(BackupWifiEntry("x", visible=False)) == "不在附近"
    assert last_success_text(BackupWifiEntry("x")) == "上次成功 —"
    assert last_success_text(
        BackupWifiEntry("x", last_success="昨天")) == "上次成功 昨天"


@pytest.fixture(scope="module")
def qapp():
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _page(qapp, confirm=True):
    from campus_qt_priority import PriorityPage

    commands = []
    page = PriorityPage(
        ENTRIES,
        ["手机热点", "图书馆访客", "SNNU", "宿舍路由器"],
        confirm_test=lambda _name: confirm,
    )
    page.command_requested.connect(
        lambda command, payload: commands.append((command, payload)))
    page.resize(820, 640)
    page.show()
    qapp.processEvents()
    return page, commands


def test_priority_page_edits_emit_save_immediately(qapp):
    page, commands = _page(qapp)
    try:
        page.move_backup(2, 0)
        assert commands[-1] == ("save_backup_wifi", {
            "backup_wifi_profiles": ["宿舍路由器", "手机热点", "办公室网络"],
            "backup_wifi_disabled": ["办公室网络"],
        })
        page.set_enabled("办公室网络", True)
        assert commands[-1][1]["backup_wifi_disabled"] == []
        page.remove("手机热点")
        assert commands[-1][1]["backup_wifi_profiles"] == [
            "宿舍路由器", "办公室网络"]
        assert "不会删除 Windows" in page._toast.text()
        page.add_names(["图书馆访客", "图书馆访客"])
        assert [e.name for e in page.entries][-1] == "图书馆访客"
        assert commands[-1][0] == "save_backup_wifi"
    finally:
        page.close()


def test_priority_page_test_command_needs_confirmation(qapp):
    page, commands = _page(qapp, confirm=True)
    try:
        page.test("手机热点")
        assert commands[-1] == ("test_saved_wifi", "手机热点")
    finally:
        page.close()
    page, commands = _page(qapp, confirm=False)
    try:
        page.test("手机热点")
        assert commands == []
    finally:
        page.close()


def test_add_dialog_search_filter_and_selection(qapp):
    from PySide6.QtCore import Qt

    from campus_qt_priority import AddBackupDialog

    dialog = AddBackupDialog(
        ["手机热点", "图书馆访客", "宿舍路由器", "SNNU"],
        already_added=["手机热点"],
    )
    dialog.show()
    qapp.processEvents()
    try:
        assert dialog.list.count() == 3  # SNNU never offered as backup
        dialog.search.setText("图书馆")
        qapp.processEvents()
        visible = [dialog.list.item(i).data(Qt.ItemDataRole.UserRole)
                   for i in range(dialog.list.count())
                   if not dialog.list.item(i).isHidden()]
        assert visible == ["图书馆访客"]
        dialog.search.setText("")
        for i in range(dialog.list.count()):
            item = dialog.list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == "图书馆访客":
                item.setCheckState(Qt.CheckState.Checked)
        assert dialog.selected_names() == ["图书馆访客"]
    finally:
        dialog.close()


def test_main_window_priority_page_wired(qapp):
    from campus_qt_ui import CampusMainWindow

    commands = []
    window = CampusMainWindow(theme_mode="light",
                              persist_theme=lambda _m: True,
                              hour_provider=lambda: 12)
    window.priority_command_requested.connect(
        lambda command, payload: commands.append((command, payload)))
    window.show()
    window.show_page("priority")
    qapp.processEvents()
    try:
        assert window.current_page == "priority"
        window.priority_page.move_backup(1, 0)
        assert commands[-1][0] == "save_backup_wifi"
        assert commands[-1][1]["backup_wifi_profiles"] == [
            "办公室网络", "手机热点"]
    finally:
        window.close()
