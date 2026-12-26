# -*- coding: utf-8 -*-
"""v0.13.17: remote 单次批量探测 + 失败退避 + 状态行合并去重。"""
import json
import logging

from campus_reconnect import RepeatedLogFilter
from campus_remote import RemoteOps, RemoteProbe, RemoteSafetyGuard, \
    build_windows_remote_ops
from tools import netdiag


class _BatchRunner:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def remote_batch(self, with_readiness=False):
        self.calls.append(with_readiness)
        return self.replies


def _replies(**over):
    base = {
        "remote_processes": (0, json.dumps(
            [{"Id": 100, "ProcessName": "GameViewer", "Path": "C:/gv.exe"}]), ""),
        "remote_tcp": (0, json.dumps(
            [{"LocalAddress": "0.0.0.0", "LocalPort": 5900,
              "RemoteAddress": "1.2.3.4", "RemotePort": 50000,
              "State": "Established", "OwningProcess": 100}]), ""),
        "remote_udp": (0, "[]", ""),
        "sleep_states": (0, "Standby (S3) 可用", ""),
        "power_plan": (0, "", ""),
        "winlogon": (0, json.dumps(
            [{"AutoAdminLogon": "1", "DefaultUserName": "u"}]), ""),
        "run_entries": (0, "[]", ""),
    }
    base.update(over)
    return base


def test_batch_probe_single_call():
    runner = _BatchRunner(_replies())
    probe = build_windows_remote_ops(runner).probe()
    assert runner.calls == [False]
    assert probe.error == ""
    assert [c["process_name"] for c in probe.clients] == ["GameViewer"]
    assert probe.ports[0]["state"] == "Established"


def test_batch_probe_readiness():
    runner = _BatchRunner(_replies())
    probe = build_windows_remote_ops(runner).probe_readiness()
    assert runner.calls == [True]
    assert probe.auto_logon["user"] == "u"
    assert probe.sleep_states["standby_available"] is True


def test_batch_probe_critical_error_surfaces():
    runner = _BatchRunner(_replies(
        remote_tcp=(1, "", "TimeoutExpired: 20s")))
    probe = build_windows_remote_ops(runner).probe()
    assert "remote_tcp 失败" in probe.error
    assert probe.ports == []


def test_batch_runner_script_is_read_only_and_single_execute(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=20)
    seen = {}

    def fake_execute(script):
        seen["script"] = script
        return 0, json.dumps({
            "remote_processes": [{"Id": 7, "ProcessName": "tailscaled"}],
            "remote_tcp": [], "remote_udp": [], "__errors": {}}), ""

    monkeypatch.setattr(runner, "_execute", fake_execute)
    replies = runner.remote_batch(False)
    assert replies["remote_processes"][0] == 0
    assert "Get-Process" in seen["script"]
    assert "Get-NetTCPConnection" in seen["script"]
    assert "$pids" in seen["script"]
    assert "{pids}" not in seen["script"]


def test_batch_runner_timeout_maps_all_names(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=20)
    monkeypatch.setattr(
        runner, "_execute",
        lambda script: (1, "", "TimeoutExpired: timed out after 20.0 seconds"))
    replies = runner.remote_batch(True)
    assert set(replies) == {"remote_processes", "remote_tcp", "remote_udp",
                            "sleep_states", "power_plan", "winlogon",
                            "run_entries"}
    assert all(rc == 1 for rc, _o, _e in replies.values())


def test_probe_failure_backoff():
    calls = []

    def failing():
        calls.append(1)
        return RemoteProbe(error="boom")

    guard = RemoteSafetyGuard(
        ops=RemoteOps(probe=failing, probe_readiness=failing,
                      credentials_present=lambda: True),
        probe_interval=30.0)
    guard.poll(0.0)
    assert len(calls) == 1
    assert not guard.probe_due(59.0)      # 1 次失败 → 间隔 60s
    assert guard.probe_due(60.0)
    guard.poll(60.0)
    assert not guard.probe_due(60.0 + 119.0)  # 2 次失败 → 120s
    assert guard.probe_due(60.0 + 120.0)


def test_probe_success_resets_backoff():
    state = {"fail": True}

    def probe():
        return RemoteProbe(error="boom") if state["fail"] else RemoteProbe()

    guard = RemoteSafetyGuard(
        ops=RemoteOps(probe=probe, probe_readiness=probe,
                      credentials_present=lambda: True),
        probe_interval=30.0)
    guard.poll(0.0)
    state["fail"] = False
    guard.poll(60.0)
    assert guard.probe_due(90.0)  # 成功后恢复 30s 间隔


def _record(message):
    return logging.LogRecord("campus", logging.INFO, __file__, 1,
                             message, (), None)


def test_state_lines_merge_by_state_name():
    now = [0.0]
    flt = RepeatedLogFilter(clock=lambda: now[0])
    assert flt.filter(_record("状态 -> reconnecting（公网正常，UU 采集不完整）"))
    now[0] = 60.0
    # 同状态不同原因：600 秒窗口内抑制
    assert not flt.filter(_record("状态 -> reconnecting（网络状态采集失败）"))
    now[0] = 120.0
    # 状态切换立即放行
    assert flt.filter(_record("状态 -> online（公网正常）"))
    now[0] = 601.0
    assert flt.filter(_record("状态 -> reconnecting（公网正常）"))


def test_batch_runner_missing_field_is_error(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=20)
    monkeypatch.setattr(
        runner, "_execute",
        lambda script: (0, json.dumps({"remote_processes": []}), ""))
    replies = runner.remote_batch(False)
    assert replies["remote_tcp"][0] == 1
    assert "缺字段" in replies["remote_tcp"][2]


def test_state_aba_switchback_not_suppressed():
    now = [0.0]
    flt = RepeatedLogFilter(clock=lambda: now[0])
    assert flt.filter(_record("状态 -> online（公网正常）"))
    now[0] = 10.0
    assert flt.filter(_record("状态 -> reconnecting（采集失败）"))
    now[0] = 20.0
    assert flt.filter(_record("状态 -> online（公网正常）"))
