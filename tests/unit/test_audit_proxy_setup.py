"""Offline unit tests for Agent 5 (proxy-setup) audit fixes."""
from __future__ import annotations

import copy
import json

import pytest
import yaml

from campus_auto_setup import AutomaticSetup, WindowsClientLifecycle
from campus_clash_health import probe_via_proxy
from campus_core import PROBE_EXACT, ProbeSpec
from campus_manual_proxy_guard import ManualProxyGuard
from campus_proxy_compat import (
    local_proxy_endpoint,
    merge_bypass,
    runtime_summary,
)
from tests.unit.test_v069_proxy_compat import fixture


# --- [C5] Per-target partial rollback ---

def test_apply_partial_rollback_on_concurrent_proxy_override_change(tmp_path):
    compat, root, reg = fixture(tmp_path)
    orig_verge = (root / "verge.yaml").read_bytes()
    orig_script = (root / "profiles" / "Script.js").read_bytes()
    concurrent = {"value": "external.example", "type": 1}
    reads = {"count": 0}
    real_read = compat.read_registry

    def racing_read():
        reads["count"] += 1
        if reads["count"] == 3:
            reg["ProxyOverride"] = copy.deepcopy(concurrent)
        return real_read()

    compat.read_registry = racing_read
    with pytest.raises(ValueError, match="并发变更"):
        compat.apply(root)

    # Both written files are rolled back; external ProxyOverride change survives.
    assert (root / "verge.yaml").read_bytes() == orig_verge
    assert (root / "profiles" / "Script.js").read_bytes() == orig_script
    assert reg["ProxyOverride"] == concurrent

    backups = list((compat.directory / "proxy-backups").glob("*.json"))
    assert len(backups) == 1
    journal = json.loads(backups[0].read_text(encoding="utf-8"))
    assert journal["status"] == "partial-rollback"
    assert [entry["target"] for entry in journal["skipped"]] == ["ProxyOverride"]
    assert compat.pending_backup() is None


def test_restore_partial_rollback_keeps_edited_file_and_restores_others(tmp_path):
    compat, root, reg = fixture(tmp_path)
    orig_verge = (root / "verge.yaml").read_bytes()
    orig_reg = copy.deepcopy(reg)
    backup = compat.apply(root)
    script_path = root / "profiles" / "Script.js"
    script_path.write_text("// later user edit", encoding="utf-8")

    with pytest.raises(ValueError, match="变更"):
        compat.restore(backup)

    assert script_path.read_text(encoding="utf-8") == "// later user edit"
    assert (root / "verge.yaml").read_bytes() == orig_verge
    assert reg == orig_reg
    journal = json.loads(backup.read_text(encoding="utf-8"))
    assert journal["status"] == "partial-rollback"
    assert any("Script.js" in entry["target"] for entry in journal["skipped"])
    assert compat.pending_backup() is None


def test_restore_missing_file_still_rolls_back_registry_and_other_file(tmp_path):
    compat, root, reg = fixture(tmp_path)
    orig_verge = (root / "verge.yaml").read_bytes()
    orig_reg = copy.deepcopy(reg)
    backup = compat.apply(root)
    (root / "profiles" / "Script.js").unlink()

    with pytest.raises(ValueError, match="变更"):
        compat.restore(backup)

    assert (root / "verge.yaml").read_bytes() == orig_verge
    assert reg == orig_reg
    journal = json.loads(backup.read_text(encoding="utf-8"))
    assert journal["status"] == "partial-rollback"
    assert any(entry["reason"] == "unreadable_or_missing" for entry in journal["skipped"])


# --- [M] Corrupt backup JSON resilience ---

def test_corrupt_backup_does_not_brick_compat_or_auto_setup(tmp_path):
    compat, root, _ = fixture(tmp_path)
    valid = compat.apply(root)
    corrupt_dir = compat.directory / "proxy-backups"
    bad_json = corrupt_dir / "000-corrupt.json"
    bad_shape = corrupt_dir / "001-array.json"
    bad_json.write_text("{truncated", encoding="utf-8")
    bad_shape.write_text("[]", encoding="utf-8")

    assert compat.corrupt_backups() == [bad_json, bad_shape]
    assert compat.pending_backup() is None
    assert compat.latest_backup() == valid
    report = compat.inspect([root])
    assert "000-corrupt.json" in report and "001-array.json" in report

    with pytest.raises(ValueError, match="损坏"):
        compat.restore(bad_json)

    # New apply and AutomaticSetup both proceed without crashing.
    second = compat.apply(root)
    assert second.is_file()

    class NoLifecycle:
        def pause(self):
            pytest.fail("pause must not be called")

        def resume(self, token):
            pass

    setup = AutomaticSetup(compat, lambda: [root], NoLifecycle(), allow_client_restart=False)
    assert setup.run().ready is True


