"""Qt controller wiring (P5 of the frontend refactor).

The Qt pages only render snapshots and emit commands. This controller is
the single place that routes those commands to the existing ``TrayApp``
methods and config persistence, and feeds real snapshots back. System
effects that used to live in the Tk settings window (autostart registry,
credentials, saved Wi-Fi reading, proxy compatibility) arrive as
injected callables from ``campus_reconnect_tray`` so this module never
imports the tray (no cycle) and tests can use fakes.

Threading: signal handlers run on the Qt thread and only enqueue work or
write config (the same places the Tk window wrote config). Anything
that touches the network or scans the system runs on a short-lived
thread and posts its result back through ``app._ui_post``, which the
Qt pump drains on the Qt thread. Passwords go straight to the existing
credential store and are never logged or put in config.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from campus_qt_priority import BackupWifiEntry, entries_from_config
from campus_qt_settings import OLD_SAVE_KEYS

#: Env override for support/testing: ``tk`` forces the old shell.
UI_ENV_VAR = "CAMPUSRECONNECT_UI"

_FAILOVER_KEYS = frozenset({
    "failover_mode", "failover_lock", "clash_keep", "auto_switch_authorized",
    "remote_guard", "remote_defer_failback",
})
_SNAPSHOT_KEYS = frozenset({
    "snapshot_max_age", "snapshot_timeout", "snapshot_interval",
})
_BACKUP_KEYS = frozenset({"backup_wifi_profiles", "backup_wifi_disabled"})


def try_load_qt(importer: Optional[Callable] = None):
    """Import PySide6 + Qt pages; return (window class, error text)."""
    try:
        if importer is not None:
            return importer(), ""
        from campus_qt_ui import CampusMainWindow
        return CampusMainWindow, ""
    except Exception as exc:  # noqa: BLE001 - any import failure falls back
        return None, f"{type(exc).__name__}: {exc}"


def select_ui_backend(env=None, importer=None) -> tuple[str, str]:
    """Pick ``qt`` (default) or ``tk`` (fallback). Returns (name, reason)."""
    env = os.environ if env is None else env
    forced = str(env.get(UI_ENV_VAR, "")).strip().lower()
    if forced == "tk":
        return "tk", f"{UI_ENV_VAR}=tk"
    _window, error = try_load_qt(importer)
    if error:
        return "tk", f"PySide6 不可用（{error}）"
    return "qt", ""


def normalize_settings_payload(payload) -> dict:
    """Keep only known config keys; canonicalise the failover mode."""
    if not isinstance(payload, dict):
        return {}
    changes = {}
    for key, value in payload.items():
        if key == "autostart":
            continue  # registry item, handled separately
        if key not in OLD_SAVE_KEYS and key not in _BACKUP_KEYS:
            continue
        if key == "failover_mode" and isinstance(value, str):
            value = value.strip().upper()
            if value not in ("MONITOR", "AUTO", "LOCKED"):
                continue
        changes[key] = value
    return changes


@dataclass
class QtDeps:
    """System effects injected by the tray module (fakes in tests)."""

    save_config: Callable[[dict], bool]
    get_autostart: Callable[[], bool]
    set_autostart: Callable[[bool], bool]
    autostart_foreign: Callable[[], Optional[str]]
    load_credentials: Callable
    save_credentials: Callable
    clear_credentials: Callable
    saved_wifi: Callable[[], Optional[list]]          # profile names/None
    visible_wifi: Callable[[], Optional[set]]         # SSIDs/None
    proxy_inspect: Callable[[], tuple]                # (heading, guidance, report)
    proxy_repair_bypass: Callable[[], str]
    proxy_restore: Callable[[], str]
    proxy_export: Callable[[str], str]
    version: str = "0.13.7"


class QtController:
    """Bind one CampusMainWindow to one TrayApp."""

    def __init__(self, app, deps: QtDeps, *, window=None,
                 ask_yes_no: Optional[Callable] = None,
                 show_error: Optional[Callable] = None,
                 pick_directory: Optional[Callable] = None) -> None:
        self.app = app
        self.deps = deps
        self.window = window
        self._ask = ask_yes_no
        self._show_error = show_error
        self._pick_directory = pick_directory
        self._candidates: list = []
        self._visible: Optional[set] = None
        self._account_label = "未设置"
        self._proxy_dialog = None
        self._proxy_busy = threading.Event()
        self._timers = []

    # -- lifecycle ---------------------------------------------------------
    def attach(self, window=None):
        """Create (or adopt) the window, connect signals, start timers."""
        if window is not None:
            self.window = window
        if self.window is None:
            from campus_qt_ui import CampusMainWindow
            self.window = CampusMainWindow(
                state=self.app.ui_state(), version=self.deps.version,
                backup_entries=self._backup_entries(),
                saved_wifi_candidates=tuple(self._candidates),
                config=self._config_with_autostart(),
                guard_events=self._events())
        win = self.window
        win.command_requested.connect(self.handle_overview)
        win.priority_command_requested.connect(self.handle_priority)
        win.guard_command_requested.connect(self.handle_guard)
        win.settings_command_requested.connect(self.handle_settings)
        self.refresh_account_label()
        self.refresh()
        self._start_timers()
        return win

    def _start_timers(self) -> None:
        from PySide6.QtCore import QTimer
        pump = QTimer(self.window)
        pump.setInterval(120)
        pump.timeout.connect(self.app._drain_ui_actions)
        pump.start()
        refresh = QTimer(self.window)
        refresh.setInterval(1000)
        refresh.timeout.connect(self.refresh)
        refresh.start()
        self._timers = [pump, refresh]

    def show_page(self, page: str = "overview") -> None:
        if self.window is None:
            self.attach()
        self.refresh()
        self.window.show_page(page)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()

    def quit_app(self) -> None:
        for timer in self._timers:
            timer.stop()
        if self.window is not None:
            self.window.force_close()
        from PySide6.QtWidgets import QApplication
        instance = QApplication.instance()
        if instance is not None:
            instance.quit()

    def ask_yes_no(self, title: str, body: str) -> bool:
        """Modal yes/no on the Qt thread (called via the ui queue)."""
        if self._ask is not None:
            return bool(self._ask(title, body))
        from PySide6.QtWidgets import QMessageBox
        answer = QMessageBox.question(self.window, title, body)
        return answer == QMessageBox.StandardButton.Yes

    def _error(self, title: str, body: str) -> None:
        if self._show_error is not None:
            self._show_error(title, body)
            return
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.critical(self.window, title, body)

    # -- snapshots -----------------------------------------------------------
    def _config_with_autostart(self) -> dict:
        cfg = dict(self.app.get_config())
        try:
            cfg["autostart"] = bool(self.deps.get_autostart())
        except Exception:
            cfg["autostart"] = bool(getattr(self.app, "_autostart_enabled", False))
        # Qt choice values are lowercase; keep config canonical for display
        # via SettingsPage.refresh upper-case matching.
        cfg["_standby_detail"] = getattr(self.app, "_standby_detail", None)
        info = getattr(self.app, "_update_info", None)
        banner_check = getattr(self.app, "_update_banner_should_show", None)
        if callable(banner_check):
            try:
                show_update = bool(banner_check())
            except Exception:
                show_update = False
        elif info is not None:
            from campus_update import is_newer
            tag = (getattr(info, "tag", None)
                   or (info.get("tag") if isinstance(info, dict) else None))
            dismissed = cfg.get("update_dismissed_tag") or ""
            show_update = bool(tag and is_newer(str(tag), self.deps.version)
                               and str(tag) != dismissed)
        else:
            show_update = False
        if show_update and info is not None:
            cfg["update_available"] = True
            cfg["update_info"] = (
                getattr(info, "tag", None)
                or (info.get("tag") if isinstance(info, dict) else None)
                or str(info))
        else:
            cfg["update_available"] = False
            cfg.pop("update_info", None)
        return cfg

    def _events(self) -> tuple:
        try:
            lines = self.app._dashboard_timeline_lines(limit=8)
        except Exception:
            lines = []
        return tuple(lines)

    def _backup_entries(self) -> tuple:
        cfg = self.app.get_config()
        entries = entries_from_config(
            cfg.get("backup_wifi_profiles"), cfg.get("backup_wifi_disabled"))
        if self._visible is None:
            return tuple(entries)
        return tuple(
            BackupWifiEntry(e.name, enabled=e.enabled,
                            visible=e.name in self._visible,
                            last_success=e.last_success)
            for e in entries)

    def refresh_account_label(self) -> None:
        try:
            loaded = self.deps.load_credentials()
        except Exception:
            self._account_label = "待确认"
            return
        self._account_label = loaded.username if getattr(
            loaded, "ok", False) and loaded.username else "未设置"

    def refresh(self) -> None:
        """Feed one real snapshot to the window (Qt thread, read-only)."""
        if self.window is None or self.app.stop_event.is_set():
            return
        try:
            state = self.app.ui_state()
        except Exception:
            state = None
        status = []
        try:
            worker = self.app.worker_status()
            status = [self.app._status_text(),
                      f"监测：{worker.get('label', '未知')}",
                      f"上次重连成功：{self.app.state.get('last_ok') or '—'}"]
        except Exception:
            status = []
        failover = getattr(self.app, "failover_status", None)
        failover_text = ("\n".join(failover.lines()) if failover is not None
                         else "")
        try:
            update_text = self.app._update_status_text()
        except Exception:
            update_text = ""
        self.window.apply_snapshot(
            state=state, config=self._config_with_autostart(),
            events=self._events(), backup_entries=self._backup_entries(),
            candidates=tuple(self._candidates), status_lines=tuple(status),
            failover_text=failover_text, update_text=update_text,
            account_label=self._account_label)

    def download_update(self) -> bool:
        """Delegate update download to the tray app when available."""
        handler = getattr(self.app, "_on_update_download", None)
        if not callable(handler):
            notify = getattr(self.app, "notify", None)
            if callable(notify):
                notify("下载更新", "当前环境不支持应用内下载更新。")
            else:
                self._error("下载更新", "当前环境不支持应用内下载更新。")
            return False
        handler()
        return True

    # -- command routing -------------------------------------------------------
    def handle_overview(self, command: str) -> None:
        if command == "detect_now":
            self.app.on_detect_now()
        elif command == "reconnect":
            self.app.on_reconnect()
        elif command == "download_update":
            self.download_update()

    def handle_priority(self, command: str, payload) -> None:
        if command == "save_backup_wifi":
            self.save_settings(payload)
        elif command == "test_saved_wifi":
            self.app._commands.put(("test_saved_wifi", payload))
        elif command == "refresh_candidates":
            self.refresh_candidates()

    def handle_guard(self, command: str, payload) -> None:
        if command == "save_settings":
            self.save_settings(payload)
        elif command == "open_log":
            self.app.on_open_log()
        elif command == "metric_permissions":
            self.app._configure_metric_permissions()
        elif command == "boot_recovery":
            self.app._configure_boot_recovery()

    def handle_settings(self, command: str, payload) -> None:
        actions = {
            "credentials": self.open_credentials,
            "check_update": self.app.on_check_update_now,
            "download_update": self.download_update,
            "proxy_compat": self.open_proxy,
            "restart_uu": self.app.on_restart_uu_remote,
            "detect_now": self.app.on_detect_now,
            "verify_ethernet": lambda: self.app.on_verify_now("ethernet"),
            "verify_wifi": lambda: self.app.on_verify_now("wifi"),
            "open_log": self.app.on_open_log,
            "reconnect": self.app.on_reconnect,
            "toggle_pause": self.app.on_toggle_pause,
        }
        if command == "save_settings":
            self.save_settings(payload)
        elif command in actions:
            actions[command]()

    # -- settings persistence ---------------------------------------------------
    def save_settings(self, payload) -> bool:
        """Persist one instant-save payload exactly like the old window.

        Writes the merged config first; only on success updates the live
        config and syncs side effects. Failure notifies and refreshes so
        the control reverts to the stored value.
        """
        if isinstance(payload, dict) and "autostart" in payload:
            self._save_autostart(bool(payload["autostart"]))
        changes = normalize_settings_payload(payload)
        if not changes:
            self.refresh()
            return True
        merged = dict(self.app.get_config(), **changes)
        if not self.deps.save_config(merged):
            self.app.notify("保存失败", "设置未能写入配置（已保留原文件）")
            self.refresh()
            return False
        self.app.update_config(changes)
        if _SNAPSHOT_KEYS & changes.keys():
            self.app._snapshot_source = None
        if _FAILOVER_KEYS & changes.keys():
            self.app._sync_failover_from_config()
        if "clash_auto_proxy" in changes:
            lock = getattr(self.app, "_config_lock", None)
            if lock is not None:
                with lock:
                    self.app._consent_version += 1
        if "lifeline_enabled" in changes:
            self.app._automatic_setup_next = 0
            self.app._lifeline_next = 0
        if getattr(self.app, "icon", None) is not None:
            try:
                self.app.icon.update_menu()
            except Exception:
                pass
        self.refresh()
        return True

    def _save_autostart(self, target: bool) -> None:
        if target:
            foreign = self.deps.autostart_foreign()
            if foreign and not self.ask_yes_no(
                    "开机自启",
                    "检测到已存在的自启项指向其他位置：\n%s\n\n"
                    "是否改为当前安装路径？" % foreign):
                self.app.notify("开机自启未更改", "已保留原有自启项")
                self.refresh()
                return
        if self.deps.set_autostart(target):
            self.app._autostart_enabled = target
            self._sync_guard_task(target)
        else:
            self._error("设置失败", "无法写入开机自启注册表项")
            self.refresh()

    def _sync_guard_task(self, target: bool) -> None:
        """Mirror the tray toggle: guard task follows autostart (frozen)."""
        import sys
        from pathlib import Path
        if not getattr(sys, "frozen", False):
            return
        try:
            from campus_task_guard import register_task, unregister_task
            guard = (register_task(executable=Path(sys.executable),
                                   frozen=True)
                     if target else unregister_task())
            self.app._guard_status = guard.detail
            if not guard.ok:
                self.app.log.warning("独立任务计划守护状态未更新：%s",
                                     guard.detail)
        except Exception as exc:
            self.app.log.warning("独立任务计划守护状态更新失败：%s",
                                 type(exc).__name__)

    # -- saved Wi-Fi candidates ---------------------------------------------------
    def refresh_candidates(self) -> None:
        """Read saved/visible Wi-Fi off-thread; post the snapshot back."""
        def work():
            try:
                profiles = self.deps.saved_wifi()
            except Exception:
                profiles = None
            try:
                visible = self.deps.visible_wifi()
            except Exception:
                visible = None

            def apply():
                cfg = self.app.get_config()
                campus = (cfg.get("profile") or cfg.get("ssid")
                          or "SNNU").strip()
                if profiles is None:
                    self.app.notify("备用 Wi-Fi",
                                    "暂时无法读取 Windows 保存的 Wi-Fi")
                    self._candidates = []
                else:
                    self._candidates = [name for name in profiles
                                        if name != campus]
                self._visible = visible
                self.refresh()
            self.app._ui_post(apply)

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-wifi-profiles").start()

    # -- credentials ----------------------------------------------------------------
    def open_credentials(self) -> None:
        from campus_qt_settings import CredentialsDialog
        loaded = self.deps.load_credentials()
        if getattr(loaded, "error_code", None) == "E_CRED_BACKEND":
            # Backend errors keep the old visible failure path.
            self._error("凭据库不可用", loaded.detail)
            return
        dialog = CredentialsDialog(
            initial_user=loaded.username if getattr(loaded, "ok", False)
            else "", parent=self.window)
        dialog.submitted.connect(self._save_credentials)
        dialog.exec()

    def _save_credentials(self, username: str, password: str) -> None:
        def work():
            result = self.deps.save_credentials(username, password)

            def apply():
                if result.ok:
                    self._account_label = username
                    self.app.notify(
                        "凭据已更新",
                        "新的账号密码已保存到 Windows 凭据管理器")
                    self.refresh()
                else:
                    self._error("凭据保存失败", result.detail)
            self.app._ui_post(apply)

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-credentials").start()

    def clear_credentials(self) -> None:
        if not self.ask_yes_no("清除凭据",
                               "确定要删除本程序保存的校园网账号密码吗？"):
            return

        def work():
            result = self.deps.clear_credentials()

            def apply():
                if result.ok:
                    self._account_label = "未设置"
                    self.app.notify("凭据已清除",
                                    "如需继续使用，请重新设置账号密码")
                    self.refresh()
                else:
                    self._error("清除失败", result.detail)
            self.app._ui_post(apply)

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-credentials-clear").start()

    # -- proxy compatibility ------------------------------------------------------------
    def open_proxy(self) -> None:
        from campus_qt_settings import ProxyCompatDialog
        if self._proxy_dialog is not None and self._proxy_dialog.isVisible():
            self._proxy_dialog.raise_()
            return
        dialog = ProxyCompatDialog(parent=self.window)
        self._proxy_dialog = dialog
        dialog.command_requested.connect(self.handle_proxy_command)
        dialog.show()
        self._proxy_inspect()

    def handle_proxy_command(self, command: str, payload) -> None:
        if command == "proxy_recheck":
            self._proxy_inspect()
        elif command == "proxy_repair_bypass":
            self._proxy_mutate(
                "修复校园网绕过",
                "备份当前 Windows 绕过列表，并追加校园认证 IP 与域名。\n"
                "代理开关、端口和 PAC URL 保持原值。"
                "PAC/TUN 可能仍需另行配置。\n是否继续？",
                self.deps.proxy_repair_bypass)
        elif command == "proxy_restore_backup":
            self._proxy_mutate(
                "恢复最近一次代理备份",
                "只撤销助手最近一次尚未撤销的修改。若用户此后改过配置，"
                "将停止覆盖。\nClash Verge 的备份需先退出客户端。是否继续？",
                self.deps.proxy_restore)
        elif command == "proxy_export_rules":
            self._proxy_export()

    def _proxy_show(self, heading: str, guidance: str, report: str) -> None:
        if self._proxy_dialog is not None:
            self._proxy_dialog.set_report(heading, guidance, report)

    def _proxy_inspect(self) -> None:
        if self._proxy_busy.is_set():
            return
        self._proxy_busy.set()
        self._proxy_show("正在检查本机配置…",
                         "请稍候，检查不会修改代理或断开网络。", "")

        def work():
            try:
                heading, guidance, report = self.deps.proxy_inspect()
            except Exception:
                heading, guidance, report = (
                    "检查结果暂未确认",
                    "请查看报告或点击“重新检查”。暂不建议修改代理配置。",
                    "本机代理配置暂时无法确认，可在兼容检查中重试。")
            finally:
                self._proxy_busy.clear()
            self.app._ui_post(
                lambda: self._proxy_show(heading, guidance, report))

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-proxy-inspect").start()

    def _mutation_allowed(self) -> bool:
        clash_busy = getattr(self.app, "_clash_check_busy", None)
        return (bool(self.app.get_config().get("paused"))
                and not self.app._repair_busy.is_set()
                and not self.app._lifeline_busy.is_set()
                and not (clash_busy and clash_busy.is_set()))

    def _proxy_mutate(self, title: str, body: str, work_fn) -> None:
        if self._proxy_busy.is_set():
            return
        if not self._mutation_allowed():
            self._error("请先暂停助手",
                        "请先在托盘菜单暂停自动恢复，并等待正在进行的重连"
                        "结束，再修改代理配置。")
            return
        if not self.ask_yes_no(title, body):
            return
        self._proxy_busy.set()
        self.app._repair_busy.set()
        self._proxy_show("正在处理…", "请等待本次操作完成。", "")

        def work():
            try:
                result = work_fn()
            except Exception as error:
                result = (str(error) if isinstance(error, (ValueError, OSError))
                          else "操作未完成，请检查本机配置和备份。")
            finally:
                self.app._repair_busy.clear()
                self._proxy_busy.clear()
            self.app._ui_post(lambda: self._proxy_show(
                "操作结果", result, result))

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-proxy-repair").start()

    def _proxy_export(self) -> None:
        if self._proxy_busy.is_set():
            return
        if self._pick_directory is not None:
            folder = self._pick_directory()
        else:
            from PySide6.QtWidgets import QFileDialog
            folder = QFileDialog.getExistingDirectory(
                self.window, "选择规则导出的保存位置")
        if not folder:
            return
        self._proxy_busy.set()
        self._proxy_show("正在处理…", "请等待本次操作完成。", "")

        def work():
            try:
                result = self.deps.proxy_export(folder)
            except Exception as error:
                result = (str(error) if isinstance(error, (ValueError, OSError))
                          else "操作未完成，请检查本机配置和备份。")
            finally:
                self._proxy_busy.clear()
            self.app._ui_post(lambda: self._proxy_show(
                "操作结果", result, result))

        threading.Thread(target=work, daemon=True,
                         name="campus-qt-proxy-export").start()
