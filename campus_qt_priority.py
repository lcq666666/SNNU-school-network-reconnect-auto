"""Network priority page (P3 of the frontend refactor).

One ranked list: wired fixed first, SNNU fixed second, then backup
Wi-Fi rows the user can drag to reorder. The page only renders a
snapshot fed in from outside (visibility / last-success included);
rendering never runs netsh or any network check. Every edit is emitted
immediately through ``command_requested`` so the controller can persist
it to the existing ``backup_wifi_profiles`` / ``backup_wifi_disabled``
config keys. Pure list<->config mapping lives in module functions so it
is unit-testable without Qt widgets.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Iterable, Mapping, Optional, Sequence

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from campus_saved_wifi import clean_order

CAMPUS_NAME = "SNNU"
ADD_HINT = "加入的 Wi-Fi 可自动连接，包括可能消耗流量的手机热点。"
ADD_REFRESH_HINT = "新网络请先在 Windows 连接一次，再刷新。"
REMOVE_HINT = "移除只取消助手的自动连接权限，不会删除 Windows 里保存的网络。"
TEST_CONFIRM_TITLE = "测试备用 Wi-Fi"
TEST_CONFIRM_TEXT = "测试会短暂切换无线连接并尝试还原。远控可能中断。继续？"


@dataclass(frozen=True)
class BackupWifiEntry:
    """One backup row as fed in by the controller snapshot."""

    name: str
    enabled: bool = True
    visible: Optional[bool] = None  # None = unknown, never guessed
    last_success: Optional[str] = None  # display text, None = no record


# -- pure logic -----------------------------------------------------------

def entries_from_config(
    profiles: object,
    disabled: object,
    *,
    visible: Optional[Mapping[str, bool]] = None,
    last_success: Optional[Mapping[str, str]] = None,
) -> list[BackupWifiEntry]:
    """Build rows from the two existing config values plus snapshot data."""
    disabled_set = set(clean_order(disabled))
    rows = []
    for name in clean_order(profiles):
        if name == CAMPUS_NAME:
            continue
        rows.append(BackupWifiEntry(
            name=name,
            enabled=name not in disabled_set,
            visible=None if visible is None else visible.get(name),
            last_success=None if last_success is None
            else last_success.get(name),
        ))
    return rows


def config_from_entries(
    entries: Sequence[BackupWifiEntry],
) -> dict[str, list[str]]:
    """Map rows back to the existing config keys, order preserved."""
    order = clean_order([entry.name for entry in entries
                         if entry.name != CAMPUS_NAME])
    disabled = [entry.name for entry in entries
                if not entry.enabled and entry.name in order]
    return {"backup_wifi_profiles": order,
            "backup_wifi_disabled": disabled}


def add_entries(
    entries: Sequence[BackupWifiEntry], names: Iterable[str],
) -> list[BackupWifiEntry]:
    """Append new backups, skipping duplicates, blanks and SNNU itself."""
    result = list(entries)
    known = {entry.name for entry in result}
    for name in clean_order(list(names)):
        if name != CAMPUS_NAME and name not in known:
            result.append(BackupWifiEntry(name=name))
            known.add(name)
    return result


def remove_entry(
    entries: Sequence[BackupWifiEntry], name: str,
) -> list[BackupWifiEntry]:
    return [entry for entry in entries if entry.name != name]


def set_entry_enabled(
    entries: Sequence[BackupWifiEntry], name: str, enabled: bool,
) -> list[BackupWifiEntry]:
    return [replace(entry, enabled=enabled) if entry.name == name else entry
            for entry in entries]


def move_entry(
    entries: Sequence[BackupWifiEntry], source: int, target: int,
) -> list[BackupWifiEntry]:
    """Move one backup row; out-of-range indices are clamped, not fatal."""
    result = list(entries)
    if not result:
        return result
    source = max(0, min(source, len(result) - 1))
    target = max(0, min(target, len(result) - 1))
    result.insert(target, result.pop(source))
    return result


def visible_text(entry: BackupWifiEntry) -> str:
    if entry.visible is None:
        return "附近可见：未知"
    return "附近可见" if entry.visible else "不在附近"


def last_success_text(entry: BackupWifiEntry) -> str:
    return f"上次成功 {entry.last_success}" if entry.last_success \
        else "上次成功 —"


# -- widgets --------------------------------------------------------------

def _label(text: str, name: str = "", wrap: bool = False) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def _button(text: str, name: str) -> QPushButton:
    widget = QPushButton(text)
    widget.setObjectName(name)
    widget.setCursor(Qt.CursorShape.PointingHandCursor)
    return widget


class AddBackupDialog(QDialog):
    """Pick from Windows-saved networks fed in by the controller.

    The dialog never runs netsh itself; candidates arrive as a plain
    list of profile names.
    """

    def __init__(
        self,
        candidates: Sequence[str],
        already_added: Iterable[str],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("添加备用 Wi-Fi")
        self.setMinimumSize(440, 460)
        added = set(already_added)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_label("添加备用 Wi-Fi", "dialogTitle"))
        layout.addWidget(_label(ADD_HINT, "subtitle", wrap=True))
        self.search = QLineEdit()
        self.search.setObjectName("searchBox")
        self.search.setPlaceholderText("搜索 Windows 已保存的网络")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        self.list = QListWidget()
        self.list.setObjectName("candidateList")
        for name in clean_order(list(candidates)):
            if name == CAMPUS_NAME:
                continue
            item = QListWidgetItem(name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            if name in added:
                item.setText(f"{name}（已加入）")
                item.setFlags(item.flags()
                              & ~Qt.ItemFlag.ItemIsEnabled
                              & ~Qt.ItemFlag.ItemIsUserCheckable)
            else:
                item.setFlags(item.flags()
                              | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Unchecked)
            self.list.addItem(item)
        layout.addWidget(self.list, 1)
        layout.addWidget(_label(ADD_REFRESH_HINT, "subtitle", wrap=True))
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = _button("取消", "ghost")
        cancel.clicked.connect(self.reject)
        confirm = _button("加入备用", "primary")
        confirm.clicked.connect(self.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        layout.addLayout(buttons)

    def _filter(self, text: str) -> None:
        needle = text.strip().casefold()
        for index in range(self.list.count()):
            item = self.list.item(index)
            name = item.data(Qt.ItemDataRole.UserRole) or ""
            item.setHidden(bool(needle)
                           and needle not in name.casefold())

    def selected_names(self) -> list[str]:
        names = []
        for index in range(self.list.count()):
            item = self.list.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                names.append(item.data(Qt.ItemDataRole.UserRole))
        return names


class PriorityPage(QWidget):
    """Ranked list page; edits leave immediately as commands."""

    # (command, payload): save -> config dict, test -> profile name,
    # refresh_candidates -> None
    command_requested = Signal(str, object)

    def __init__(
        self,
        entries: Sequence[BackupWifiEntry] = (),
        candidates: Sequence[str] = (),
        *,
        confirm_test: Optional[Callable[[str], bool]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._entries = list(entries)
        self._candidates = list(candidates)
        self._confirm_test = confirm_test or self._confirm_test_dialog
        self._drag_index: Optional[int] = None
        self._drag_start_y = 0
        self._row_height = 64
        self._rendered_signature: Optional[tuple] = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 26, 30, 30)
        layout.setSpacing(12)
        layout.addWidget(_label("网络优先级", "pageTitle"))
        layout.addWidget(_label(
            "使用顺序：有线 → SNNU → 下列备用网络。前两项固定，"
            "备用网络拖动把手排序，改动立即保存。", "subtitle", wrap=True))
        layout.addWidget(self._fixed_row(
            1, "有线", "固定第一 · 未插入时等待，稳定后自动切回"))
        layout.addWidget(self._fixed_row(
            2, "SNNU", "固定第二 · 需要接管时才补登"))

        header = QHBoxLayout()
        header.addWidget(_label("备用 Wi-Fi", "sectionTitle"))
        header.addStretch(1)
        refresh = _button("刷新已保存网络", "mini")
        refresh.clicked.connect(
            lambda: self.command_requested.emit("refresh_candidates", None))
        add = _button("添加备用 Wi-Fi", "primary")
        add.clicked.connect(self.open_add_dialog)
        header.addWidget(refresh)
        header.addWidget(add)
        layout.addLayout(header)

        self._list = QListWidget()
        self._list.setObjectName("priorityList")
        self._list.setSelectionMode(
            QListWidget.SelectionMode.NoSelection)
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        layout.addWidget(self._list, 1)

        self._empty = _label(
            "还没有备用 Wi-Fi。点“添加备用 Wi-Fi”，从 Windows "
            "已保存的网络里选。", "subtitle", wrap=True)
        layout.addWidget(self._empty)
        layout.addWidget(_label(REMOVE_HINT, "subtitle", wrap=True))
        self._toast = _label("", "toast")
        layout.addWidget(self._toast)
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(lambda: self._toast.setText(""))
        self._rebuild()

    # -- snapshot in ------------------------------------------------------
    @property
    def entries(self) -> list[BackupWifiEntry]:
        return list(self._entries)

    def set_snapshot(
        self,
        entries: Sequence[BackupWifiEntry],
        candidates: Optional[Sequence[str]] = None,
    ) -> None:
        """Replace rows/candidates with a fresh controller snapshot."""
        new_entries = list(entries)
        new_candidates = (self._candidates if candidates is None
                          else list(candidates))
        signature = (tuple(new_entries), tuple(new_candidates))
        if signature == self._rendered_signature:
            return
        self._entries = new_entries
        self._candidates = new_candidates
        self._rebuild()

    # -- row construction ---------------------------------------------------
    def _fixed_row(self, rank: int, title: str, note: str) -> QFrame:
        frame = QFrame()
        frame.setObjectName("card")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(18, 12, 18, 12)
        layout.setSpacing(14)
        badge = _label(str(rank), "rank")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(30, 30)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addWidget(_label(title, "cardTitle"))
        texts.addWidget(_label(note, "cardNote", wrap=True))
        layout.addWidget(badge)
        layout.addLayout(texts, 1)
        layout.addWidget(_label("固定顺序", "chip"))
        return frame

    def _backup_row(self, index: int, entry: BackupWifiEntry) -> QWidget:
        row = QWidget()
        row.setObjectName("priorityRow")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(12)
        handle = _label("⠿", "dragHandle")
        handle.setToolTip("拖动排序")
        handle.setCursor(Qt.CursorShape.SizeVerCursor)
        handle.setProperty("rowIndex", index)
        handle.installEventFilter(self)
        badge = _label(str(index + 3), "rank")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(30, 30)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        texts.addWidget(_label(entry.name, "cardTitle"))
        texts.addWidget(_label(
            f"{visible_text(entry)} · {last_success_text(entry)}",
            "cardNote", wrap=True))
        toggle = _button("已启用" if entry.enabled else "已停用",
                         "switchBtn")
        toggle.setCheckable(True)
        toggle.setChecked(entry.enabled)
        toggle.setToolTip("启用或停用这个备用网络")
        toggle.clicked.connect(
            lambda checked=False, n=entry.name:
            self.set_enabled(n, checked))
        test = _button("立即测试", "mini")
        test.clicked.connect(lambda _c=False, n=entry.name: self.test(n))
        remove = _button("移除", "mini")
        remove.setToolTip(REMOVE_HINT)
        remove.clicked.connect(
            lambda _c=False, n=entry.name: self.remove(n))
        layout.addWidget(handle)
        layout.addWidget(badge)
        layout.addLayout(texts, 1)
        layout.addWidget(toggle)
        layout.addWidget(test)
        layout.addWidget(remove)
        return row

    def _rebuild(self) -> None:
        self._drag_index = None
        self._list.clear()
        for index, entry in enumerate(self._entries):
            item = QListWidgetItem()
            row = self._backup_row(index, entry)
            item.setSizeHint(row.sizeHint())
            self._list.addItem(item)
            self._list.setItemWidget(item, row)
            if index == 0:
                self._row_height = max(40, item.sizeHint().height())
        self._list.setVisible(bool(self._entries))
        self._empty.setVisible(not self._entries)
        self._rendered_signature = (tuple(self._entries), tuple(self._candidates))

    # -- drag sorting -------------------------------------------------------
    def eventFilter(self, watched, event):  # noqa: N802 - Qt naming
        if watched.objectName() == "dragHandle":
            kind = event.type()
            if kind == QEvent.Type.MouseButtonPress:
                self._drag_index = watched.property("rowIndex")
                self._drag_start_y = event.globalPosition().y()
                return True
            if kind == QEvent.Type.MouseButtonRelease \
                    and self._drag_index is not None:
                offset = round(
                    (event.globalPosition().y() - self._drag_start_y)
                    / max(1, self._row_height))
                source, self._drag_index = self._drag_index, None
                if offset:
                    self.move_backup(source, source + offset)
                return True
        return super().eventFilter(watched, event)

    # -- edits: apply locally, emit save immediately -------------------------
    def _save(self, message: str) -> None:
        self._rebuild()
        self.command_requested.emit(
            "save_backup_wifi", config_from_entries(self._entries))
        self.show_toast(message)

    def show_toast(self, message: str) -> None:
        self._toast.setText(message)
        self._toast_timer.start(3200)

    def move_backup(self, source: int, target: int) -> None:
        moved = move_entry(self._entries, source, target)
        if [e.name for e in moved] == [e.name for e in self._entries]:
            return
        self._entries = moved
        self._save("备用网络顺序已保存。")

    def set_enabled(self, name: str, enabled: bool) -> None:
        self._entries = set_entry_enabled(self._entries, name, enabled)
        self._save(f"{name} 已{'启用' if enabled else '停用'}，已保存。")

    def remove(self, name: str) -> None:
        self._entries = remove_entry(self._entries, name)
        self._save(f"已移除 {name}。{REMOVE_HINT}")

    def add_names(self, names: Iterable[str]) -> None:
        before = len(self._entries)
        self._entries = add_entries(self._entries, names)
        added = len(self._entries) - before
        if added:
            self._save(f"已加入 {added} 个备用网络，已保存。{ADD_HINT}")

    def open_add_dialog(self) -> None:
        dialog = AddBackupDialog(
            self._candidates,
            [entry.name for entry in self._entries],
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.add_names(dialog.selected_names())

    def test(self, name: str) -> None:
        if self._confirm_test(name):
            self.command_requested.emit("test_saved_wifi", name)
            self.show_toast("测试结果将通过通知显示。")

    def _confirm_test_dialog(self, _name: str) -> bool:
        answer = QMessageBox.question(
            self, TEST_CONFIRM_TITLE, TEST_CONFIRM_TEXT)
        return answer == QMessageBox.StandardButton.Yes