def test_auto_setup_handles_corrupt_pending_journal_safely(tmp_path):
    compat, root, _ = fixture(tmp_path)
    pending = compat.directory / "proxy-backups" / "pending.json"
    pending.parent.mkdir(parents=True, exist_ok=True)
    pending.write_text("{broken", encoding="utf-8")
    compat.pending_backup = lambda: pending

    class NoLifecycle:
        def pause(self):
            pytest.fail("pause must not be called")

        def resume(self, token):
            pass

    setup = AutomaticSetup(compat, lambda: [root], NoLifecycle(), allow_client_restart=True)
    result = setup.run()
    assert not result.ready
    assert "损坏" in result.message


# --- [L] campus_proxy_compat edge cases ---

def test_merge_bypass_deduplicates_case_insensitively_preserving_order():
    raw = "LocalHost;foo.example;localhost;127.*;FOO.EXAMPLE;NET.SNNU.EDU.CN;net.snnu.edu.cn"
    assert merge_bypass(raw) == "LocalHost;foo.example;127.*;NET.SNNU.EDU.CN;202.117.144.205"


def test_verge_bypass_handles_none_list_and_deduplicates(tmp_path):
    compat, root, reg = fixture(tmp_path)
    reg["ProxyOverride"] = {"value": "localhost;LOCALHOST;custom.local", "type": 1}

    (root / "verge.yaml").write_text("use_default_bypass: true\nsystem_proxy_bypass: null\n", encoding="utf-8")
    compat.apply(root)
    bypass = yaml.safe_load((root / "verge.yaml").read_text(encoding="utf-8"))["system_proxy_bypass"]
    parts = [p.lower() for p in bypass.split(";")]
    assert len(parts) == len(set(parts))
    assert "custom.local" in parts and "202.117.144.205" in parts

    (root / "verge.yaml").write_text(
        "use_default_bypass: false\nsystem_proxy_bypass:\n- foo.local\n- FOO.LOCAL\n",
        encoding="utf-8",
    )
    compat.apply(root)
    bypass2 = yaml.safe_load((root / "verge.yaml").read_text(encoding="utf-8"))["system_proxy_bypass"]
    assert bypass2 == "foo.local;202.117.144.205;net.snnu.edu.cn"

    (root / "verge.yaml").write_text("use_default_bypass: false\nsystem_proxy_bypass: 123\n", encoding="utf-8")
    with pytest.raises(ValueError, match="system_proxy_bypass"):
        compat.apply(root)


def test_local_proxy_endpoint_case_insensitive_and_conflict_safe():
    base = {"ProxyEnable": {"value": 1}}
    assert local_proxy_endpoint({**base, "ProxyServer": {"value": "HTTP=127.0.0.1:8118;HTTPS=127.0.0.1:8118"}}) == "127.0.0.1:8118"
    assert local_proxy_endpoint({**base, "ProxyServer": {"value": "HTTP=127.0.0.1:8118;http=127.0.0.1:9999"}}) is None


def test_runtime_summary_checks_exit_code_before_json_parse(monkeypatch):
    from tools import netdiag

    class FailingRunner:
        def __init__(self, **kwargs):
            pass

        def run(self, name, script):
            return 1, "not valid json", "stderr"

    monkeypatch.setattr(netdiag, "PowerShellRunner", FailingRunner)
    assert "无法确认网卡运行状态" in runtime_summary()


# --- [H8] AutomaticSetup TOCTOU and client process matching ---

def test_auto_setup_never_calls_pause_when_restart_disallowed(tmp_path):
    compat, root, _ = fixture(tmp_path)
    calls = []
    lifecycle = type(
        "L",
        (),
        {
            "pause": lambda self: calls.append("pause") or ["x"],
            "resume": lambda self, token: calls.append(("resume", token)),
        },
    )()

    # Simulate client starting between AutomaticSetup's check and compat.apply().
    checks = {"count": 0}

    def racing_client_running():
        checks["count"] += 1
        return checks["count"] >= 2

    compat.client_running = racing_client_running
    setup = AutomaticSetup(compat, lambda: [root], lifecycle, allow_client_restart=False)
    # 2026-12-27 ruling: persistent-only write while running is allowed
    # (backup + atomic); the client is still never paused/stopped.
    result = setup.run()
    assert result.ready
    assert compat.persistent_ready(root)
    assert "pause" not in calls


def test_auto_setup_skips_pause_when_client_stopped_and_restart_disallowed(tmp_path):
    compat, root, _ = fixture(tmp_path)
    calls = []
    lifecycle = type(
        "L",
        (),
        {
            "pause": lambda self: calls.append("pause") or ["x"],
            "resume": lambda self, token: calls.append(("resume", token)),
        },
    )()
    setup = AutomaticSetup(compat, lambda: [root], lifecycle, allow_client_restart=False)
    assert setup.run().ready is True
    assert "pause" not in calls


