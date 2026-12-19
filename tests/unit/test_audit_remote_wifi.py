# -*- coding: utf-8 -*-
"""Audit regression tests for remote safety, UU watch, Wi-Fi bringup/radio, and boot."""
from __future__ import annotations

import io
import json
import logging
import subprocess
import zipfile
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import campus_boot as boot
import campus_remote as cr
import campus_remote_app as cra
import campus_route_safety as safety
import campus_uu_watch as watch
import campus_wifi_bringup as bringup
import campus_wifi_radio as radio
from campus_recovery_deadline import CampusDeadlineExpired, campus_deadline
from tests.fakes import FakeRemoteAppOps


class _Runner:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def run(self, name, script):
        self.calls.append(name)
        item = self.responses.get(name, (0, "", ""))
        if isinstance(item, Exception):
            raise item
        return item


# --- 1. [C3] campus_remote._read_command_result & build_windows_remote_ops ---
@pytest.mark.parametrize("fail_cmd", ["remote_processes", "remote_tcp", "remote_udp"])
def test_remote_probe_marks_error_on_nonzero_or_exception(fail_cmd):
    base = {
        "remote_processes": (0, '[{"Id":100,"ProcessName":"GameViewer"}]', ""),
        "remote_tcp": (0, "[]", ""),
        "remote_udp": (0, "[]", ""),
    }
    base[fail_cmd] = (1, "", "boom") if fail_cmd != "remote_udp" else OSError("dead")
    ops = cr.build_windows_remote_ops(_Runner(base))
    probe = ops.probe()
    assert fail_cmd in probe.error
    status = cr.RemoteSafetyGuard(ops=ops).poll(0.0)
    assert status.activity == cr.ACTIVITY_UNKNOWN
    assert status.sensitive is True


# --- 2. [H14] power_plan must not overwrite powercfg /a availability flags ---
def test_readiness_preserves_powercfg_a_availability():
    runner = _Runner({
        "remote_processes": (0, "[]", ""),
        "sleep_states": (0, "The following sleep states are available: Standby (S3)\nHibernate", ""),
        "power_plan": (0, "Subgroup GUID: xxx\n"
                          "Power Setting GUID: yyy (STANDBYIDLE)\n"
                          "Current AC Power Setting Index: 0x00000000\n"
                          "Current DC Power Setting Index: 0x00000000\n", ""),
        "winlogon": (0, '{"AutoAdminLogon":1,"DefaultUserName":"u"}', ""),
        "run_entries": (0, "[]", ""),
    })
    probe = cr.build_windows_remote_ops(runner).probe_readiness()
    assert probe.sleep_states["standby_available"] is True
    assert probe.sleep_states["hibernate_available"] is True
    assert probe.sleep_states["sleep_timeout_ac"] == 0
    assert probe.sleep_states["sleep_timeout_dc"] == 0


# --- 3. [M] loopback exclusion & MonitorWatchdog stale-alive limits ---
@pytest.mark.parametrize("addr", ["127.0.0.1", "127.0.0.1:5000", "::1", "[::1]:99",
                                  "::ffff:127.0.0.1", "0.0.0.0", "::"])
def test_observe_ignores_loopback_and_unspecified_ipc(addr):
    guard = cr.RemoteSafetyGuard()
    probe = cr.RemoteProbe(
        clients=[{"pid": 100, "process_name": "GameViewer"}],
        ports=[{"state": "Established", "remote_address": addr, "pid": 100}],
    )
    status = guard.observe(probe, now=0.0)
    assert status.activity == cr.ACTIVITY_IDLE
    assert status.sensitive is False
    assert status.established == 0


def test_watchdog_alive_stale_respects_max_restarts_and_pending_tx():
    wd = cr.MonitorWatchdog(heartbeat_timeout=90.0, max_restarts=1, restart_window=1800.0)
    d1 = wd.check(0.0, alive=True, heartbeat_age=120.0, pending_transaction=lambda: True)
    assert d1.action == "RESTART_MONITOR" and d1.recover_route is True
    wd.note_restart(1.0)
    d2 = wd.check(2.0, alive=True, heartbeat_age=120.0, pending_transaction=lambda: True)
    assert d2.action == "MANUAL_REQUIRED" and d2.restarts_in_window == 1


