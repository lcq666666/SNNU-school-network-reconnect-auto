"""Qt controller P5: command routing, persistence, fallback, tray wiring."""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

import campus_reconnect_tray as tray
from campus_qt_controller import (
    QtController,
    QtDeps,
    normalize_settings_payload,
    select_ui_backend,
)
from campus_qt_ui import CampusMainWindow, demo_state


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class FakeApp:
    def __init__(self):
        self.log = logging.getLogger("test.qt_controller")
        self.config = {
            "lifeline_enabled": False, "allow_manual_proxy_recovery": False,
            "remote_restart_enabled": False, "yys": "mobile",
            "update_check_enabled": True, "failover_mode": "MONITOR",
            "backup_wifi_profiles": ["手机热点"],
            "backup_wifi_disabled": [], "ssid": "SNNU", "paused": True,
        }
        self.state = {"last_ok": "12:00:00"}
        self.stop_event = threading.Event()
        self.icon = None
        self.root = None
        self._qt_controller = None
        self._commands = queue.Queue()
        self.ui_actions = []
        self.calls = []
        self.notifications = []
        self._repair_busy = threading.Event()
        self._lifeline_busy = threading.Event()
        self._snapshot_source = object()
        self._consent_version = 0
        self._config_lock = threading.RLock()
        self._automatic_setup_next = 99
        self._lifeline_next = 99
        self.failover_status = None

    def get_config(self):
        return dict(self.config)

    def update_config(self, changes):
        self.calls.append(("update_config", dict(changes)))
        self.config.update(changes)
        return 1

    def ui_state(self):
        return demo_state()

    def worker_status(self):
        return {"alive": True, "label": "监测运行中"}

    def _status_text(self):
        return "状态：在线"

    def _update_status_text(self):
        return "当前版本：v0.12.0 · 已是最新"

    def _dashboard_timeline_lines(self, limit=5):
        return ["14:02 有线断开，已切换 SNNU"]

    def _sync_failover_from_config(self):
        self.calls.append(("sync_failover", None))

    def _ui_post(self, action):
        self.ui_actions.append(action)

    def _drain_ui_actions(self):
        while self.ui_actions:
            self.ui_actions.pop(0)()

    def notify(self, title, body, *, on_click=None):
        self.notifications.append((title, body, on_click))

    def on_detect_now(self, *a):
        self.calls.append(("detect_now", None))

    def on_reconnect(self, *a):
        self.calls.append(("reconnect", None))

    def on_open_log(self, *a):
        self.calls.append(("open_log", None))

    def on_check_update_now(self, *a):
        self.calls.append(("check_update", None))

    def on_restart_uu_remote(self, *a):
        self.calls.append(("restart_uu", None))

    def on_verify_now(self, role, *a):
        self.calls.append(("verify", role))

    def on_toggle_pause(self, *a):
        self.calls.append(("toggle_pause", None))

    def _configure_boot_recovery(self):
        self.calls.append(("boot_recovery", None))


def make_deps(**overrides):
    saved = []
    deps = QtDeps(
        save_config=lambda cfg: saved.append(dict(cfg)) or True,
        get_autostart=lambda: True,
        set_autostart=lambda value: True,
        autostart_foreign=lambda: None,
        load_credentials=lambda: SimpleNamespace(
            ok=True, username="student01", error_code=None, detail=""),
        save_credentials=lambda u, p: SimpleNamespace(ok=True, detail=""),
        clear_credentials=lambda: SimpleNamespace(ok=True, detail=""),
        saved_wifi=lambda: ["SNNU", "手机热点", "办公室网络"],
        visible_wifi=lambda: {"手机热点"},
        proxy_inspect=lambda: ("网络正常，无需操作", "说明", "报告正文"),
        proxy_repair_bypass=lambda: "已写入并备份：x",
        proxy_restore=lambda: "已写回备份内容",
        proxy_export=lambda folder: f"规则已导出到：{folder}/out",
        version="0.12.0",
    )
    for key, value in overrides.items():
        setattr(deps, key, value)
    deps.saved = saved
    return deps


