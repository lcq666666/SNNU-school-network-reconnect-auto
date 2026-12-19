"""Focused offline regression tests for Agent 6 (UI, updater, installer, CI)."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

import campus_update
import campus_update_install as update_install
from campus_qt_controller import QtController, QtDeps
from campus_qt_priority import BackupWifiEntry, PriorityPage
from campus_qt_settings import SPEC_BY_KEY, SettingsPage
from campus_qt_ui import CampusMainWindow
from campus_ui_state import UiState


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _fake_app():
    return SimpleNamespace(
        config={"failover_mode": "MONITOR", "update_check_enabled": True},
        state={"last_ok": "—"},
        stop_event=SimpleNamespace(is_set=lambda: False),
        _standby_detail="备用无线：已认证",
        _update_info=None,
        notifications=[],
        calls=[],
        get_config=lambda: {"failover_mode": "MONITOR", "update_check_enabled": True},
        ui_state=lambda: UiState(active_path="ethernet"),
        worker_status=lambda: {"label": "监测中"},
        _status_text=lambda: "状态：在线",
        _update_status_text=lambda: "更新状态",
        _dashboard_timeline_lines=lambda limit=8: [],
        _drain_ui_actions=lambda: None,
        on_check_update_now=lambda: None,
        on_restart_uu_remote=lambda: None,
        on_detect_now=lambda: None,
        on_verify_now=lambda _role: None,
        on_open_log=lambda: None,
        on_reconnect=lambda: None,
        on_toggle_pause=lambda: None,
    )


def _fake_deps(version="0.13.5"):
    return QtDeps(
        save_config=lambda _cfg: True,
        get_autostart=lambda: False,
        set_autostart=lambda _val: True,
        autostart_foreign=lambda: None,
        load_credentials=lambda: SimpleNamespace(ok=False, username="", error_code=None, detail=""),
        save_credentials=lambda _u, _p: SimpleNamespace(ok=True, detail=""),
        clear_credentials=lambda: SimpleNamespace(ok=True, detail=""),
        saved_wifi=lambda: [],
        visible_wifi=lambda: set(),
        proxy_inspect=lambda: ("", "", ""),
        proxy_repair_bypass=lambda: "",
        proxy_restore=lambda: "",
        proxy_export=lambda _d: "",
        version=version,
    )


def test_overview_update_banner_visibility_and_download_delegation(qapp):
    app = _fake_app()
    app.notify = lambda title, body: app.notifications.append((title, body))
    app.get_config = lambda: dict(app.config)
    deps = _fake_deps("0.13.5")
    controller = QtController(app, deps)
    win = CampusMainWindow(config={}, backup_entries=(), saved_wifi_candidates=(), guard_events=())
    try:
        controller.attach(win)
        assert win._update_banner.isHidden() is True
        assert win.settings_page.download_update_button.isHidden() is True

        # Missing _on_update_download falls back safely.
        assert controller.download_update() is False
        assert app.notifications and "下载更新" in app.notifications[-1][0]

        # Update available reveals both overview banner and settings trigger.
        app._update_info = campus_update.UpdateInfo("v0.14.0", "0.14.0", "https://example.invalid")
        controller.refresh()
        assert win._update_banner.isHidden() is False
        assert "v0.14.0" in win._update_banner_label.text()
        assert win.settings_page.download_update_button.isHidden() is False

        # Clicking overview button routes through controller.download_update().
        app._on_update_download = lambda: app.calls.append("download")
        win._update_banner_button.click()
        win.settings_page.download_update_button.click()
        assert app.calls == ["download", "download"]

        # Explicit update_available=False hides both surfaces.
        win.apply_snapshot(config={"update_available": False, "update_info": "v0.14.0"})
        assert win._update_banner.isHidden() is True
        assert win.settings_page.download_update_button.isHidden() is True
    finally:
        win.force_close()


def test_overview_banner_accepts_state_update_fields(qapp):
    @dataclass(frozen=True)
    class UpdateState(UiState):
        update_available: bool = True
        update_info: str = "v0.15.0"

    win = CampusMainWindow(config={}, backup_entries=(), saved_wifi_candidates=(), guard_events=())
    try:
        win.apply_snapshot(state=UpdateState())
        assert win._update_banner.isHidden() is False
        assert "v0.15.0" in win._update_banner_label.text()
    finally:
        win.force_close()


def test_standby_detail_only_overwrites_wifi_card_on_ethernet(qapp):
    win = CampusMainWindow(config={}, backup_entries=(), saved_wifi_candidates=(), guard_events=())
    try:
        win.apply_snapshot(state=UiState(active_path="ethernet"), config={"_standby_detail": "备用详情"})
        assert win._card_widgets["wifi"][1].text() == "备用详情"

        win.apply_snapshot(state=UiState(active_path="wifi"), config={"_standby_detail": "不应覆盖"})
        assert win._card_widgets["wifi"][1].text() != "不应覆盖"

        win.apply_snapshot(state=UiState(active_path=None), config={"_standby_detail": "不应覆盖2"})
        assert win._card_widgets["wifi"][1].text() != "不应覆盖2"
    finally:
        win.force_close()


def test_priority_set_snapshot_caches_signature_and_resets_drag(qapp, monkeypatch):
    entries = [BackupWifiEntry("热点A", enabled=True, visible=True)]
    candidates = ["热点A", "热点B"]
    page = PriorityPage(entries, candidates)
    try:
        rebuilds = []
        orig = page._rebuild

        def tracked():
            rebuilds.append(1)
            orig()

        monkeypatch.setattr(page, "_rebuild", tracked)
        page._drag_index = 0
        page.set_snapshot(list(entries), list(candidates))
        assert rebuilds == []
        assert page._drag_index == 0

        page.set_snapshot(entries, ["热点A", "热点C"])
        assert len(rebuilds) == 1
        assert page._drag_index is None

        page._drag_index = 0
        page.set_snapshot([BackupWifiEntry("热点A", enabled=False, visible=True)], None)
        assert len(rebuilds) == 2
        assert page._drag_index is None
    finally:
        page.close()


def test_settings_snapshot_defaults_and_decline_restores_previous_mode(qapp, monkeypatch):
    assert (
        SPEC_BY_KEY["snapshot_max_age"].default,
        SPEC_BY_KEY["snapshot_timeout"].default,
        SPEC_BY_KEY["snapshot_interval"].default,
    ) == (30, 45, 3)
    assert SPEC_BY_KEY["snapshot_max_age"].maximum == 30
    assert SPEC_BY_KEY["snapshot_interval"].maximum == 30

    page = SettingsPage({"failover_mode": "LOCKED", "auto_switch_authorized": False})
    try:
        combo = page._controls["failover_mode"]
        assert combo.currentData() == "locked"
        monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
        info_calls = []
        monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: info_calls.append(a))

        auto_idx = next(i for i in range(combo.count()) if combo.itemData(i) == "auto")
        combo.setCurrentIndex(auto_idx)
        assert combo.currentData() == "locked"
        assert info_calls and "手动锁定" in info_calls[-1][2]
    finally:
        page.close()


def test_campus_update_fallback_closes_response_and_download_hardening(tmp_path):
    closed = []

    class FakeResp:
        def __init__(self, status_code=200, text="", headers=None, chunks=()):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {}
            self._chunks = chunks

        def json(self):
            raise ValueError("bad json")

        def iter_content(self, chunk_size):
            yield from self._chunks

        def close(self):
            closed.append(True)

    class FallbackSession:
        def get(self, url, **kwargs):
            if "api.github.com" in url:
                return FakeResp(status_code=403)
            return FakeResp(status_code=200)

    info, _reason = campus_update.check_latest(FallbackSession(), repo="owner/repo")
    assert info is None
    assert closed == [True]

    payload = b"MZ" + b"payload-bytes" * 4
    digest = hashlib.sha256(payload).hexdigest()
    seen_urls = []

    class DownloadSession:
        def get(self, url, **kwargs):
            seen_urls.append(url)
            if url.endswith(".sha256"):
                return FakeResp(text=f"{digest}  CampusReconnect.exe\nsize={len(payload)}\n")
            return FakeResp(headers={"Content-Length": "not-a-number"}, chunks=[payload])

    target = campus_update.download_update(
        DownloadSession(),
        campus_update.UpdateInfo("v1.2.3", "1.2.3", "https://example.invalid"),
        tmp_path,
        repo="custom/mirror",
    )
    assert all("https://github.com/custom/mirror/releases/download/v1.2.3/" in u for u in seen_urls)
    assert target.read_bytes() == payload
    sidecar = target.with_name(target.name + ".sha256")
    assert sidecar.is_file()
    assert sidecar.read_text(encoding="utf-8").startswith(digest)
    assert not list(tmp_path.glob("*.download"))


def test_campus_update_download_cleans_unique_temp_on_failure(tmp_path):
    class BadResp:
        status_code = 200
        headers = {"Content-Length": "bad"}
        text = "0" * 64 + "  CampusReconnect.exe\n"

        def iter_content(self, chunk_size):
            yield b"MZ" + b"12345"

        def close(self):
            pass

    class BadSession:
        def get(self, _url, **kwargs):
            return BadResp()

    with pytest.raises(ValueError, match="SHA256"):
        campus_update.download_update(
            BadSession(),
            campus_update.UpdateInfo("v2.0.0", "2.0.0", "https://example.invalid"),
            tmp_path,
        )
    assert list(tmp_path.iterdir()) == []


def test_launch_installer_and_setup_verify_sha256_before_exec(tmp_path, monkeypatch):
    staged = tmp_path / "CampusReconnect.exe"
    payload = b"MZ" + b"good-binary"
    staged.write_bytes(payload)
    good_hash = hashlib.sha256(payload).hexdigest()
    bad_hash = "f" * 64
    calls = []

    monkeypatch.setattr(
        update_install, "preflight_staged_executable",
        lambda _s, _d: calls.append("preflight"),
    )
    monkeypatch.setattr(
        update_install.subprocess, "Popen",
        lambda cmd, **kw: calls.append(("popen", cmd)),
    )

    with pytest.raises(ValueError, match="SHA256"):
        update_install.launch_installer(
            staged, tmp_path / "target.exe", "v0.14.0", tmp_path / "work",
            expected_sha256=bad_hash,
        )
    assert calls == []

    # Sidecar mismatch also blocks preflight.
    sidecar = staged.with_name(staged.name + ".sha256")
    sidecar.write_text(f"{bad_hash}  CampusReconnect.exe\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA256"):
        update_install.launch_installer(
            staged, tmp_path / "target.exe", "v0.14.0", tmp_path / "work",
        )
    assert calls == []

    # Valid sidecar allows launch and writes verified sha256 into install.json.
    sidecar.write_text(f"{good_hash}  CampusReconnect.exe\nsize={len(payload)}\n", encoding="utf-8")
    update_install.launch_installer(
        staged, tmp_path / "target.exe", "v0.14.0", tmp_path / "work",
    )
    assert calls[0] == "preflight"
    assert calls[1][0] == "popen"
    manifest = json.loads((tmp_path / "work" / "install.json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == good_hash

    # launch_setup rejects mismatch before Popen and succeeds on valid expected_sha256.
    calls.clear()
    setup = tmp_path / "CampusReconnectSetup.exe"
    setup.write_bytes(payload)
    with pytest.raises(ValueError, match="SHA256"):
        update_install.launch_setup(setup, expected_sha256=bad_hash)
    assert calls == []
    update_install.launch_setup(setup, expected_sha256=good_hash)
    assert calls[0][0] == "popen"

    # Rollback verification present in UPDATE_SCRIPT.
    assert "$backupSha256 = Get-FileSha256 $target" in update_install.UPDATE_SCRIPT
    assert "Restored executable SHA256 mismatch" in update_install.UPDATE_SCRIPT


def test_installer_and_stop_script_hardening(project_root):
    iss = (project_root / "installer" / "CampusReconnect.iss").read_text(encoding="utf-8")
    assert "ArchitecturesInstallIn64BitMode=x64compatible" in iss
    assert 'ValueData: """{app}\\{#MyAppExeName}"" --background";' in iss
    assert "InitializeUninstall" in iss
    assert "Stop-CampusReconnect.ps1" in iss
    assert "/Delete /TN CampusReconnect.Guard /F" in iss
    assert "UninstallDelete" not in iss

    ps1 = (project_root / "installer" / "Stop-CampusReconnect.ps1").read_text(encoding="utf-8")
    assert "[IO.Path]::GetFullPath($_.ExecutablePath).Equals($Target, [StringComparison]::OrdinalIgnoreCase)" in ps1
    assert "Cannot inspect CampusReconnect.exe process path" in ps1


def test_build_release_require_installer_and_manifest_order(project_root, monkeypatch):
    from tools import build_release

    monkeypatch.setattr("tools.build_installer.build", lambda _v: None)
    assert build_release.build_installer(require_installer=False) == 0
    assert build_release.build_installer(require_installer=True) == 1

    src = (project_root / "tools" / "build_release.py").read_text(encoding="utf-8")
    assert "--require-installer" in src
    assert src.index("stage_install_manifest(manifest)") < src.index("check_packaged_startup(ONEDIR_EXE)")


def test_workflows_hardening(project_root):
    release = (project_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "--clobber" not in release
    assert "--require-installer" in release
    assert r"v[0-9]+\.[0-9]+\.[0-9]+" in release
    assert "campus_core" in release
    assert 'ref_type != "tag"' in release

    ci = (project_root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "choco install innosetup" in ci
    assert "dist/CampusReconnectSetup.exe.sha256" in ci
