"""Offline regression tests for the v0.13.6 Windows/route audit fixes."""
from __future__ import annotations

import inspect
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import campus_metric_tasks as tasks
import campus_network as network
import campus_route_guard as rg
import campus_task_guard as task_guard
import campus_windows as cw
import campus_windows_guard as win_guard
from tests.fakes import FakeProbeEngine, FakeRouteOps

SCHEME_A = "381b4222-f694-41f0-9685-ff5bb260df2e"
SCHEME_B = "a1841308-3541-4fab-bc81-f71556f20b4a"
SCHEME_C = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"

REAL_ZH_POWERCFG = """\
电源方案 GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (平衡)
  GUID 别名: SCHEME_BALANCED
  子组 GUID: 238c9fa8-0aad-41ed-83f4-97be242c8f20  (睡眠)
    GUID 别名: SUB_SLEEP
    电源设置 GUID: 29f6c1db-86da-48c5-9fdb-f2b67b1f44da  (在此时间后睡眠)
      GUID 别名: STANDBYIDLE
      最小可能的设置: 0x00000000
      最大可能的设置: 0xffffffff
      可能的设置增量: 0x00000001
      可能的设置单位: 秒
      备注: ac dc backup 0x00000099
    当前交流电源设置索引: 0x0000012c
    当前直流电源设置索引: 0x000000b4

    电源设置 GUID: 94ac6d29-73ce-41a6-809f-6363ba21b47e  (允许混合睡眠)
      GUID 别名: HYBRIDSLEEP
      可能的设置索引: 000
      可能的设置友好名称: 关闭
      可能的设置索引: 001
      可能的设置友好名称: 开启
    当前交流电源设置索引: 0x00000001
    当前直流电源设置索引: 0x00000001

    电源设置 GUID: 9d7815a6-7ee4-497e-8888-515a05f02364  (在此时间后休眠)
      GUID 别名: HIBERNATEIDLE
      最小可能的设置: 0x00000000
      最大可能的设置: 0xffffffff
      可能的设置增量: 0x00000001
      可能的设置单位: 秒
    当前交流电源设置索引: 0x00000708
    当前直流电源设置索引: 0x00000384

    电源设置 GUID: bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d  (允许使用唤醒定时器)
      GUID 别名: RTCWAKE
    当前交流电源设置索引: 0x00000001
    当前直流电源设置索引: 0x00000000
"""

EN_POWERCFG = """\
Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)
  Subgroup GUID: 238c9fa8-0aad-41ed-83f4-97be242c8f20  (Sleep)
    Power Setting GUID: 29f6c1db-86da-48c5-9fdb-f2b67b1f44da  (Sleep after)
      GUID Alias: STANDBYIDLE
      Minimum Possible Setting: 0x00000000
      Maximum Possible Setting: 0xffffffff
      Possible Setting Increment: 0x00000001
      Current AC Power Setting Index: 0x00000258
      Current DC Power Setting Index: 0x0000012c

    Power Setting GUID: 94ac6d29-73ce-41a6-809f-6363ba21b47e  (Allow hybrid sleep)
      GUID Alias: HYBRIDSLEEP
      Current AC Power Setting Index: 0x00000001
      Current DC Power Setting Index: 0x00000001

    Power Setting GUID: 9d7815a6-7ee4-497e-8888-515a05f02364  (Hibernate after)
      GUID Alias: HIBERNATEIDLE
      Minimum Possible Setting: 0x00000000
      Maximum Possible Setting: 0xffffffff
      Current AC Power Setting Index: 0x000004b0
      Current DC Power Setting Index: 0x00000258
"""


def _res(code=0, stdout=""):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


# --------------------------------------------------------------------------- #
# C2: campus_windows_guard
# --------------------------------------------------------------------------- #
def test_read_power_values_real_zh_and_en_ignore_hybrid_sleep_and_limits():
    zh = win_guard._read_power_values(lambda args: _res(stdout=REAL_ZH_POWERCFG), SCHEME_A)
    assert zh == {
        "standby_ac": 300, "standby_dc": 180,
        "hibernate_ac": 1800, "hibernate_dc": 900,
    }
    en = win_guard._read_power_values(lambda args: _res(stdout=EN_POWERCFG), SCHEME_A)
    assert en == {
        "standby_ac": 600, "standby_dc": 300,
        "hibernate_ac": 1200, "hibernate_dc": 600,
    }


