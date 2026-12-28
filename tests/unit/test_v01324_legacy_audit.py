# -*- coding: utf-8 -*-
"""v0.13.24 legacy audit R01/R02/R06-R11 regression tests."""
import json
import logging
import threading
from types import SimpleNamespace as NS

import pytest

import campus_remote as cr
import campus_reconnect as engine
import campus_session_reset as reset_mod
import campus_uu_session as uu_session
import campus_uu_watch as watch
from campus_auto_setup import RETRY_PERMANENT_SECONDS, AutomaticSetup
from campus_reconnect import RepeatedLogFilter
from campus_recovery_deadline import CampusDeadlineExpired, campus_deadline
from campus_remote_app import RestartGuard
from campus_session_reset import find_disconnect_target, reset_wireless_session
from tests.fakes import FakeCommandRunner, FakeRemoteAppOps
from tests.unit.test_v03_p0_pipeline import FULL_STUB
from tools import netdiag

BASE = "http://202.117.144.205:8601"


class _Runner:
    def __init__(self, responses):
        self.responses = responses

    def run(self, name, script):
        return self.responses.get(name, (0, "[]", ""))


# R01: collection anomalies must not be judged idle.
@pytest.mark.parametrize("payload", ["not-json", '[{"Id": 100}]',
                                     '[{"ProcessName": "GameViewer"}]',
                                     "[42]", '"text"'])
def test_r01_malformed_remote_processes_is_unknown(payload):
    ops = cr.build_windows_remote_ops(_Runner({
        "remote_processes": (0, payload, "")}))
    probe = ops.probe()
    assert probe.error and "remote_processes" in probe.error
    status = cr.RemoteSafetyGuard(ops=ops).poll(0.0)
    assert status.activity == cr.ACTIVITY_UNKNOWN
    assert status.sensitive is True


def test_r01_batch_invalid_value_type_is_error(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=20)
    monkeypatch.setattr(runner, "_execute", lambda script: (0, json.dumps({
        "remote_processes": "oops", "remote_tcp": [], "remote_udp": [],
        "__errors": {}}), ""))
    replies = runner.remote_batch(False)
    assert replies["remote_processes"][0] == 1
    assert "结构无效" in replies["remote_processes"][2]


def test_r01_report_errors_and_mapping_shape_fail_closed():
    report = NS(remote_control={"clients": [], "ports": [],
                                "udp_endpoints": []},
                errors=[{"command": "remote_tcp", "error": "timeout"}])
    assert "remote_tcp" in cr.RemoteProbe.from_report(report).error
    assert cr.RemoteProbe.from_mapping(
        {"clients": "oops"}).error
    assert cr.RemoteProbe.from_mapping(
        {"ports": [42]}).error


def test_r01_collect_propagates_remote_error():
    runner = FakeCommandRunner(responses=dict(FULL_STUB))
    runner.responses["remote_tcp"] = (1, "", "denied")
    report = netdiag.collect(runner)
    assert "remote_tcp" in report.remote_control["error"]
    assert cr.RemoteProbe.from_report(report).error


# R02: disconnect entry identity binding is exact, foreign ids rejected.
def test_r02_substring_ip_does_not_match_and_foreign_single_rejected():
    body = ('<form method="post" action="/snnuportal/logout">'
            '<input type="hidden" name="ip" value="10.0.0.20">'
            '<input type="submit" value="断开"></form>')
    assert find_disconnect_target(
        body, BASE, identity_hints=("10.0.0.2",)) is None
    body += ('<form method="post" action="/snnuportal/offline">'
             '<input type="hidden" name="ip" value="10.0.0.2">'
             '<input type="submit" value="断开"></form>')
    found = find_disconnect_target(
        body, BASE, identity_hints=("10.0.0.2",))
    assert found is not None and found[1].endswith("/snnuportal/offline")


def test_r02_generic_single_and_foreign_mac():
    generic = '<a href="/snnuportal/logout">断开</a>'
    assert find_disconnect_target(
        generic, BASE, identity_hints=("10.0.0.2", "aabbccddeeff")) is not None
    foreign = ('<form method="post" action="/snnuportal/logout">'
               '<input type="hidden" name="mac" value="aa:bb:cc:dd:ee:01">'
               '<input type="submit" value="断开"></form>')
    assert find_disconnect_target(
        foreign, BASE,
        identity_hints=("10.0.0.2", "101112131415")) is None


# R06: disconnect transaction reserves relogin time and rechecks identity.
class _Resp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text
        self.encoding = "utf-8"
        self.headers = {}
        self.content = text.encode("utf-8")
        self.raw = None

    def close(self):
        pass


class _Session:
    trust_env = False
    proxies = {}

    def __init__(self):
        self.calls = []
        self.body = ("当前登录账号：20210001 当前 IP：10.0.0.5 "
                     '<form action="/snnuportal/logout" method="post">'
                     '<input type="submit" value="断开连接"></form>')

    def get_adapter(self, url):
        return NS(transport=NS(interface_bound=True, if_index=7,
                               source_ip="10.0.0.5"))

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))
        return _Resp(200, self.body)

    def post(self, url, data=None, **kwargs):
        self.calls.append(("POST", url))
        return _Resp(302)