def wait_for(predicate, app, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app._drain_ui_actions()
        if predicate():
            return True
        time.sleep(0.01)
    app._drain_ui_actions()
    return predicate()


def test_select_backend_qt_default_and_tk_fallback():
    assert select_ui_backend(env={}, importer=lambda: object()) == ("qt", "")
    name, reason = select_ui_backend(
        env={}, importer=lambda: (_ for _ in ()).throw(ImportError("no qt")))
    assert name == "tk" and "PySide6" in reason
    assert select_ui_backend(env={"CAMPUSRECONNECT_UI": "tk"})[0] == "tk"


def test_normalize_payload_canonicalises_mode_and_drops_unknown():
    assert normalize_settings_payload({
        "failover_mode": "auto", "autostart": True, "bogus": 1,
        "interval": 10}) == {"failover_mode": "AUTO", "interval": 10}
    assert normalize_settings_payload({"failover_mode": "weird"}) == {}
    assert normalize_settings_payload("nope") == {}


def test_save_settings_persists_then_updates_and_syncs(qapp):
    app, deps = FakeApp(), make_deps()
    controller = QtController(app, deps)
    assert controller.save_settings(
        {"failover_mode": "auto", "auto_switch_authorized": True})
    assert deps.saved[-1]["failover_mode"] == "AUTO"
    assert app.config["failover_mode"] == "AUTO"
    assert ("sync_failover", None) in app.calls

    controller.save_settings({"snapshot_timeout": 45})
    assert app._snapshot_source is None

    controller.save_settings({"lifeline_enabled": True})
    assert app._lifeline_next == 0 and app._automatic_setup_next == 0


def test_save_settings_failure_notifies_and_keeps_live_config(qapp):
    app = FakeApp()
    deps = make_deps(save_config=lambda cfg: False)
    controller = QtController(app, deps)
    assert controller.save_settings({"interval": 30}) is False
    assert "interval" not in app.config
    assert app.notifications and app.notifications[-1][0] == "保存失败"


def test_autostart_foreign_reject_and_accept(qapp):
    app = FakeApp()
    set_calls = []
    deps = make_deps(
        autostart_foreign=lambda: '"C:/old/CampusReconnect.exe" --background',
        set_autostart=lambda value: set_calls.append(value) or True)
    controller = QtController(app, deps, ask_yes_no=lambda t, b: False)
    controller.save_settings({"autostart": True})
    assert set_calls == []
    assert app.notifications[-1][0] == "开机自启未更改"

    controller = QtController(app, deps, ask_yes_no=lambda t, b: True)
    controller.save_settings({"autostart": True})
    assert set_calls == [True]


def test_command_routing_all_pages(qapp):
    app, deps = FakeApp(), make_deps()
    controller = QtController(app, deps)
    controller.handle_overview("detect_now")
    controller.handle_overview("reconnect")
    controller.handle_priority(
        "save_backup_wifi",
        {"backup_wifi_profiles": ["办公室网络", "手机热点"],
         "backup_wifi_disabled": ["手机热点"]})
    assert app.config["backup_wifi_profiles"][0] == "办公室网络"
    controller.handle_priority("test_saved_wifi", "手机热点")
    assert app._commands.get_nowait() == ("test_saved_wifi", "手机热点")
    controller.handle_guard("open_log", None)
    controller.handle_guard("boot_recovery", None)
    for command in ("check_update", "restart_uu", "detect_now",
                    "verify_ethernet", "verify_wifi", "open_log",
                    "reconnect", "toggle_pause"):
        controller.handle_settings(command, None)
    names = [name for name, _ in app.calls]
    for expected in ("detect_now", "reconnect", "open_log", "boot_recovery",
                     "check_update", "restart_uu", "toggle_pause"):
        assert expected in names
    assert ("verify", "ethernet") in app.calls
    assert ("verify", "wifi") in app.calls


def test_refresh_candidates_off_thread_excludes_campus(qapp):
    app, deps = FakeApp(), make_deps()
    controller = QtController(app, deps)
    window = CampusMainWindow(config=app.config, backup_entries=(),
                              saved_wifi_candidates=(), guard_events=())
    controller.attach(window)
    controller.refresh_candidates()
    assert wait_for(lambda: controller._candidates == ["手机热点", "办公室网络"],
                    app)
    entries = window.priority_page.entries
    assert entries and entries[0].visible is True
    window.force_close()


def test_attach_feeds_real_snapshot_and_close_hides_to_tray(qapp):
    app, deps = FakeApp(), make_deps()
    controller = QtController(app, deps)
    window = CampusMainWindow(config={}, backup_entries=(),
                              saved_wifi_candidates=(), guard_events=())
    controller.attach(window)
    assert controller._account_label == "student01"
    assert window.guard_page.switches["autostart"].is_checked() is True
    assert window.priority_page.entries[0].name == "手机热点"
    window.show()
    qapp.processEvents()
    window.close()
    qapp.processEvents()
    assert not window.isVisible()  # hidden to tray, not destroyed
    controller.show_page("settings")
    assert window.isVisible() and window.current_page == "settings"
    window.force_close()


def test_credentials_save_never_enters_config(qapp):
    app = FakeApp()
    seen = []
    deps = make_deps(save_credentials=lambda u, p: seen.append((u, p))
                     or SimpleNamespace(ok=True, detail=""))
    controller = QtController(app, deps)
    controller._save_credentials("student01", "secret-value")
    assert wait_for(lambda: bool(seen), app)
    assert seen == [("student01", "secret-value")]
    assert "secret-value" not in json.dumps(app.config)
    assert all("secret-value" not in title + body
               for title, body, _ in app.notifications)


def test_proxy_mutation_blocked_until_paused(qapp):
    app = FakeApp()
    app.config["paused"] = False
    errors = []
    controller = QtController(
        app, make_deps(), ask_yes_no=lambda t, b: True,
        show_error=lambda t, b: errors.append((t, b)))
    controller.handle_proxy_command("proxy_repair_bypass", None)
    assert errors and errors[0][0] == "请先暂停助手"
    assert not app._repair_busy.is_set()


def test_notification_click_opens_matching_page():
    assert tray._notification_page("代理故障", "") == "settings"
    assert tray._notification_page("备用 Wi-Fi 测试", "") == "priority"
    assert tray._notification_page("UU 已恢复", "") == "guard"
    assert tray._notification_page("重连成功", "") == "overview"


def test_upgrade_preserves_config_and_theme_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    from campus_install import data_directory
    from campus_ui_prefs import load_theme, load_theme_mode, save_theme
    assert data_directory() == tmp_path / "CampusReconnect"
    assert tray.resolve_config_file() == (
        tmp_path / "CampusReconnect" / "tray_config.json")
    # Theme values written by older versions stay valid after upgrade.
    theme_file = tmp_path / "CampusReconnect" / "ui-theme.json"
    theme_file.parent.mkdir(parents=True)
    for old in ("light", "dark", "auto"):
        theme_file.write_text(json.dumps({"theme": old}), encoding="utf-8")
        assert load_theme_mode() == old
        assert load_theme() in ("light", "dark")
    assert save_theme("auto") and load_theme_mode() == "auto"


def test_packaging_declares_pyside6_and_collects_only_used_qt():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    requirements = (root / "requirements.txt").read_text(encoding="utf-8")
    lock = (root / "requirements-lock.txt").read_text(encoding="utf-8")
    spec = (root / "CampusReconnect.spec").read_text(encoding="utf-8")
    assert "PySide6>=6.12,<6.13" in requirements
    assert "PySide6==6.12.1" in lock
    assert "PySide6_Essentials==6.12.1" in lock
    for module in ("PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets"):
        assert module in spec
    assert "PySide6.QtWebEngineWidgets" in spec  # excluded, not collected
    # Inno flow unchanged: user data under %LOCALAPPDATA% is preserved.
    iss = (root / "installer" / "CampusReconnect.iss").read_text(
        encoding="utf-8-sig")
    assert "preserved" in iss