def test_read_power_values_duplicate_partial_section_fails_closed():
    partial_dup = REAL_ZH_POWERCFG + """
    电源设置 GUID: 29f6c1db-86da-48c5-9fdb-f2b67b1f44da  (在此时间后睡眠)
      GUID 别名: STANDBYIDLE
    当前交流电源设置索引: 0x0000000a
"""
    assert win_guard._read_power_values(lambda args: _res(stdout=partial_dup), SCHEME_A) is None


def test_read_power_values_hybridsleep_only_returns_none():
    only_hybrid = """\
    电源设置 GUID: 94ac6d29-73ce-41a6-809f-6363ba21b47e  (允许混合睡眠)
      GUID 别名: HYBRIDSLEEP
    当前交流电源设置索引: 0x00000001
    当前直流电源设置索引: 0x00000001
"""
    assert win_guard._read_power_values(lambda args: _res(stdout=only_hybrid), SCHEME_A) is None


def test_default_run_decodes_gbk_utf8_and_invalid_bytes(monkeypatch):
    def fake_gbk(*args, **kwargs):
        assert "text" not in kwargs
        return subprocess.CompletedProcess(args[0], 0, "电源方案".encode("gbk"), b"")

    monkeypatch.setattr(win_guard.subprocess, "run", fake_gbk)
    assert win_guard._default_run(["powercfg.exe"]).stdout == "电源方案"

    def fake_bad(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, b"\xff\xfe\xfd", b"")

    monkeypatch.setattr(win_guard.subprocess, "run", fake_bad)
    out = win_guard._default_run(["powercfg.exe"]).stdout
    assert isinstance(out, str) and out


def test_restore_power_preserves_third_active_plan(monkeypatch, tmp_path):
    monkeypatch.setattr(win_guard.os, "name", "nt")
    backup = tmp_path / "power.json"
    vals_a = {"standby_ac": 30, "standby_dc": 15, "hibernate_ac": 60, "hibernate_dc": 30}
    vals_b = {"standby_ac": 45, "standby_dc": 20, "hibernate_ac": 90, "hibernate_dc": 45}
    backup.write_text(json.dumps({
        "version": 2,
        "active_scheme": SCHEME_A,
        "plans": {SCHEME_A: vals_a, SCHEME_B: vals_b},
    }), encoding="utf-8")
    calls = []

    def run(args):
        calls.append(args)
        if args[1] == "/getactivescheme":
            return _res(stdout=f"Power Scheme GUID: {SCHEME_C}")
        return _res()

    assert win_guard.restore_power(backup_path=backup, run=run) is True
    assert not backup.exists()
    restored_schemes = {c[2] for c in calls if c[1] in ("/setacvalueindex", "/setdcvalueindex")}
    assert restored_schemes == {SCHEME_A, SCHEME_B}
    assert not any(c[1] == "/setactive" for c in calls)


def test_restore_power_falls_back_to_saved_active_when_query_unavailable(monkeypatch, tmp_path):
    monkeypatch.setattr(win_guard.os, "name", "nt")
    backup = tmp_path / "power.json"
    vals_a = {"standby_ac": 30, "standby_dc": 15, "hibernate_ac": 60, "hibernate_dc": 30}
    backup.write_text(json.dumps({
        "version": 2, "active_scheme": SCHEME_A, "plans": {SCHEME_A: vals_a},
    }), encoding="utf-8")
    calls = []

    def run(args):
        calls.append(args)
        if args[1] == "/getactivescheme":
            return _res(code=1, stdout="")
        return _res()

    assert win_guard.restore_power(backup_path=backup, run=run) is True
    assert ["powercfg.exe", "/setactive", SCHEME_A] in calls


def test_configure_power_aborts_if_active_scheme_switches_before_write(monkeypatch, tmp_path):
    monkeypatch.setattr(win_guard.os, "name", "nt")
    backup = tmp_path / "power.json"
    calls = []
    actives = iter([SCHEME_A, SCHEME_B])

    def run(args):
        calls.append(args)
        if args[1] == "/getactivescheme":
            return _res(stdout=f"Power Scheme GUID: {next(actives)}")
        if args[1] == "/query":
            return _res(stdout=REAL_ZH_POWERCFG)
        return _res()

    result = win_guard.configure_power(backup_path=backup, run=run)
    assert not result.power and not result.changed
    assert not any(c[1] in ("/change", "/setactive") for c in calls)
    assert not backup.exists()