# --- 4. [H10] campus_remote_app error propagation & ledger protection ---
def test_remote_app_ops_propagates_rc_and_skips_ledger_consume():
    ops = cra.build_windows_remote_app_ops(_Runner({
        "app_processes": (1, "", "denied"),
        "app_service": (0, "", ""),
        "run_entries": (0, "[]", ""),
    }))
    status = cra.discover(ops)
    assert status.error and not status.user_processes
    assert cra.restart_user_app(ops).action == "failed"
    assert cra.restart_user_app(ops).ok is False
    ledger = cra.RecoveryRestartLedger()
    res = cra.restart_after_verified_recovery(
        ops, active_path="wifi", network_epoch=5,
        verification=NS(allows_recovery=True), enabled=True,
        recheck=lambda: True, ledger=ledger, sleep=lambda _: None,
    )
    assert res.ok is False and res.action == "failed"
    assert ledger.restarts == 0 and ledger.last_epoch is None


# --- 5. [H11] launch_command basename/path hardening ---
@pytest.mark.parametrize("bad_cmd", [
    r"C:\evil\uuyc-cli.exe",
    r"C:\Windows\System32\cmd.exe /c GameViewer.exe",
    r"\\server\share\GameViewer.exe",
    r"GameViewer.exe",
    r"C:\UU\notgameviewer.exe --auto-run",
])
def test_launch_command_rejects_untrusted_entries(bad_cmd):
    status = cra.RemoteAppStatus(run_entries=[{"command": bad_cmd}])
    assert cra.launch_command(status) == ""


def test_launch_command_require_exists(tmp_path):
    exe = tmp_path / "GameViewer.exe"
    status = cra.RemoteAppStatus(run_entries=[{"command": f'"{exe}" --auto-run'}])
    assert cra.launch_command(status, require_exists=False) == f'"{exe}" --auto-run'
    assert cra.launch_command(status, require_exists=True) == ""
    exe.write_bytes(b"ok")
    assert cra.launch_command(status, require_exists=True) == f'"{exe}" --auto-run'


# --- 6 & 7. [H12/H13] campus_uu_watch & campus_route_safety ---
def test_evidence_blank_lines_zero_established_and_uuyc(monkeypatch):
    tasks = '\n"GameViewer.exe","100"\n\n"uuyc-mux.exe","200"\n'
    table = "TCP 0.0.0.0:135 0.0.0.0:0 LISTENING 100\nUDP 0.0.0.0:5000 *:* 200"
    monkeypatch.setattr(watch, "_windows_output", lambda cmd, *a: tasks if cmd.startswith("task") else table)
    assert watch.evidence() == ({100}, 0, 0, 0, 1)
    table += "\nTCP 10.0.0.2:5555 198.51.100.2:443 ESTABLISHED 200"
    assert watch.evidence() == ({100}, 0, 0, 1, 1)


def test_safe_command_flags_and_launcher_fallback(monkeypatch):
    cases = [
        (r'"C:\UU\GameViewer.exe"', r'"C:\UU\GameViewer.exe" --auto-run'),
        (r'"C:\UU\GameViewerLauncher.exe"', r'"C:\UU\GameViewerLauncher.exe"'),
        (r'"C:\UU\GameViewer.exe" --minimized', r'"C:\UU\GameViewer.exe" --minimized'),
        (r'"C:\UU\GameViewer.exe" --evil', ""),
    ]
    for raw, expected in cases:
        monkeypatch.setattr(watch, "launch_command", lambda _s, r=raw: r)
        assert watch.safe_command(None) == expected


def test_wake_marks_only_after_launch_success_and_no_stale_warning(monkeypatch):
    now = [0]
    guard = cra.RestartGuard(0)
    ops = FakeRemoteAppOps(
        launch_results=False, launch_spawns=False,
        processes=[{"pid": 100, "process_name": "GameViewer"}],
        run_entries=[{"command": r'"C:\UU\GameViewer.exe" --auto-run'}],
    )
    notices = []
    app = NS(log=logging.getLogger(), notify=lambda *a: notices.append(a),
             _cancelled=lambda: False, _get_restart_guard=lambda: guard,
             get_config=lambda: {"remote_restart_enabled": True},
             _get_remote_app_ops=lambda: ops)
    monkeypatch.setattr(watch, "evidence", lambda: ({100}, 0, 1, 0, 0))
    wake = watch.Wake(lambda: now[0])
    wake.observe(False, app)
    now[0] = 60
    wake.observe(False, app)
    assert wake.attempt(app, lambda: True, sustained=True) is False
    assert guard.last_at is None and wake.sent is None
    assert len(notices) == 1
    notices.clear()
    # Succeeding launch sets sent=60; observe(None) + gap must not warn immediately.
    ops.launch_results = [True]
    assert wake.attempt(app, lambda: True, sustained=True) is True
    assert guard.last_at is not None and wake.sent == 60
    now[0] = 90
    wake.observe(None, app)
    now[0] = 200
    wake.observe(False, app)
    assert not notices


