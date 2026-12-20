"""PySide6 main-window shell (P2/P3 of the frontend refactor).

One window, four pages, A daytime / B nighttime themes sharing one
layout. The overview renders a read-only ``UiState`` snapshot; rendering
never performs network or system checks. Commands leave through the
``command_requested`` signal so the application controller (P1 seam)
stays the only place that touches the backend. The old Tk shell and the
tray are untouched in this stage.
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from campus_qt_priority import BackupWifiEntry, PriorityPage
from campus_qt_settings import GuardPage, SettingsPage
from campus_qt_theme import stylesheet, tone_color
from campus_ui_prefs import load_theme_mode, resolve_theme, save_theme
from campus_ui_state import (
    OVERALL_HEALTHY,
    PathCard,
    StepView,
    UiState,
    UuView,
)

PAGES = (
    ("overview", "概览"),
    ("priority", "网络优先级"),
    ("guard", "在线守护"),
    ("settings", "设置"),
)
THEME_MODES = (("light", "白天"), ("dark", "夜晚"), ("auto", "自动"))
STEP_NAMES = {
    "detect": "检测网络", "wifi_ready": "连接无线", "portal": "校园认证",
    "internet": "验证上网", "route": "切换出口", "uu": "恢复 UU",
}
STEP_STATE_TEXT = {
    "done": "已完成", "active": "进行中", "failed": "失败",
    "pending": "待执行", "skipped": "已跳过", "disabled": "未启用",
}


def demo_state() -> UiState:
    """Snapshot used until the controller feeds real state (P1/P5)."""
    return UiState(
        overall=OVERALL_HEALTHY,
        headline="正在使用 SNNU，校园认证有效，公网验证通过。"
                 "有线未连接，恢复后会自动切回。",
        active_path="wifi",
        standby_path="ethernet",
        mode_label="智能自动",
        monitor_label="监测中",
        ethernet=PathCard(
            role="ethernet", title="以太网", assignment="STANDBY",
            tone="idle", state_label="未连接", internet_tone="idle",
            verified=None,
            fields=(("状态", "未连接"), ("最近验证", "—")),
        ),
        wifi=PathCard(
            role="wifi", title="SNNU Wi-Fi", assignment="PRIMARY",
            tone="ok", state_label="已认证", internet_tone="ok",
            verified=True,
            fields=(("状态", "已认证"), ("最近验证", "刚刚")),
        ),
        pipeline=tuple(
            StepView(key=key, label=STEP_NAMES[key], status="done")
            for key in STEP_NAMES
        ),
        uu=UuView(enabled=True, label="已外连", tone="ok", last_ok=True,
                  detail="本机已连通，远端以 UU 客户端为准"),
    )


DEMO_SAVED_WIFI = ("手机热点", "办公室网络", "图书馆访客", "宿舍路由器")


def demo_backup_entries() -> tuple:
    """Demo rows until the controller feeds the real snapshot (P5)."""
    return (
        BackupWifiEntry("手机热点", enabled=True, visible=True,
                        last_success=None),
        BackupWifiEntry("办公室网络", enabled=True, visible=False,
                        last_success="12 月 15 日"),
    )


def _label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def _extract_update_banner(state, config) -> tuple[bool, str]:
    """Return ``(visible, text)`` from optional snapshot update fields."""
    available = config.get("update_available") if isinstance(config, dict) else None
    info = config.get("update_info") if isinstance(config, dict) else None
    if available is None and state is not None:
        available = getattr(state, "update_available", None)
    if info is None and state is not None:
        info = getattr(state, "update_info", None)
    if available is False:
        return False, ""
    tag = ""
    if isinstance(info, str):
        tag = info.strip()
    elif isinstance(info, dict):
        tag = str(info.get("tag") or info.get("name") or "").strip()
    elif info is not None and info is not False:
        tag = str(getattr(info, "tag", "") or getattr(info, "name", "") or "").strip()
    if tag:
        return True, f"发现新版本 {tag}"
    if available is True:
        return True, "发现新版本，可立即下载更新"
    return False, ""


def _button(text: str, name: str) -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    return widget


def _card(title: str) -> tuple[QFrame, QVBoxLayout, QLabel, QLabel]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(4)
    title_label = _label(title, "cardTitle")
    value_label = _label("—", "cardValue")
    note_label = _label("", "cardNote", wrap=True)
    layout.addWidget(title_label)
    layout.addWidget(value_label)
    layout.addWidget(note_label)
    layout.addStretch(1)
    return frame, layout, value_label, note_label


class CampusMainWindow(QMainWindow):
    """Qt shell: sidebar navigation plus four pages, theme at bottom-left."""

    command_requested = Signal(str)
    # (command, payload) from the priority page: save/test/refresh.
    priority_command_requested = Signal(str, object)
    guard_command_requested = Signal(str, object)
    settings_command_requested = Signal(str, object)
    theme_mode_changed = Signal(str)

    def __init__(
        self,
        state: Optional[UiState] = None,
        theme_mode: Optional[str] = None,
        *,
        persist_theme: Callable[[str], bool] = save_theme,
        hour_provider: Callable[[], int] = lambda: datetime.now().hour,
        version: str = "0.13.7",
        backup_entries=None,
        saved_wifi_candidates=None,
        config=None,
        guard_events=None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("校园网自动重连助手")
        self.resize(1080, 700)
        self.setMinimumSize(860, 560)
        self._persist_theme = persist_theme
        self._hour_provider = hour_provider
        self._theme_mode = theme_mode or load_theme_mode(default="auto")
        self._effective_theme = resolve_theme(
            self._theme_mode, self._hour_provider())
        self._state = state or demo_state()
        # P5: closing the window hides to tray; quit goes through on_quit.
        self.close_to_tray = True
        self._force_close = False

        root = QWidget()
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self._build_sidebar(version))
        self._stack = QStackedWidget()
        self._overview_widgets = {}
        self._stack.addWidget(self._scroll(self._build_overview()))
        self.priority_page = PriorityPage(
            backup_entries if backup_entries is not None
            else demo_backup_entries(),
            saved_wifi_candidates if saved_wifi_candidates is not None
            else DEMO_SAVED_WIFI,
        )
        self.priority_page.command_requested.connect(
            self.priority_command_requested)
        self._stack.addWidget(self.priority_page)
        demo_config = {
            "lifeline_enabled": True, "autostart": True,
            "allow_manual_proxy_recovery": True,
            "remote_restart_enabled": False, "yys": "mobile",
            "update_check_enabled": True,
        }
        effective_config = config if config is not None else demo_config
        self.guard_page = GuardPage(
            effective_config,
            guard_events if guard_events is not None else (
                "演示事件：14:02 有线断开，已切换 SNNU 并认证成功",
                "演示事件：13:47 代理故障，已临时关闭系统代理后还原",
            ))
        self.guard_page.command_requested.connect(
            self.guard_command_requested)
        self._stack.addWidget(self.guard_page)
        self.settings_page = SettingsPage(
            effective_config,
            status_lines=("演示状态：监测中", "上次重连成功：刚刚"),
            failover_text="演示状态：故障切换智能自动，当前出口 SNNU",
            update_text="演示状态：已是最新版本",
            account_label="演示账号")
        self.settings_page.command_requested.connect(
            self.settings_command_requested)
        self._stack.addWidget(self.settings_page)
        root_layout.addWidget(self._stack, 1)
        self.setCentralWidget(root)

        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(60_000)
        self._auto_timer.timeout.connect(self._refresh_auto_theme)
        self._auto_timer.start()

        self._apply_theme()
        self.render(self._state)
        self._sync_update_banner(self._state, effective_config)
        self.show_page("overview")

    # -- construction ----------------------------------------------------
    def _scroll(self, page: QWidget) -> QScrollArea:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidget(page)
        return area

    def _page(self, title: str, subtitle: str) -> tuple[QWidget, QVBoxLayout]:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(30, 26, 30, 30)
        layout.setSpacing(14)
        layout.addWidget(_label(title, "pageTitle"))
        layout.addWidget(_label(subtitle, "subtitle", wrap=True))
        return page, layout

    def _build_sidebar(self, version: str) -> QWidget:
        side = QWidget()
        side.setObjectName("sidebar")
        side.setFixedWidth(208)
        layout = QVBoxLayout(side)
        layout.setContentsMargins(14, 22, 14, 16)
        layout.setSpacing(4)
        layout.addWidget(_label("校园网助手", "brand"))
        layout.addWidget(_label(f"版本 {version}", "version"))
        layout.addSpacing(14)

        self._nav_group = QButtonGroup(self)
        self._nav_buttons = {}
        for key, title in PAGES:
            button = _button(title, "nav")
            button.setCheckable(True)
            button.clicked.connect(
                lambda _checked=False, k=key: self.show_page(k))
            self._nav_group.addButton(button)
            self._nav_buttons[key] = button
            layout.addWidget(button)

        layout.addStretch(1)
        layout.addWidget(self._build_theme_box())
        layout.addWidget(_label("关闭窗口后仍在托盘运行", "sidefoot"))
        return side

    def _build_theme_box(self) -> QWidget:
        box = QWidget()
        box.setObjectName("themeBox")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 12, 0, 8)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.addWidget(_label("主题", "themeLabel"))
        header.addStretch(1)
        self._theme_now = _label("", "themeLabel")
        header.addWidget(self._theme_now)
        layout.addLayout(header)

        seg = QWidget()
        seg.setObjectName("themeSeg")
        seg_layout = QHBoxLayout(seg)
        seg_layout.setContentsMargins(3, 3, 3, 3)
        seg_layout.setSpacing(2)
        self._theme_group = QButtonGroup(self)
        self._theme_buttons = {}
        for mode, title in THEME_MODES:
            button = _button(title, "themeBtn")
            button.setCheckable(True)
            button.clicked.connect(
                lambda _checked=False, m=mode: self.set_theme_mode(m))
            self._theme_group.addButton(button)
            self._theme_buttons[mode] = button
            seg_layout.addWidget(button, 1)
        layout.addWidget(seg)
        return box

    def _build_overview(self) -> QWidget:
        page, layout = self._page(
            "概览", "当前靠哪条网工作、为什么还没恢复、下一步做什么，一眼看清。")
        banner = QFrame()
        banner.setObjectName("card")
        banner_layout = QHBoxLayout(banner)
        banner_layout.setContentsMargins(18, 12, 18, 12)
        banner_layout.setSpacing(12)
        self._update_banner_label = _label("", "cardTitle", wrap=True)
        self._update_banner_label.setTextFormat(Qt.TextFormat.PlainText)
        download_btn = _button("下载更新", "primary")
        download_btn.clicked.connect(
            lambda: self.command_requested.emit("download_update"))
        banner_layout.addWidget(self._update_banner_label, 1)
        banner_layout.addWidget(download_btn)
        banner.setVisible(False)
        self._update_banner = banner
        self._update_banner_button = download_btn
        layout.addWidget(banner)

        hero = QFrame()
        hero.setObjectName("hero")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(24, 22, 24, 22)
        hero_layout.setSpacing(6)
        kicker = _label("", "heroKicker", wrap=True)
        kicker.setTextFormat(Qt.TextFormat.PlainText)
        big_row = QHBoxLayout()
        dot = _label("●", "heroDot")
        dot.setStyleSheet("font-size: 20px;")
        big = _label("", "heroBig")
        big_row.addWidget(dot)
        big_row.addWidget(big)
        big_row.addStretch(1)
        text = _label("", "heroText", wrap=True)
        actions = QHBoxLayout()
        detect = _button("立即检测", "primary")
        detect.clicked.connect(
            lambda: self.command_requested.emit("detect_now"))
        recover = _button("尝试恢复", "ghost")
        recover.clicked.connect(
            lambda: self.command_requested.emit("reconnect"))
        manage = _button("管理备用 Wi-Fi", "ghost")
        manage.clicked.connect(lambda: self.show_page("priority"))
        for widget in (detect, recover, manage):
            actions.addWidget(widget)
        actions.addStretch(1)
        hero_layout.addWidget(kicker)
        hero_layout.addLayout(big_row)
        hero_layout.addWidget(text)
        hero_layout.addSpacing(8)
        hero_layout.addLayout(actions)
        layout.addWidget(hero)

        cards = QHBoxLayout()
        cards.setSpacing(14)
        self._card_widgets = {}
        for role, title in (("ethernet", "有线"), ("wifi", "SNNU Wi-Fi"),
                            ("uu", "UU 远控")):
            frame, _layout, value, note = _card(title)
            self._card_widgets[role] = (value, note)
            cards.addWidget(frame, 1)
        layout.addLayout(cards)

        steps_card = QFrame()
        steps_card.setObjectName("card")
        steps_layout = QVBoxLayout(steps_card)
        steps_layout.setContentsMargins(18, 16, 18, 16)
        steps_layout.addWidget(_label("恢复进度", "cardTitle"))
        self._steps_layout = QHBoxLayout()
        steps_layout.addLayout(self._steps_layout)
        layout.addWidget(steps_card)
        layout.addStretch(1)
        self._overview_widgets = {
            "kicker": kicker, "dot": dot, "big": big, "text": text,
        }
        return page

    def _static_row(self, title: str, note: str,
                    action: str = "") -> QFrame:
        frame = QFrame()
        frame.setObjectName("card")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(18, 14, 18, 14)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addWidget(_label(title, "cardTitle"))
        texts.addWidget(_label(note, "cardNote", wrap=True))
        layout.addLayout(texts, 1)
        if action:
            button = _button(action, "mini")
            button.setEnabled(False)
            layout.addWidget(button)
        return frame

    def _build_guard(self) -> QWidget:
        page, layout = self._page(
            "在线守护", "断网后先找回一条真正能上网的线路，再恢复远控。")
        rows = (
            ("保持在线", "自动检测、认证、切换备用网络并恢复 UU。", "已开启"),
            ("开机自启", "登录 Windows 后自动开始守护。", "已开启"),
            ("代理故障时临时关闭系统代理",
             "确认直连可用且故障来自代理后才处理，恢复后还原原值。", "已开启"),
            ("网络恢复后唤起 UU",
             "仅尝试唤起，不关闭进程或重启服务。", "未开启"),
        )
        for title, note, action in rows:
            layout.addWidget(self._static_row(title, note, action))
        layout.addWidget(_label(
            "骨架阶段：开关与事件时间线将在 P4 接入，安全档保持不变。",
            "subtitle", wrap=True))
        layout.addStretch(1)
        return page

    def _build_settings(self) -> QWidget:
        page, layout = self._page(
            "设置", "日常设置即改即存。高级参数默认收起，日常使用无需修改。")
        rows = (
            ("校园网账号", "账号和密码保存在 Windows 凭据管理器。", "设置账号"),
            ("运营商", "登录校园网时使用的运营商。", "中国移动"),
            ("自动检查更新", "只提醒，不自动下载安装。", "已开启"),
            ("高级参数", "检测间隔、失败阈值、认证冷却和观测参数。", "展开"),
        )
        for title, note, action in rows:
            layout.addWidget(self._static_row(title, note, action))
        layout.addWidget(_label(
            "骨架阶段：设置项将在 P4 与旧设置窗口逐项对照后接入。",
            "subtitle", wrap=True))
        layout.addStretch(1)
        return page

    # -- behaviour ---------------------------------------------------------
    @property
    def theme_mode(self) -> str:
        return self._theme_mode

    @property
    def effective_theme(self) -> str:
        return self._effective_theme

    @property
    def current_page(self) -> str:
        return PAGES[self._stack.currentIndex()][0]

    def show_page(self, key: str) -> None:
        for index, (page_key, _title) in enumerate(PAGES):
            if page_key == key:
                self._stack.setCurrentIndex(index)
                self._nav_buttons[key].setChecked(True)
                return
        raise ValueError(f"unknown page: {key}")

    def set_theme_mode(self, mode: str, *, persist: bool = True) -> None:
        if mode not in dict(THEME_MODES):
            raise ValueError(f"unknown theme mode: {mode}")
        self._theme_mode = mode
        if persist:
            self._persist_theme(mode)
        self._apply_theme()
        self.theme_mode_changed.emit(mode)

    def _refresh_auto_theme(self) -> None:
        if self._theme_mode == "auto":
            self._apply_theme()

    def _apply_theme(self) -> None:
        self._effective_theme = resolve_theme(
            self._theme_mode, self._hour_provider())
        self.setStyleSheet(stylesheet(self._effective_theme))
        for mode, button in self._theme_buttons.items():
            button.setChecked(mode == self._theme_mode)
        name = "白天" if self._effective_theme == "light" else "夜晚"
        prefix = "自动 · " if self._theme_mode == "auto" else ""
        self._theme_now.setText(prefix + name)
        self._paint_status_dot()

    def _paint_status_dot(self) -> None:
        dot = self._overview_widgets.get("dot")
        if dot is not None:
            color = tone_color(self._effective_theme,
                               self._state.overall_tone)
            dot.setStyleSheet(f"font-size: 20px; color: {color};")

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self.close_to_tray and not self._force_close:
            event.ignore()
            self.hide()
            return
        super().closeEvent(event)

    def force_close(self) -> None:
        self._force_close = True
        self.close()

    def _sync_update_banner(self, state, config) -> None:
        visible, text = _extract_update_banner(state, config)
        self._update_banner_label.setText(text)
        self._update_banner.setVisible(visible)

    def apply_snapshot(self, state=None, config=None, events=None,
                       backup_entries=None, candidates=None,
                       status_lines=None, failover_text=None,
                       update_text=None, account_label=None) -> None:
        """Feed one controller snapshot into all four pages (read-only)."""
        if state is not None:
            self.render(state)
            if (config and state.active_path == "ethernet"
                    and config.get("_standby_detail")):
                self._card_widgets["wifi"][1].setText(config["_standby_detail"])
        if config is not None or (
            state is not None and (
                hasattr(state, "update_available")
                or hasattr(state, "update_info")
            )
        ):
            self._sync_update_banner(state, config)
        if backup_entries is not None or candidates is not None:
            self.priority_page.set_snapshot(
                backup_entries if backup_entries is not None
                else self.priority_page.entries, candidates)
        if config is not None:
            self.guard_page.set_config(config, events)
            self.settings_page.refresh(
                config, status_lines=status_lines,
                failover_text=failover_text, update_text=update_text,
                account_label=account_label)
        elif events is not None:
            self.guard_page.set_events(events)

    def render(self, state: UiState) -> None:
        """Render one read-only snapshot. No network or system checks."""
        self._state = state
        widgets = self._overview_widgets
        active = {"ethernet": "有线", "wifi": "SNNU WI-FI"}.get(state.active_path)
        if not active and state.windows_egress_alias:
            route_text = f"Windows 选路 · {state.windows_egress_alias}（物理出口待确认）"
        else:
            route_text = f"当前出口 · {active or '待确认'}"
        widgets["kicker"].setText(route_text)
        widgets["big"].setText(state.overall_label)
        widgets["text"].setText(state.headline or "等待首次检测结果")
        self._paint_status_dot()

        for role in ("ethernet", "wifi"):
            value, note = self._card_widgets[role]
            card = state.card(role)
            if card is None:
                value.setText("待确认")
                note.setText("尚无检测数据")
            else:
                value.setText(card.state_label)
                assignment = {"PRIMARY": "主用链路",
                              "STANDBY": "备用链路"}.get(
                                  card.assignment, card.assignment_label)
                note.setText(
                    f"{assignment} · 最近验证 {card.field('最近验证')}")
        uu_value, uu_note = self._card_widgets["uu"]
        uu_value.setText(state.uu.label)
        uu_note.setText(state.uu.detail or "恢复结果待确认")

        while self._steps_layout.count():
            item = self._steps_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        steps = state.pipeline or tuple(
            StepView(key=key, label=STEP_NAMES[key], status="pending")
            for key in STEP_NAMES
        )
        for step in steps:
            cell = QWidget()
            cell.setObjectName("stepCell")
            cell_layout = QVBoxLayout(cell)
            cell_layout.setContentsMargins(2, 6, 2, 2)
            cell_layout.setSpacing(3)
            dot = _label("●", "stepDot")
            dot.setAlignment(Qt.AlignmentFlag.AlignCenter)
            dot.setStyleSheet(
                "color: %s;" % tone_color(self._effective_theme, step.tone))
            name = _label(STEP_NAMES.get(step.key, step.label), "stepName")
            name.setAlignment(Qt.AlignmentFlag.AlignCenter)
            status = _label(
                STEP_STATE_TEXT.get(step.status, step.status), "stepState")
            status.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell_layout.addWidget(dot)
            cell_layout.addWidget(name)
            cell_layout.addWidget(status)
            self._steps_layout.addWidget(cell, 1)