# --------------------------------------------------------------------------- #
# C4 & ipconfig exact adapter matching: campus_windows
# --------------------------------------------------------------------------- #
def test_disconnected_states_includes_yiduankailianjie():
    assert "已断开连接" in cw.DISCONNECTED_STATES
    text = (
        "名称                   : WLAN\n"
        "状态                   : 已断开连接\n"
        "SSID                   : SNNU\n"
    )
    ssid, state = cw.wifi_state_from_text(text)
    assert ssid is None
    assert state == "已断开连接"
    iface = cw.parse_netsh_interfaces(text)[0]
    assert iface.disconnected is True


def test_parse_ipconfig_ipv4_matches_exact_adapter_name():
    text = """\
Wireless LAN adapter WLAN 2:

   IPv4 Address. . . . . . . . . . . : 10.20.30.40

无线局域网适配器 以太网 2:

   IPv4 地址 . . . . . . . . . . . . : 192.168.2.2

Ethernet adapter Virtual adapter:

   IPv4 Address. . . . . . . . . . . : 172.16.0.5
"""
    assert cw.parse_ipconfig_ipv4(text, interface="WLAN") is False
    assert cw.parse_ipconfig_ipv4(text, interface="WLAN 2") is True
    assert cw.parse_ipconfig_ipv4(text, interface="wlan 2") is True
    assert cw.parse_ipconfig_ipv4(text, interface="以太网") is False
    assert cw.parse_ipconfig_ipv4(text, interface="以太网 2") is True
    assert cw.parse_ipconfig_ipv4(text, interface="Virtual adapter") is True
    assert cw.parse_ipconfig_ipv4(text, interface="adapter") is False


# --------------------------------------------------------------------------- #
# H7 & write validation: campus_route_guard
# --------------------------------------------------------------------------- #
def _build_ops_with_runner(runner):
    observer = SimpleNamespace(route_lookup=lambda target: SimpleNamespace(
        if_index=9, source_ip="10.0.0.2", error=None))
    return rg.build_windows_route_ops(observer, runner)


def test_read_metrics_raises_on_nonzero_rc_or_empty_output():
    bad_rc = SimpleNamespace(run=lambda name, cmd: (1, "[]", "access denied"))
    with pytest.raises(RuntimeError, match="rc=1"):
        _build_ops_with_runner(bad_rc).read_metrics()

    empty_ok = SimpleNamespace(run=lambda name, cmd: (0, "", ""))
    with pytest.raises(RuntimeError, match="为空或无法解析"):
        _build_ops_with_runner(empty_ok).read_metrics()

    valid_json = json.dumps([
        {"ifIndex": 9, "InterfaceAlias": "以太网", "AddressFamily": "IPv4",
         "InterfaceMetric": 10, "AutomaticMetric": "Disabled"},
        {"ifIndex": 9, "InterfaceAlias": "以太网", "AddressFamily": "IPv6",
         "InterfaceMetric": 10, "AutomaticMetric": "Disabled"},
    ])
    good = SimpleNamespace(run=lambda name, cmd: (0, valid_json, ""))
    metrics = _build_ops_with_runner(good).read_metrics()
    assert metrics[9].ipv4_metric == 10
    assert metrics[9].ipv6_automatic == "Disabled"


def test_apply_aborts_without_snapshot_even_when_reversible_is_none():
    ops = FakeRouteOps(metrics={}, egress={rg.EGRESS_TARGET_V4: 10, rg.EGRESS_TARGET_V6: 10})
    journal = rg.RouteJournal()
    guard = rg.RouteGuard(ops=ops, ethernet_if=10, wifi_if=5, journal=journal, authorized=True)
    record = guard.apply("wifi", "missing snapshot")
    assert record.status is rg.RouteStatus.REFUSED
    assert record.error == rg.RouteGuardError.SNAPSHOT_FAILED.value
    assert ops.writes == [] and ops.restores == []
    assert journal.pending() is None

    partial = {
        10: {"alias": "以太网", "ipv4_metric": 10, "ipv6_metric": None,
             "ipv4_automatic": "Disabled", "ipv6_automatic": None},
        5: {"alias": "WLAN", "ipv4_metric": 50, "ipv6_metric": 50,
            "ipv4_automatic": "Disabled", "ipv6_automatic": "Disabled"},
    }
    ops_partial = FakeRouteOps(metrics=partial, egress={rg.EGRESS_TARGET_V4: 10, rg.EGRESS_TARGET_V6: 10})
    record2 = rg.RouteGuard(ops=ops_partial, ethernet_if=10, wifi_if=5, authorized=True).apply("wifi")
    assert record2.error == rg.RouteGuardError.SNAPSHOT_FAILED.value
    assert ops_partial.writes == []


