"""Qt online-guard and settings pages (P4 of the frontend refactor).

Every control from the old ttk settings window (基本 / 网络 / 恢复 /
UU Remote / 诊断; 网络优先级 landed in P3) lives here or on the guard
page. ``SETTINGS_SPEC`` is the single source for the old-to-new mapping:
the checklist in ``docs/`` is generated from it and a unit test pins its
key set to the old save keys so nothing can be dropped silently.

Rendering never performs network or system checks. State arrives as a
plain config dict plus display strings; edits leave immediately through
``command_requested`` as ``save_settings`` with the existing config keys,
or as named action commands for the controller to execute.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QValidator
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

# Choice values mirror campus_reconnect_tray constants exactly.
CONSENT_CHOICES = (("每次询问", None), ("自动开启", True), ("不开启", False))
YYS_CHOICES = (("mobile", "移动"), ("unicom", "联通"),
               ("telecom", "电信"), ("", "默认校园网"))
MODE_CHOICES = (("monitor", "仅监测"), ("auto", "智能自动"),
                ("locked", "手动锁定"))
LOCK_CHOICES = ((None, "不锁定"), ("ethernet", "以太网"), ("wifi", "Wi-Fi"))


@dataclass(frozen=True)
class SettingSpec:
    key: str
    label: str
    old_tab: str
    new_location: str
    kind: str  # switch | number | text | choice | action | display
    default: object = None
    minimum: Optional[int] = None
    maximum: Optional[int] = None


# Old save keys: on_save() changes dict plus the three immediate-save
# groups (proxy recovery, lifeline trio). autostart is a registry item,
# not a config key, but it was a settings control so it is listed too.
SETTINGS_SPEC = (
    # 基本
    SettingSpec("autostart", "开机自启（登录 Windows 后自动启动）",
                "基本", "在线守护 · 日常开关", "switch", False),
    SettingSpec("clash_auto_proxy", "重连成功后系统代理",
                "基本", "设置 · 高级/基本", "choice", None),
    SettingSpec("proxy_endpoint", "代理端点 host:port",
                "基本", "设置 · 高级/基本", "text", ""),
    SettingSpec("browser_fallback", "重连失败时自动打开 Edge 兜底",
                "基本", "设置 · 高级/基本", "switch", False),
    SettingSpec("ssid", "Wi-Fi 名称", "基本", "设置 · 高级/基本",
                "text", "SNNU"),
    SettingSpec("yys", "运营商", "基本", "设置 · 日常", "choice", "mobile"),
    SettingSpec("interval", "检测间隔（秒）", "基本", "设置 · 高级/基本",
                "number", 15, 5, 120),
    SettingSpec("threshold", "连续失败阈值", "基本", "设置 · 高级/基本",
                "number", 3, 1, 10),
    SettingSpec("cooldown", "重连冷却（秒）", "基本", "设置 · 高级/基本",
                "number", 180, 60, 3600),
    # 网络
    SettingSpec("failover_mode", "运行模式", "网络", "设置 · 高级/网络",
                "choice", "monitor"),
    SettingSpec("auto_switch_authorized", "智能自动授权",
                "网络", "设置 · 高级/网络（切到智能自动时确认）",
                "switch", False),
    SettingSpec("failover_lock", "锁定目标", "网络", "设置 · 高级/网络",
                "choice", None),
    SettingSpec("clash_keep", "网络切换期间保持 Clash 原样（默认）",
                "网络", "设置 · 高级/网络", "switch", True),
    SettingSpec("snapshot_max_age", "快照有效期（秒）",
                "网络", "设置 · 高级/网络", "number", 30, 2, 30),
    SettingSpec("snapshot_timeout", "采集超时（秒）",
                "网络", "设置 · 高级/网络", "number", 45, 3, 60),
    SettingSpec("snapshot_interval", "采集最小间隔（秒）",
                "网络", "设置 · 高级/网络", "number", 3, 1, 30),
    SettingSpec("auto_wifi_radio_enabled", "断网时自动打开 Wi-Fi",
                "网络", "在线守护 · 日常开关", "switch", False),
    SettingSpec("allow_manual_proxy_recovery",
                "确认故障后允许临时关闭 Windows 系统代理",
                "网络", "在线守护 · 日常开关", "switch", False),
    SettingSpec("proxy_compat", "校园网代理兼容检查与修复…",
                "网络", "设置 · 高级/网络", "action"),
    # 恢复
    SettingSpec("remote_guard", "远控探测（远程保障，只读）",
                "恢复", "设置 · 高级/恢复", "switch", True),
    SettingSpec("remote_defer_failback", "远程会话进行中推迟自动切回",
                "恢复", "设置 · 高级/恢复", "switch", True),
    SettingSpec("failover_status", "故障切换状态",
                "恢复", "设置 · 高级/恢复", "display"),
    SettingSpec("lifeline_enabled",
                "启用三层恢复（UU重启、代理恢复、电脑重启）/ 保持在线",
                "恢复", "在线守护 · 日常开关", "switch", False),
    SettingSpec("lifeline_reboot_enabled",
                "允许锁屏时在故障持续15分钟后重启电脑",
                "恢复", "在线守护 · 高风险区", "switch", False),
    SettingSpec("boot_recovery", "本机设置重启后自动登录与锁屏…",
                "恢复", "在线守护 · 高风险区", "action"),
    SettingSpec("standby_reauth_enabled", "有线在线时允许备用无线重认证",
                "恢复", "在线守护", "switch", False),
    SettingSpec("standby_session_reset_enabled",
                "允许核验异常旧会话后无注销重认证",
                "恢复", "在线守护 · 高风险区", "switch", True),
    SettingSpec("portal_disconnect_relogin_enabled",
                "假死会话无注销重认证仍失败时，允许断开并重新登录（含验证码）",
                "恢复", "在线守护 · 高风险区", "switch", True),
    SettingSpec("backup_network_enabled",
                "校园网恢复失败或停放后切换已保存备用 Wi-Fi（默认开启，"
                "未配置备用列表时不动作，15 分钟至多切换一次）",
                "恢复", "在线守护 · 日常开关", "switch", True),
    # UU Remote
    SettingSpec("remote_restart_enabled",
                "网络恢复且接口受限验证通过后，尝试无清退唤起 UU 远程（默认关闭）",
                "UU Remote", "在线守护 · 日常开关", "switch", False),
    SettingSpec("remote_restart_cooldown", "两次唤起最小间隔（秒）",
                "UU Remote", "设置 · 高级/UU", "number", 300, 60, 3600),
    SettingSpec("uu_service_health_enabled",
                "网络恢复后 UU 仍离线（外连为 0）时自动重启 GameViewerService"
                "（默认开启，30 分钟至多一次）",
                "UU Remote", "在线守护 · 日常开关", "switch", True),
    SettingSpec("uu_service_restart_cooldown", "UU 服务重启最小间隔（秒）",
                "UU Remote", "设置 · 高级/UU", "number", 1800, 1800, 86400),
    SettingSpec("restart_uu", "重启 UU Remote（手动）",
                "UU Remote", "设置 · 高级/UU", "action"),
    # 诊断
    SettingSpec("diag_status", "运行状态 / 监测 / 上次重连成功",
                "诊断", "设置 · 高级/诊断", "display"),
    SettingSpec("detect_now", "立即检测", "诊断", "设置 · 高级/诊断",
                "action"),
    SettingSpec("verify_ethernet", "立即验证以太网",
                "诊断", "设置 · 高级/诊断", "action"),
    SettingSpec("verify_wifi", "立即验证 SNNU Wi-Fi",
                "诊断", "设置 · 高级/诊断", "action"),
    SettingSpec("open_log", "打开日志", "诊断",
                "在线守护 · 事件 + 设置 · 高级/诊断", "action"),
    SettingSpec("update_check_enabled",
                "自动检查更新（启动 15 秒后检查，失败 5 分钟重试）",
                "诊断", "设置 · 日常", "switch", True),
    SettingSpec("update_status", "更新状态", "诊断", "设置 · 日常",
                "display"),
    SettingSpec("check_update", "立即检查更新", "诊断", "设置 · 日常",
                "action"),
    # 页脚动作与账号入口（旧窗口页脚 / 托盘账号弹窗）
    SettingSpec("reconnect", "立即重连", "页脚", "设置 · 高级/诊断",
                "action"),
    SettingSpec("toggle_pause", "暂停/恢复", "页脚", "设置 · 高级/诊断",
                "action"),
    SettingSpec("credentials", "校园网账号设置", "账号弹窗",
                "设置 · 日常", "action"),
)

SPEC_BY_KEY = {spec.key: spec for spec in SETTINGS_SPEC}

# Keys the old window could write, for the coverage test.
OLD_SAVE_KEYS = frozenset({
    "ssid", "yys", "interval", "threshold", "cooldown", "browser_fallback",
    "clash_auto_proxy", "proxy_endpoint", "failover_mode",
    "auto_switch_authorized", "failover_lock", "clash_keep", "remote_guard",
    "remote_defer_failback", "remote_restart_enabled",
    "remote_restart_cooldown", "uu_service_health_enabled",
    "uu_service_restart_cooldown", "snapshot_max_age", "snapshot_timeout",
    "snapshot_interval", "update_check_enabled",
    "allow_manual_proxy_recovery", "lifeline_enabled", "auto_wifi_radio_enabled",
    "lifeline_reboot_enabled", "standby_session_reset_enabled", "standby_reauth_enabled",
    "backup_network_enabled",
})

NUMBER_KEYS = tuple(s.key for s in SETTINGS_SPEC if s.kind == "number")

REBOOT_CONFIRM_TITLE = "启用强制重启恢复"
REBOOT_CONFIRM_TEXT = ("连续故障15分钟后，电脑将在60秒倒计时后强制重启。\n"
                       "未保存文件可能丢失，每6小时最多一次。是否启用？")
AUTO_CONFIRM_TITLE = "智能自动授权"
AUTO_CONFIRM_TEXT = ("「智能自动」将允许自动切换网络出口"
                     "（真实修改路由 / Metric）。\n是否授权启用？")


def validate_number(key: str, text: str) -> tuple[bool, Optional[int], str]:
    """Range-check one numeric field against the old spinbox bounds."""
    spec = SPEC_BY_KEY[key]
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        return False, None, f"{spec.label}必须是数字"
    if spec.minimum is not None and value < spec.minimum:
        return False, None, f"{spec.label}不能小于 {spec.minimum}"
    if spec.maximum is not None and value > spec.maximum:
        return False, None, f"{spec.label}不能大于 {spec.maximum}"
    return True, value, ""


def settings_payload(key: str, value) -> dict:
    """Map one edited control to the existing config-key dict.

    Text fields follow the old save rules: blank SSID falls back to
    SNNU, blank proxy endpoint is stored as None.
    """
    if key == "ssid":
        value = str(value).strip() or "SNNU"
    elif key == "proxy_endpoint":
        value = str(value).strip() or None
    return {key: value}


def config_value(config: Mapping, key: str):
    spec = SPEC_BY_KEY[key]
    value = config.get(key, spec.default)
    return spec.default if value is None and key not in (
        "clash_auto_proxy", "failover_lock", "proxy_endpoint") else value


def checklist_markdown() -> str:
    lines = [
        "# 旧设置窗口逐项对照清单（P4）",
        "",
        "旧 ttk 设置窗口六个页签（基本 / 网络 / 网络优先级 / 恢复 / "
        "UU Remote / 诊断）与新 Qt 界面的对应关系。网络优先级页已在 P3 "
        "落地（`backup_wifi_profiles` / `backup_wifi_disabled`），"
        "其余每一项都在下表。由 `campus_qt_settings.SETTINGS_SPEC` 生成，"
        "测试断言其配置键集合与旧保存键集合一致。",
        "",
        "| 旧页签 | 旧控件 | 新位置 | 配置键/命令 |",
        "|---|---|---|---|",
        "| 网络优先级 | 备用 Wi-Fi 排序/启用/测试/添加/移除 | "
        "网络优先级页（P3） | `backup_wifi_profiles` / "
        "`backup_wifi_disabled` |",
    ]
    for spec in SETTINGS_SPEC:
        lines.append(
            f"| {spec.old_tab} | {spec.label} | {spec.new_location} | "
            f"`{spec.key}` |")
    lines += [
        "",
        "说明：`autostart` 是注册表自启项不是配置键；动作类（action）"
        "与展示类（display）不写配置。保存方式由旧版点“保存”统一提交"
        "改为即改即存，写回的配置键和值不变；智能自动授权、强制重启"
        "恢复的确认文案与默认关闭保持不变。",
        "",
    ]
    return "\n".join(lines)


def _has_update_available(config: Mapping) -> bool:
    available = config.get("update_available")
    info = config.get("update_info")
    if available is False:
        return False
    if available is True:
        return True
    if isinstance(info, str):
        return bool(info.strip())
    if isinstance(info, Mapping):
        return bool(str(info.get("tag") or info.get("name") or "").strip())
    return bool(info is not None and info is not False and (
        getattr(info, "tag", "") or getattr(info, "name", "")))


def _label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def _button(text: str, name: str = "mini") -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    return widget


def _card() -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 14, 18, 14)
    layout.setSpacing(8)
    return frame, layout


class SwitchRow(QWidget):
    """Title + note on the left, pill switch on the right."""

    toggled = Signal(bool)

    def __init__(self, title: str, note: str, checked: bool,
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingRow")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addWidget(_label(title, "cardTitle", wrap=True))
        if note:
            texts.addWidget(_label(note, "cardNote", wrap=True))
        layout.addLayout(texts, 1)
        self.button = _button("", "switchBtn")
        self.button.setCheckable(True)
        self.set_checked(checked)
        self.button.clicked.connect(
            lambda: self.toggled.emit(self.button.isChecked()))
        layout.addWidget(self.button)

    def set_checked(self, checked: bool) -> None:
        self.button.setChecked(bool(checked))
        self.button.setText("已开启" if checked else "未开启")

    def is_checked(self) -> bool:
        return self.button.isChecked()


class _NumberSpinBox(QSpinBox):
    """Keep the entire edit available for settings validation."""

    submitted = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._draft: Optional[str] = None
        self.setKeyboardTracking(False)
        self.lineEdit().textEdited.connect(self._remember_edit)
        self.editingFinished.connect(self._submit)

    def validate(self, text: str, pos: int):
        state, text, pos = super().validate(text, pos)
        # Qt normally drops invalid keystrokes, so e.g. 999 becomes 99.
        if state == QValidator.State.Invalid:
            state = QValidator.State.Intermediate
        return state, text, pos

    def _remember_edit(self, text: str) -> None:
        self._draft = text

    def _submit(self) -> None:
        # Qt can restore the previous display text before editingFinished.
        draft, self._draft = self._draft, None
        if draft is not None:
            self.submitted.emit(draft)

    def stepBy(self, steps: int) -> None:  # noqa: N802 - Qt naming
        if (self._draft is not None
                and super().validate(self._draft, len(self._draft))[0]
                != QValidator.State.Acceptable):
            self._submit()
            return
        super().stepBy(steps)
        self._draft = self.text()


class GuardPage(QWidget):
    """在线守护：日常开关、事件时间线、高风险区。"""

    command_requested = Signal(str, object)

    DAILY = (
        ("lifeline_enabled", "保持在线",
         "自动检测、认证、切换备用网络并恢复 UU。"),
        ("autostart", "开机自启", "登录 Windows 后自动开始守护。"),
        ("auto_wifi_radio_enabled", "断网时自动打开 Wi-Fi",
         "保持在线时生效。会重新打开手动关闭的 Wi-Fi，使用已保存的校园网配置。"),
        ("standby_reauth_enabled", "有线在线时允许备用无线重认证",
         "默认仅监测。开启后可提交登录，可能影响同账号设备。远控繁忙时跳过，始终不注销。"),
        ("allow_manual_proxy_recovery", "代理故障时临时关闭系统代理",
         "确认故障后才临时关闭，恢复后还原原值。"),
        ("backup_network_enabled", "切换备用 Wi-Fi",
         "校园网恢复失败或停放后，只切已保存的备用网络；未配置备用列表时"
         "不动作，15 分钟至多切换一次，校园网恢复后切回。"),
        ("remote_restart_enabled", "网络恢复后唤起 UU",
         "仅尝试唤起，不关闭进程或重启服务。默认关闭。"),
        ("uu_service_health_enabled", "恢复后 UU 离线时重启其服务",
         "网络恢复后宽限期满 UU 外连仍为 0，才重启 GameViewerService "
         "并验证连接；30 分钟至多一次。默认开启。"),
    )

    def __init__(self, config: Optional[Mapping] = None,
                 events: Sequence[str] = (),
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = dict(config or {})
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 26, 46, 30)
        layout.setSpacing(14)
        layout.addWidget(_label("在线守护", "pageTitle"))
        layout.addWidget(_label(
            "断网后先找回一条真正能上网的线路，再恢复远控。改动立即保存。",
            "subtitle", wrap=True))

        self.switches = {}
        for key, title, note in self.DAILY:
            frame, frame_layout = _card()
            row = SwitchRow(title, note,
                            bool(config_value(self._config, key)))
            row.toggled.connect(
                lambda checked, k=key, t=title:
                self._on_switch(k, t, checked))
            self.switches[key] = row
            frame_layout.addWidget(row)
            layout.addWidget(frame)

        frame, frame_layout = _card()
        header = QHBoxLayout()
        header.addWidget(_label("最近事件", "sectionTitle"))
        header.addStretch(1)
        log_button = _button("打开完整日志")
        log_button.clicked.connect(
            lambda: self.command_requested.emit("open_log", None))
        header.addWidget(log_button)
        frame_layout.addLayout(header)
        self._events_label = _label("", "cardNote", wrap=True)
        frame_layout.addWidget(self._events_label)
        layout.addWidget(frame)
        self.set_events(events)

        frame, frame_layout = _card()
        frame_layout.addWidget(_label("网络切换权限", "sectionTitle"))
        frame_layout.addWidget(_label(
            "需要 Windows 管理员确认一次。仅授权两张物理网卡的优先级及还原操作，"
            "授权时不会切换网络。更换网卡后请重新授权。", "cardNote", wrap=True))
        grant = _button("授权自动切换网络出口")
        grant.clicked.connect(lambda: self.command_requested.emit("metric_permissions", None))
        frame_layout.addWidget(grant)
        layout.addWidget(frame)
        frame, frame_layout = _card()
        frame_layout.addWidget(_label("高风险恢复", "sectionTitle"))
        frame_layout.addWidget(_label(
            "强制重启默认关闭，自动登录和锁屏需单独设置。"
            "旧会话复核沿用默认开启。有线正常时还需单独开启备用无线重认证。",
            "cardNote", wrap=True))
        self.reboot_row = SwitchRow(
            "允许锁屏时在故障持续15分钟后重启电脑",
            "连续故障 15 分钟后 60 秒倒计时强制重启，每 6 小时最多一次。",
            bool(config_value(self._config, "lifeline_reboot_enabled")))
        self.reboot_row.toggled.connect(self._on_reboot)
        frame_layout.addWidget(self.reboot_row)
        boot = _button("本机设置重启后自动登录与锁屏…")
        boot.clicked.connect(
            lambda: self.command_requested.emit("boot_recovery", None))
        frame_layout.addWidget(boot)
        frame_layout.addWidget(_label(
            "自动登录需本地输入Windows账户密码。启用后先做一次受控重启验收。",
            "cardNote", wrap=True))
        self.session_row = SwitchRow(
            "允许核验异常旧会话后无注销重认证",
            "仅当本账号已认证但公网仍异常，且两轮 Wi-Fi 绑定多目标探测"
            "都失败时，核对账号、IP 和 MAC。多设备时仅唯一匹配本机才处理，每 6 小时最多一次。",
            bool(config_value(
                self._config, "standby_session_reset_enabled")))
        self.session_row.toggled.connect(
            lambda checked: self._on_switch(
                "standby_session_reset_enabled", "旧会话重建", checked))
        frame_layout.addWidget(self.session_row)
        layout.addWidget(frame)

        self.toast = _label("", "toast")
        layout.addWidget(self.toast)
        layout.addStretch(1)
        scroll.setWidget(page)
        outer.addWidget(scroll)

    def set_config(self, config: Mapping,
                   events: Optional[Sequence[str]] = None) -> None:
        """Refresh switch states from a controller snapshot (no commands)."""
        self._config = dict(config or {})
        for key, row in self.switches.items():
            row.set_checked(bool(config_value(self._config, key)))
        self.reboot_row.set_checked(bool(config_value(
            self._config, "lifeline_reboot_enabled")))
        self.session_row.set_checked(bool(config_value(
            self._config, "standby_session_reset_enabled")))
        if events is not None:
            self.set_events(events)

    def set_events(self, events: Sequence[str]) -> None:
        self._events_label.setText(
            "\n".join(events) if events else "暂无事件记录")

    def _save(self, key: str, value, toast: str) -> None:
        self._config[key] = value
        self.command_requested.emit(
            "save_settings", settings_payload(key, value))
        self.toast.setText(toast)

    def _on_switch(self, key: str, title: str, checked: bool) -> None:
        row = self.switches.get(key, self.session_row)
        row.set_checked(checked)
        self._save(key, checked,
                   f"{title}已{'开启' if checked else '关闭'}，已保存。")

    def _on_reboot(self, checked: bool) -> None:
        if checked and not self._config.get("lifeline_reboot_enabled"):
            answer = QMessageBox.question(
                self, REBOOT_CONFIRM_TITLE, REBOOT_CONFIRM_TEXT)
            if answer != QMessageBox.StandardButton.Yes:
                self.reboot_row.set_checked(False)
                return
        self.reboot_row.set_checked(checked)
        self._save("lifeline_reboot_enabled", checked,
                   f"强制重启恢复已{'开启' if checked else '关闭'}，已保存。")


class SettingsPage(QWidget):
    """设置：日常项 + 高级参数折叠区，逐项对照旧六页签。"""

    command_requested = Signal(str, object)

    def __init__(self, config: Optional[Mapping] = None,
                 status_lines: Sequence[str] = (),
                 failover_text: str = "",
                 update_text: str = "",
                 account_label: str = "未设置",
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._config = dict(config or {})
        self._controls = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 26, 46, 30)
        layout.setSpacing(14)
        layout.addWidget(_label("设置", "pageTitle"))
        layout.addWidget(_label(
            "日常设置即改即存。高级参数默认收起，日常使用无需修改。",
            "subtitle", wrap=True))

        frame, frame_layout = _card()
        frame_layout.addWidget(_label("日常", "sectionTitle"))
        account_row = QHBoxLayout()
        texts = QVBoxLayout()
        texts.addWidget(_label("校园网账号", "cardTitle"))
        self._account_label = _label(
            f"当前账号：{account_label}。密码保存在 Windows 凭据管理器。",
            "cardNote", wrap=True)
        texts.addWidget(self._account_label)
        account_row.addLayout(texts, 1)
        account_button = _button("设置账号")
        account_button.clicked.connect(
            lambda: self.command_requested.emit("credentials", None))
        account_row.addWidget(account_button)
        frame_layout.addLayout(account_row)
        frame_layout.addWidget(self._choice_row(
            "yys", "运营商", YYS_CHOICES, value_first=True))
        self.update_row = SwitchRow(
            "自动检查更新",
            "启动 15 秒后检查，失败 5 分钟重试。只提醒，不自动下载安装。",
            bool(config_value(self._config, "update_check_enabled")))
        self.update_row.toggled.connect(
            lambda checked: self._save(
                "update_check_enabled", checked,
                f"自动检查更新已{'开启' if checked else '关闭'}，已保存。"))
        frame_layout.addWidget(self.update_row)
        update_row = QHBoxLayout()
        self._update_label = _label(update_text or "更新状态待确认",
                                    "cardNote", wrap=True)
        update_row.addWidget(self._update_label, 1)
        check_button = _button("立即检查更新")
        check_button.clicked.connect(
            lambda: self.command_requested.emit("check_update", None))
        update_row.addWidget(check_button)
        self.download_update_button = _button("下载更新", "primary")
        self.download_update_button.clicked.connect(
            lambda: self.command_requested.emit("download_update", None))
        self.download_update_button.setVisible(
            _has_update_available(self._config))
        update_row.addWidget(self.download_update_button)
        frame_layout.addLayout(update_row)
        layout.addWidget(frame)

        self.advanced_button = _button("高级参数（展开）", "ghost")
        self.advanced_button.setCheckable(True)
        self.advanced_button.clicked.connect(self._toggle_advanced)
        layout.addWidget(self.advanced_button)
        self.advanced = QWidget()
        advanced_layout = QVBoxLayout(self.advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(14)
        advanced_layout.addWidget(self._group_basic())
        advanced_layout.addWidget(self._group_network())
        advanced_layout.addWidget(self._group_recovery(failover_text))
        advanced_layout.addWidget(self._group_uu())
        advanced_layout.addWidget(self._group_diag(status_lines))
        self.advanced.setVisible(False)
        layout.addWidget(self.advanced)

        self.toast = _label("", "toast")
        layout.addWidget(self.toast)
        layout.addStretch(1)
        scroll.setWidget(page)
        outer.addWidget(scroll)

    # -- groups ----------------------------------------------------------
    def _group(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        frame, frame_layout = _card()
        frame_layout.addWidget(_label(title, "sectionTitle"))
        return frame, frame_layout

    def _group_basic(self) -> QFrame:
        frame, layout = self._group("基本")
        layout.addWidget(self._choice_row(
            "clash_auto_proxy", "重连成功后系统代理", CONSENT_CHOICES))
        layout.addWidget(self._text_row(
            "proxy_endpoint", "代理端点 host:port"))
        layout.addWidget(self._switch_row(
            "browser_fallback", "重连失败时自动打开 Edge 兜底"))
        layout.addWidget(self._text_row("ssid", "Wi-Fi 名称"))
        for key in ("interval", "threshold", "cooldown"):
            layout.addWidget(self._number_row(key))
        return frame

    def _group_network(self) -> QFrame:
        frame, layout = self._group("网络")
        layout.addWidget(self._choice_row(
            "failover_mode", "运行模式", MODE_CHOICES, value_first=True))
        layout.addWidget(self._choice_row(
            "failover_lock", "锁定目标", LOCK_CHOICES, value_first=True))
        layout.addWidget(self._switch_row(
            "clash_keep", "网络切换期间保持 Clash 原样（默认）"))
        layout.addWidget(_label("三轴观测", "cardTitle"))
        for key in ("snapshot_max_age", "snapshot_timeout",
                    "snapshot_interval"):
            layout.addWidget(self._number_row(key))
        proxy_button = _button("校园网代理兼容检查与修复…")
        proxy_button.clicked.connect(
            lambda: self.command_requested.emit("proxy_compat", None))
        layout.addWidget(proxy_button)
        return frame

    def _group_recovery(self, failover_text: str) -> QFrame:
        frame, layout = self._group("恢复")
        layout.addWidget(self._switch_row(
            "remote_guard", "远控探测（远程保障，只读）"))
        layout.addWidget(self._switch_row(
            "remote_defer_failback", "远程会话进行中推迟自动切回"))
        self._failover_label = _label(
            failover_text or "故障切换：等待首次观测", "cardNote",
            wrap=True)
        layout.addWidget(self._failover_label)
        layout.addWidget(_label(
            "三层恢复、强制重启和旧会话重建在“在线守护”页的高风险区。",
            "cardNote", wrap=True))
        return frame

    def _group_uu(self) -> QFrame:
        frame, layout = self._group("UU Remote")
        layout.addWidget(_label(
            "自动唤起开关在“在线守护”页。自动操作保留所有进程。手动重启仅处理当前用户的 "
            "GameViewer / GameViewerLauncher 用户态进程；不动 "
            "GameViewerService，也不重启 Windows 服务。"
            "真机首次清退仍会再次当面确认。", "cardNote", wrap=True))
        layout.addWidget(self._number_row("remote_restart_cooldown"))
        restart = _button("重启 UU Remote（手动）")
        restart.clicked.connect(
            lambda: self.command_requested.emit("restart_uu", None))
        layout.addWidget(restart)
        return frame

    def _group_diag(self, status_lines: Sequence[str]) -> QFrame:
        frame, layout = self._group("诊断")
        self._diag_label = _label(
            "\n".join(status_lines) if status_lines else "运行状态待确认",
            "cardNote", wrap=True)
        layout.addWidget(self._diag_label)
        actions = (
            ("detect_now", "立即检测"),
            ("verify_ethernet", "立即验证以太网"),
            ("verify_wifi", "立即验证 SNNU Wi-Fi"),
            ("open_log", "打开日志"),
            ("reconnect", "立即重连"),
            ("toggle_pause", "暂停/恢复"),
        )
        for command, title in actions:
            button = _button(title)
            button.clicked.connect(
                lambda _checked=False, c=command:
                self.command_requested.emit(c, None))
            layout.addWidget(button)
        return frame

    # -- control rows ------------------------------------------------------
    def _row(self, label: str, control: QWidget) -> QWidget:
        row = QWidget()
        row.setObjectName("settingRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(_label(label, "cardTitle"), 1)
        layout.addWidget(control)
        return row

    def _switch_row(self, key: str, title: str) -> SwitchRow:
        row = SwitchRow(title, "", bool(config_value(self._config, key)))
        row.toggled.connect(
            lambda checked, k=key, t=title, r=row:
            (r.set_checked(checked),
             self._save(k, checked,
                        f"{t}已{'开启' if checked else '关闭'}，已保存。")))
        self._controls[key] = row
        return row

    def _choice_row(self, key: str, title: str, choices,
                    value_first: bool = False) -> QWidget:
        combo = QComboBox()
        combo.setObjectName("choiceBox")
        combo.setMinimumWidth(168)
        current = config_value(self._config, key)
        for first, second in choices:
            label, value = (second, first) if value_first else (first, second)
            combo.addItem(label, value)
            if value == current or (
                    key == "failover_mode" and isinstance(current, str)
                    and str(value).upper() == current.upper()):
                combo.setCurrentIndex(combo.count() - 1)
        combo.currentIndexChanged.connect(
            lambda _index, k=key, t=title, c=combo:
            self._on_choice(k, t, c))
        self._controls[key] = combo
        return self._row(title, combo)

    def _on_choice(self, key: str, title: str, combo: QComboBox) -> None:
        value = combo.currentData()
        if key == "failover_mode" and value == "auto" \
                and not self._config.get("auto_switch_authorized"):
            answer = QMessageBox.question(
                self, AUTO_CONFIRM_TITLE, AUTO_CONFIRM_TEXT)
            if answer != QMessageBox.StandardButton.Yes:
                previous = str(config_value(self._config, key) or "monitor")
                restore_index = 0
                for index in range(combo.count()):
                    data = str(combo.itemData(index) or "")
                    if data.upper() == previous.upper() and data.upper() != "AUTO":
                        restore_index = index
                        break
                restore_label = combo.itemText(restore_index)
                QMessageBox.information(
                    self, "未授权", f"已保持「{restore_label}」，未启用智能自动。")
                combo.blockSignals(True)
                combo.setCurrentIndex(restore_index)
                combo.blockSignals(False)
                return
            self._config["auto_switch_authorized"] = True
            self.command_requested.emit(
                "save_settings", {"auto_switch_authorized": True,
                                  "failover_mode": "auto"})
            self.toast.setText("运行模式已保存。")
            return
        self._save(key, value, f"{title}已保存。")

    def _text_row(self, key: str, title: str) -> QWidget:
        edit = QLineEdit(str(config_value(self._config, key) or ""))
        edit.setObjectName("searchBox")
        edit.setFixedWidth(220)
        edit.editingFinished.connect(
            lambda k=key, t=title, e=edit:
            self._save(k, e.text(), f"{t}已保存。"))
        self._controls[key] = edit
        return self._row(title, edit)

    def _number_row(self, key: str) -> QWidget:
        spec = SPEC_BY_KEY[key]
        spin = _NumberSpinBox()
        spin.setObjectName("numberBox")
        spin.setRange(spec.minimum, spec.maximum)
        spin.setValue(int(config_value(self._config, key)))
        spin.setFixedWidth(156)
        spin.submitted.connect(lambda text, k=key: self.apply_number_text(k, text))
        self._controls[key] = spin
        return self._row(spec.label, spin)

    # -- behaviour ---------------------------------------------------------
    def refresh(self, config: Mapping,
                status_lines: Optional[Sequence[str]] = None,
                failover_text: Optional[str] = None,
                update_text: Optional[str] = None,
                account_label: Optional[str] = None) -> None:
        """Refresh controls from a snapshot; never emits save commands.

        A focused text/number field keeps the user's in-progress edit.
        """
        self._config = dict(config or {})
        for key, control in self._controls.items():
            value = config_value(self._config, key)
            if isinstance(control, SwitchRow):
                control.set_checked(bool(value))
            elif isinstance(control, QComboBox):
                for index in range(control.count()):
                    if control.itemData(index) == value or (
                            key == "failover_mode" and isinstance(value, str)
                            and str(control.itemData(index)).upper()
                            == value.upper()):
                        control.blockSignals(True)
                        control.setCurrentIndex(index)
                        control.blockSignals(False)
                        break
            elif isinstance(control, QLineEdit):
                if not control.hasFocus():
                    control.setText(str(value or ""))
            elif isinstance(control, QSpinBox):
                if not control.hasFocus():
                    try:
                        control.setValue(int(value))
                    except (TypeError, ValueError):
                        pass
        self.update_row.set_checked(bool(config_value(
            self._config, "update_check_enabled")))
        self.download_update_button.setVisible(
            _has_update_available(self._config))
        if status_lines is not None:
            self._diag_label.setText(
                "\n".join(status_lines) if status_lines else "运行状态待确认")
        if failover_text is not None:
            self._failover_label.setText(
                failover_text or "故障切换：等待首次观测")
        if update_text is not None:
            self._update_label.setText(update_text or "更新状态待确认")
        if account_label is not None:
            self._account_label.setText(
                f"当前账号：{account_label}。密码保存在 Windows 凭据管理器。")

    def apply_number_text(self, key: str, text: str) -> bool:
        """Validate then save; illegal values emit nothing."""
        ok, value, message = validate_number(key, text)
        spin = self._controls.get(key)
        if isinstance(spin, QSpinBox):
            spin.setValue(value if ok else int(config_value(self._config, key)))
        if not ok:
            self.toast.setText(message + "，未保存。")
            return False
        self._save(key, value, f"{SPEC_BY_KEY[key].label}已保存。")
        return True

    def _save(self, key: str, value, toast: str) -> None:
        self._config[key] = settings_payload(key, value)[key]
        self.command_requested.emit(
            "save_settings", settings_payload(key, value))
        self.toast.setText(toast)

    def _toggle_advanced(self) -> None:
        shown = self.advanced_button.isChecked()
        self.advanced.setVisible(shown)
        self.advanced_button.setText(
            "高级参数（收起）" if shown else "高级参数（展开）")

    def set_advanced_visible(self, shown: bool) -> None:
        self.advanced_button.setChecked(shown)
        self._toggle_advanced()


class CredentialsDialog(QDialog):
    """账号弹窗：文案对齐旧版，密码掩码，界面层不存密码。"""

    submitted = Signal(str, str)

    def __init__(self, initial_user: str = "",
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("校园网账号设置")
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_label("请输入校园网账号与密码", "dialogTitle"))
        layout.addWidget(_label("仅保存在本机 Windows 凭据管理器中",
                                "cardNote"))
        self.user_edit = QLineEdit(initial_user)
        self.user_edit.setObjectName("searchBox")
        self.password_edit = QLineEdit()
        self.password_edit.setObjectName("searchBox")
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        for title, edit in (("账号", self.user_edit),
                            ("密码", self.password_edit)):
            row = QHBoxLayout()
            row.addWidget(_label(title, "cardTitle"))
            row.addWidget(edit, 1)
            layout.addLayout(row)
        save = _button("保存", "primary")
        save.clicked.connect(self._on_save)
        layout.addWidget(save)

    def _on_save(self) -> None:
        user = self.user_edit.text().strip()
        password = self.password_edit.text()
        if not user or not password:
            QMessageBox.warning(self, "信息不完整", "账号和密码都不能为空")
            return
        self.submitted.emit(user, password)
        self.password_edit.clear()
        self.accept()


class ProxyCompatDialog(QDialog):
    """代理诊断弹窗：报告外部喂入，修复动作发命令，不直接改系统。"""

    command_requested = Signal(str, object)

    def __init__(self, heading: str = "正在检查本机配置…",
                 guidance: str = "请稍候，检查不会修改代理或断开网络。",
                 report: str = "",
                 parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("校园网代理兼容检查")
        self.setModal(True)
        self.resize(640, 520)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        layout.addWidget(_label("代理兼容检查", "dialogTitle"))
        layout.addWidget(_label(
            "只检查这台电脑。需要修复时，先备份，再由你确认。",
            "cardNote", wrap=True))
        frame, frame_layout = _card()
        self.heading_label = _label(heading, "sectionTitle", wrap=True)
        self.guidance_label = _label(guidance, "cardNote", wrap=True)
        frame_layout.addWidget(self.heading_label)
        frame_layout.addWidget(self.guidance_label)
        layout.addWidget(frame)

        toolbar = QHBoxLayout()
        self.report_button = _button("查看检查报告")
        self.report_button.setCheckable(True)
        self.report_button.clicked.connect(self._toggle_report)
        repair_button = _button("展开修复选项")
        repair_button.setCheckable(True)
        repair_button.clicked.connect(
            lambda checked: self.repairs.setVisible(checked))
        recheck = _button("重新检查", "primary")
        recheck.clicked.connect(
            lambda: self.command_requested.emit("proxy_recheck", None))
        toolbar.addWidget(recheck)
        toolbar.addStretch(1)
        toolbar.addWidget(repair_button)
        toolbar.addWidget(self.report_button)
        layout.addLayout(toolbar)

        self.report_label = _label(report or "暂无检查报告", "cardNote",
                                   wrap=True)
        self.report_label.setVisible(False)
        layout.addWidget(self.report_label)

        self.repairs = QWidget()
        repair_layout = QVBoxLayout(self.repairs)
        repair_layout.setContentsMargins(0, 0, 0, 0)
        repair_layout.addWidget(_label(
            "按需修复：修改前先暂停助手；持久修复还需退出 Clash Verge。",
            "cardNote", wrap=True))
        for command, title in (
                ("proxy_repair_bypass", "修复系统绕过"),
                ("proxy_restore_backup", "恢复最近备份"),
                ("proxy_export_rules", "导出 Clash 规则")):
            button = _button(title)
            button.clicked.connect(
                lambda _checked=False, c=command:
                self.command_requested.emit(c, None))
            repair_layout.addWidget(button)
        self.repairs.setVisible(False)
        layout.addWidget(self.repairs)

        layout.addWidget(_label(
            "系统代理、PAC 和 TUN 的作用范围不同；"
            "报告不会把未确认的规则当作已生效。", "cardNote", wrap=True))
        close = _button("关闭窗口")
        close.clicked.connect(self.reject)
        layout.addWidget(close, alignment=Qt.AlignmentFlag.AlignRight)

    def set_report(self, heading: str, guidance: str, report: str) -> None:
        self.heading_label.setText(heading)
        self.guidance_label.setText(guidance)
        self.report_label.setText(report or "暂无检查报告")

    def _toggle_report(self) -> None:
        shown = self.report_button.isChecked()
        self.report_label.setVisible(shown)
        self.report_button.setText("收起检查报告" if shown else "查看检查报告")