def test_windows_lifecycle_matches_all_verge_executable_names(tmp_path, monkeypatch):
    from tools import netdiag

    exes = []
    for name in ("Clash Verge.exe", "verge.exe", "clash-verge.exe", "clash-verge-rev.exe"):
        exe = tmp_path / name
        exe.write_bytes(b"fixture")
        exes.append(exe)
    payload = json.dumps([{"ProcessId": i + 10, "ExecutablePath": str(p)} for i, p in enumerate(exes)])
    seen_scripts = []

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run(self, name, script):
            seen_scripts.append(script)
            return 0, payload, ""

    monkeypatch.setattr(netdiag, "PowerShellRunner", Runner)
    found = WindowsClientLifecycle._clients()
    assert [Path_name for _, Path_name in found] == [str(p) for p in exes]
    assert "clash verge.exe" in seen_scripts[0].lower()
    assert "verge.exe" in seen_scripts[0].lower()


# --- [M] ManualProxyGuard ---

def _manual_guard(tmp_path, *, app_online):
    windows = {
        "ProxyEnable": {"value": 1, "type": 4},
        "ProxyServer": {"value": "127.0.0.1:7897", "type": 1},
    }
    changes = []
    logs = []
    journal = tmp_path / "manual-proxy.json"

    def toggle(enabled):
        changes.append(enabled)
        windows["ProxyEnable"] = {"value": enabled, "type": 4}

    guard = ManualProxyGuard(
        journal,
        lambda: dict(windows),
        toggle,
        lambda _endpoint: False,
        app_online,
        logs.append,
    )
    return guard, journal, windows, changes, logs


def test_manual_proxy_guard_clear_unlinks_journal(tmp_path):
    guard, journal, windows, changes, _ = _manual_guard(tmp_path, app_online=lambda: True)
    assert [guard.tick(allowed=True) for _ in range(3)] == [
        "unavailable",
        "unavailable",
        "temporarily_disabled",
    ]
    assert journal.is_file()
    windows["ProxyServer"] = {"value": "127.0.0.1:9999", "type": 1}
    assert guard.tick(allowed=True) == "settings_changed"
    assert not journal.exists()
    assert changes == [0]


def test_manual_proxy_guard_rolls_back_when_application_online_raises(tmp_path):
    def boom():
        raise RuntimeError("probe crashed")

    guard, journal, windows, changes, logs = _manual_guard(tmp_path, app_online=boom)
    assert [guard.tick(allowed=True) for _ in range(3)] == ["unavailable", "unavailable", "unavailable"]
    assert changes == [0, 1]
    assert windows["ProxyEnable"]["value"] == 1
    assert not journal.exists()
    assert any("RuntimeError" in line for line in logs)


@pytest.mark.parametrize(
    "content",
    [
        "{truncated json",
        "[]",
        json.dumps({"before": {"ProxyServer": {"value": "127.0.0.1:7897", "type": 1}}}),
        json.dumps({"before": {"ProxyEnable": 1}}),
    ],
)
def test_manual_proxy_guard_recovers_from_corrupt_or_incomplete_journal(tmp_path, content):
    guard, journal, _, _, logs = _manual_guard(tmp_path, app_online=lambda: True)
    journal.write_text(content, encoding="utf-8")
    assert guard.tick(allowed=True) == "journal_corrupt"
    assert not journal.exists()
    assert logs
    # Subsequent tick proceeds normally rather than sticking forever.
    assert guard.tick(allowed=True) == "unavailable"


# --- [L] probe_via_proxy closes response ---

def test_probe_via_proxy_closes_response_on_success_failure_and_read_error():
    closed = []

    class TrackingResponse:
        def __init__(self, status_code, text, *, fail_text=False):
            self.status_code = status_code
            self._text = text
            self._fail_text = fail_text
            self.history = []

        @property
        def text(self):
            if self._fail_text:
                raise RuntimeError("body read error")
            return self._text

        def close(self):
            closed.append(self.status_code)

    class StubSession:
        def __init__(self, responses):
            self._responses = iter(responses)

        def get(self, url, **kwargs):
            return next(self._responses)

    spec = ProbeSpec("http://detectportal.firefox.com/success.txt", "success", PROBE_EXACT)
    assert probe_via_proxy(StubSession([TrackingResponse(200, "success")]), [spec]).proxy_ok is True
    assert closed == [200]

    assert probe_via_proxy(StubSession([TrackingResponse(500, "err")]), [spec]).proxy_error == "http_status"
    assert closed == [200, 500]

    with pytest.raises(RuntimeError, match="body read error"):
        probe_via_proxy(StubSession([TrackingResponse(200, "", fail_text=True)]), [spec])
    assert closed == [200, 500, 200]