def test_apply_write_failure_rolls_back_failed_change_even_without_reversible():
    seen = []
    metrics = {
        10: {"alias": "以太网", "ipv4_metric": 10, "ipv6_metric": 10,
             "ipv4_automatic": "Disabled", "ipv6_automatic": "Disabled"},
        5: {"alias": "WLAN", "ipv4_metric": 50, "ipv6_metric": 50,
            "ipv4_automatic": "Disabled", "ipv6_automatic": "Disabled"},
    }
    base = FakeRouteOps(metrics=metrics, egress={rg.EGRESS_TARGET_V4: 10, rg.EGRESS_TARGET_V6: 10})

    def set_metric(if_index, family, metric):
        seen.append((if_index, family, metric))
        return len(seen) > 1  # first write fails (could have timed out after OS write)

    ops = rg.RouteOps(
        read_metrics=base.read_metrics,
        read_default_routes=base.read_default_routes,
        read_primary_egress=base.read_primary_egress,
        set_metric=set_metric,
        restore_automatic=base.restore_automatic,
        egress_check=base.egress_check,
        reversible=None,
    )
    record = rg.RouteGuard(ops=ops, ethernet_if=10, wifi_if=5, authorized=True).apply("wifi")
    assert record.status is rg.RouteStatus.ROLLED_BACK
    assert record.rolled_back is True
    assert seen == [(10, "IPv4", 150), (10, "IPv4", 10)]


def test_restore_refuses_missing_old_metric_instead_of_forcing_automatic():
    ops = FakeRouteOps(metrics={}, egress={rg.EGRESS_TARGET_V4: 10, rg.EGRESS_TARGET_V6: 10})
    guard = rg.RouteGuard(ops=ops, ethernet_if=10, wifi_if=5, authorized=True)
    ok = guard._restore([{"if_index": 10, "family": "IPv4", "old": None, "old_automatic": "Disabled"}])
    assert ok is False
    assert ops.restores == [] and ops.writes == []


@pytest.mark.parametrize("bad_family", ["IPv4;whoami", "IPv5", "ipv4", "", None, 4])
def test_windows_metric_writer_validates_address_family(bad_family):
    calls = []
    writer = rg.WindowsMetricWriter(runner=lambda script: calls.append(script) or (0, "", ""))
    assert writer.set_metric(10, bad_family, 50) is False
    assert writer.restore_automatic(10, bad_family) is False
    assert calls == []


@pytest.mark.parametrize("bad_script", [
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric 50;whoami",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric 50 | Out-Null",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric 50 & id",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric `n50",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric $(id)",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric $env:X",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric 50\nwhoami",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric 50\rwhoami",
    "Set-NetIPInterface -InterfaceIndex 5 -AddressFamily IPv4 -InterfaceMetric $false -Confirm:$false",
])
def test_assert_write_allowed_rejects_metacharacters(bad_script):
    with pytest.raises(ValueError):
        rg.assert_write_allowed(bad_script)


# --------------------------------------------------------------------------- #
# M: campus_metric_tasks
# --------------------------------------------------------------------------- #
def test_metric_tasks_set_uses_timeout_35_and_checks_activestore_on_same_second():
    assert inspect.signature(tasks._run).parameters["timeout"].default == 35
    roles = {r: SimpleNamespace(if_index=i, category="physical-" + r, virtual=False,
                                name=r, guid=f"00000000-0000-0000-0000-{i:012d}")
             for r, i in (("ethernet", 9), ("wifi", 12))}
    run = Mock(return_value=True)
    writer = tasks.TaskWriter(roles, run)
    assert writer.set_metric(9, "IPv4", 150) is True
    script = run.call_args.args[0]
    assert run.call_args.kwargs["timeout"] == 35
    assert "$last.LastRunTime -eq $before" in script
    assert "Get-NetIPInterface -PolicyStore ActiveStore" in script
    assert "$x.InterfaceMetric -eq [int]$v" in script
    assert "$x.AutomaticMetric -eq 'Enabled'" in script