def _run_disconnect(tmp_path, monkeypatch, *, identity_results,
                    remaining=None):
    results = iter(identity_results)
    monkeypatch.setattr(reset_mod, "_identity_matches",
                        lambda *a, **k: next(results))
    monkeypatch.setattr(engine, "resolve_port",
                        lambda session, expected: (8601, None))
    session = _Session()
    journal = tmp_path / "disconnect.json"
    kwargs = dict(
        session=session, wifi=NS(if_index=7, source_ip="10.0.0.5"),
        mac="aa:bb:cc:dd:ee:ff", account="20210001", journal=journal,
        primary_ready=lambda: True,
        relogin=lambda: NS(ok=True), enabled=True, disconnect_first=True)
    if remaining is None:
        return reset_wireless_session(**kwargs), session, journal
    now = [1000.0]
    with campus_deadline(now[0] + remaining, clock=lambda: now[0]):
        with pytest.raises(CampusDeadlineExpired):
            reset_wireless_session(**kwargs)
    return None, session, journal


def test_r06_insufficient_reserve_aborts_before_disconnect(
        tmp_path, monkeypatch):
    _result, session, journal = _run_disconnect(
        tmp_path, monkeypatch, identity_results=[True], remaining=20)
    assert not any(method == "POST" for method, _url in session.calls)
    assert not journal.exists()


def test_r06_identity_recheck_before_disconnect(tmp_path, monkeypatch):
    result, session, journal = _run_disconnect(
        tmp_path, monkeypatch, identity_results=[True, False])
    assert result is None
    assert not any(method == "POST" for method, _url in session.calls)
    assert not journal.exists()


# R07: remote TCP/UDP collection runs in parallel (wall clock).
def test_r07_remote_tcp_udp_collect_in_parallel():
    barrier = threading.Barrier(2)
    inner = FakeCommandRunner(responses=dict(FULL_STUB))

    class Runner:
        def run(self, name, script):
            if name in ("remote_tcp", "remote_udp"):
                barrier.wait(timeout=5)
            return inner.run(name, script)

    report = netdiag.collect(Runner())
    assert report.errors == []
    assert report.remote_control["ports"]
    assert report.remote_control["udp_endpoints"]


# R08: UU client definitively absent is False, not permanent UNKNOWN.
def test_r08_uu_client_absent_is_false(monkeypatch):
    def evidence(details=None):
        if details is not None:
            details.update(servers=set(), closing=[], channels=[],
                           tcp=True, pending=False)
        return set(), 0, 0, 0, 0

    monkeypatch.setattr(watch, "evidence", evidence)
    app = NS(log=logging.getLogger("test-r08"))
    monitor = uu_session.SessionMonitor()
    assert monitor.refresh(app) is False
    assert "未运行" in monitor.detail


# R09: Wake.attempt with a never-sampled monitor must not NameError.
def test_r09_wake_attempt_without_prior_sample(monkeypatch):
    ops = FakeRemoteAppOps(
        launch_spawns=False,
        processes=[{"pid": 100, "process_name": "GameViewer"}],
        run_entries=[{"name": "GameViewer",
                      "command": r'"C:\UU\GameViewer.exe" --auto-run'}])
    wake = watch.Wake(lambda: 0.0)
    wake.monitor = uu_session.SessionMonitor()
    assert wake.monitor.previous is None
    probe = NS(error=None,
               clients=[{"pid": 100, "process_name": "GameViewer"}],
               ports=[], udp_endpoints=[])
    app = NS(log=logging.getLogger("test-r09"),
             notify=lambda *a: None, _cancelled=lambda: False,
             _get_restart_guard=lambda: RestartGuard(0),
             get_config=lambda: {"remote_restart_enabled": True,
                                 "remote_guard": True},
             _get_remote_app_ops=lambda: ops,
             remote=NS(ops=NS(probe=lambda: probe)))
    monkeypatch.setattr(watch, "evidence", lambda: ({100}, 0, 0, 0, 0))
    assert wake.attempt(app, lambda: True, sustained=False) is True
    assert ops.launched


# R10: permanent setup failures get a slow retry, not the 300 s loop.
def test_r10_permanent_setup_failure_retry_after(tmp_path):
    compat = NS(pending_backup=lambda: None,
                client_running=lambda: False,
                read_registry=lambda: {},
                apply=lambda *a, **k: None)
    setup = AutomaticSetup(
        compat, lambda: [tmp_path / "a", tmp_path / "b"],
        NS(pause=lambda: [], resume=lambda token: None))
    result = setup.run()
    assert not result.ready
    assert result.retry_after == RETRY_PERMANENT_SECONDS


# R11: state lines merge even when detail carries exempt keywords.
def test_r11_state_line_exempt_detail_still_merges():
    now = [0.0]
    flt = RepeatedLogFilter(clock=lambda: now[0])

    def record(message):
        return logging.LogRecord("campus", logging.INFO, __file__, 1,
                                 message, (), None)

    assert flt.filter(record("状态 -> reconnecting（Portal 假在线，门控中）"))
    now[0] = 10.0
    assert not flt.filter(record("状态 -> reconnecting（Portal 假在线，退避中）"))
    now[0] = 20.0
    assert flt.filter(record("状态 -> online（公网正常）"))
    # Non-state recovery-chain lines remain exempt.
    assert flt.filter(record("[无线会话恢复] 第二档断开重登"))
    assert flt.filter(record("[无线会话恢复] 第二档断开重登"))