def test_quiet_probe_blocks_multi_tls_and_p2p_udp():
    probe = NS(
        error=None,
        clients=[{"pid": 2, "process_name": "GameViewer"}],
        ports=[
            {"pid": 2, "state": "Established", "remote_port": 443},
            {"pid": 2, "state": "Established", "remote_port": 443},
        ],
        udp_endpoints=[],
    )
    assert not safety.quiet_probe(probe, ({2}, 1, 0, 0, 0))
    probe.ports = [{"pid": 2, "state": "Established", "remote_port": 443}]
    probe.udp_endpoints = [{"pid": 2, "remote_address": "198.51.100.9", "remote_port": 5555}]
    assert not safety.quiet_probe(probe, ({2}, 1, 0, 0, 1))
    probe.udp_endpoints = [{"pid": 2}, {"pid": 2}]
    assert not safety.quiet_probe(probe, ({2}, 1, 0, 0, 1))


# --- 8. [H9] campus_wifi_bringup interface pinning & radio_on detail ---
def test_bringup_interface_pinning_and_autoconfig_wording():
    assert bringup.add_profile_command("SNNU") == ["netsh", "wlan", "add", "profile", "filename=SNNU.xml"]
    assert bringup.add_profile_command("SNNU", "WLAN")[-1] == "interface=WLAN"
    assert bringup.connect_command("SNNU") == ["netsh", "wlan", "connect", "name=SNNU"]
    assert bringup.connect_command("SNNU", "WLAN")[-1] == "interface=WLAN"
    p = bringup.plan(bringup.WifiAdapterState(name="WLAN", radio_on=False), has_profile=True)
    assert "不改变软件射频开关" in p.steps[0].detail


# --- 9. [M] campus_wifi_radio deadline expiry does not trigger cooldown ---
def test_radio_deadline_expiry_does_not_set_cooldown(monkeypatch):
    cfg = dict(auto_wifi_radio_enabled=True, lifeline_enabled=True)
    app = NS(get_config=lambda: cfg, log=Mock(), _cancelled=lambda: False)
    wifi = NS(name="WLAN", if_index=5, category="physical-wifi", virtual=False, guid="g")
    monkeypatch.setattr(radio, "airplane_off", lambda: True)
    monkeypatch.setattr(radio, "wlan", lambda _g: nullcontext((lambda: [(0, 2, 1)], Mock())))
    with campus_deadline(0.0, clock=lambda: 10.0):
        with pytest.raises(CampusDeadlineExpired):
            radio.ensure_radio(app, wifi, clock=lambda: 100.0, pause=lambda _: None)
    assert not hasattr(app, "_radio_retry_at")


# --- 10. [L] campus_boot streaming cap, exact RDN, and atomic replace ---
def _make_zip(data=b"exe"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Autologon64.exe", data)
    return buf.getvalue()


def test_prepare_autologon_exact_rdn_and_temp_cleanup(monkeypatch, tmp_path):
    monkeypatch.setattr(boot, "data_directory", lambda: tmp_path)
    zip_bytes = _make_zip(b"new-binary")

    class _Resp:
        status_code = 200
        headers = {}

        def iter_content(self, chunk_size=65536):
            yield zip_bytes

        def close(self):
            pass

    session = NS(get=lambda *a, **k: _Resp())
    target = tmp_path / "tools" / "Autologon64.exe"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old-trusted")

    def _fake_run(signer):
        return lambda *a, **k: NS(stdout=json.dumps(
            {"Status": "Valid", "Signer": signer}).encode("utf-8"))

    monkeypatch.setattr(subprocess, "run", _fake_run("CN=Evil, O=Microsoft Corporation Fake, C=US"))
    with pytest.raises(ValueError):
        boot.prepare_autologon(session)
    assert target.read_bytes() == b"old-trusted"
    assert list(target.parent.glob("*.tmp")) == []

    monkeypatch.setattr(subprocess, "run", _fake_run(
        "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, C=US"))
    out = boot.prepare_autologon(session)
    assert out == target and target.read_bytes() == b"new-binary"
    assert list(target.parent.glob("*.tmp")) == []


def test_prepare_autologon_rejects_oversized_stream(monkeypatch, tmp_path):
    monkeypatch.setattr(boot, "data_directory", lambda: tmp_path)

    class _HugeResp:
        status_code = 200
        headers = {}

        def iter_content(self, chunk_size=65536):
            yield b"x" * (boot.MAX_AUTOLOGON_BYTES + 1)

        def close(self):
            pass

    with pytest.raises(OSError):
        boot.prepare_autologon(NS(get=lambda *a, **k: _HugeResp()))
    assert not (tmp_path / "tools" / "Autologon64.exe").exists()