# --------------------------------------------------------------------------- #
# M: campus_task_guard
# --------------------------------------------------------------------------- #
def test_task_guard_boot_epoch_tolerates_small_ntp_step_across_minute_boundary(monkeypatch, tmp_path):
    path = tmp_path / task_guard.HEARTBEAT_FILE
    # Crosses 60s bucket boundary: 1199.5 (bucket 19) -> 1200.5 (bucket 20)
    monkeypatch.setattr(task_guard, "current_boot_epoch", lambda: 1199.5)
    task_guard.write_heartbeat(path, active=True, pid=10, now=5000.0)

    monkeypatch.setattr(task_guard, "current_boot_epoch", lambda: 1200.5)
    supervisor = task_guard.GuardSupervisor(lambda: None, heartbeat=path, clock=lambda: 5010.0)
    assert supervisor.check_once().action == "healthy"

    # Large jump (> tolerance) must be treated as a new boot
    monkeypatch.setattr(task_guard, "current_boot_epoch", lambda: 1260.0)
    calls = []
    rebooted = task_guard.GuardSupervisor(
        lambda: calls.append("launch"), heartbeat=path, clock=lambda: 5010.0)
    assert rebooted.check_once().action == "launched"
    assert calls == ["launch"]


def test_task_guard_heartbeat_age_rejects_large_negative_skew(tmp_path):
    assert task_guard.heartbeat_age({"updated_at": 101.0}, now=100.0) == 0.0
    assert task_guard.heartbeat_age({"updated_at": 160.0}, now=100.0) is None
    assert task_guard.heartbeat_age({"updated_at": float("nan")}, now=100.0) is None
    assert task_guard.heartbeat_age({"updated_at": float("inf")}, now=100.0) is None

    path = tmp_path / task_guard.HEARTBEAT_FILE
    task_guard.write_heartbeat(path, active=True, pid=10, now=1000.0)
    calls = []
    supervisor = task_guard.GuardSupervisor(
        lambda: calls.append("launch"), heartbeat=path, clock=lambda: 100.0)
    assert supervisor.check_once().action == "launched"
    assert calls == ["launch"]


def test_write_heartbeat_omits_none_process_created(monkeypatch, tmp_path):
    fake_kernel = SimpleNamespace(GetCurrentProcess=lambda: 123)
    monkeypatch.setattr(task_guard.os, "name", "nt")
    monkeypatch.setattr(task_guard.sys, "frozen", True, raising=False)
    monkeypatch.setattr(task_guard, "_process_kernel", lambda: fake_kernel)
    monkeypatch.setattr(task_guard, "_process_created", lambda kernel, handle: None)
    path = tmp_path / task_guard.HEARTBEAT_FILE
    task_guard.write_heartbeat(path, active=True, now=100.0)
    assert "process_created" not in task_guard.read_heartbeat(path)


def test_retire_previous_handles_missing_process_created(monkeypatch, tmp_path):
    path = tmp_path / task_guard.HEARTBEAT_FILE
    terminated = []

    def make_kernel(image_path):
        def query_name(handle, flags, buf, size_ptr):
            buf.value = image_path
            return 1

        return SimpleNamespace(
            OpenProcess=lambda access, inherit, pid: 77,
            WaitForSingleObject=lambda handle, ms: 258 if ms == 0 else 0,
            QueryFullProcessImageNameW=query_name,
            TerminateProcess=lambda handle, code: terminated.append((handle, code)) or 1,
            CloseHandle=lambda handle: 1,
        )

    monkeypatch.setattr(task_guard, "_process_kernel", lambda: make_kernel("C:\\Other\\app.exe"))
    task_guard.write_heartbeat(path, active=True, pid=99999, now=100.0)
    record = task_guard.read_heartbeat(path)
    assert task_guard._retire_previous(record, "C:\\CampusReconnect\\app.exe", path) is True
    assert terminated == []

    monkeypatch.setattr(task_guard, "_process_kernel",
                        lambda: make_kernel("C:\\CampusReconnect\\app.exe"))
    assert task_guard._retire_previous(record, "C:\\CampusReconnect\\app.exe", path) is True
    assert terminated == [(77, 1)]

    # Bogus non-int non-None process_created is rejected
    terminated.clear()
    bad_record = dict(record, process_created="not-an-int")
    assert task_guard._retire_previous(bad_record, "C:\\CampusReconnect\\app.exe", path) is False
    assert terminated == []


# --------------------------------------------------------------------------- #
# M: campus_network.evaluate system_probe exception handling
# --------------------------------------------------------------------------- #
def test_evaluate_sets_system_online_none_when_system_probe_raises():
    report = SimpleNamespace(
        host="test-host", adapters=[], ip_addresses=[], default_routes=[],
        egress={}, commands_executed=(), errors=(),
    )

    def boom():
        raise RuntimeError("probe exploded")

    snap = network.evaluate(report, engine=FakeProbeEngine(), roles={}, system_probe=boom)
    assert snap.system.online is None
    assert snap.system.source == "system_probe 抛错"
