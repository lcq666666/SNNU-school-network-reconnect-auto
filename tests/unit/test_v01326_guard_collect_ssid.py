# -*- coding: utf-8 -*-
"""v0.13.26（2026-12-29 真机假死复盘）：
10:35 断链后第一档连续被挡（两次「SSID 不是目标校园网」、三次采集批量查询异常），
11:15 触发报警停放、POST 从未发出。

覆盖：
- health_batch 的 default_routes 走 CIM MSFT_NetRoute（只读且免加载 NetTCPIP）；
- collect_health / 批量查询超时在初始/二次/portal_post_guard 均归 E_COLLECT_NOT_READY；
- wifi_state 瞬时 error/unknown 短重试一次；持续失败归 E_COLLECT_NOT_READY 不误报异 SSID；
- 真实异 SSID / disconnected 仍走 E_POST_GUARD_BLOCKED 且日志含实测 SSID/状态；
- preflight→relogin 毫秒级连调复用 3s 内 collect_health 报告；
- session_reset 遇到 E_COLLECT_NOT_READY 回滚 reserved 预留，不吃 6h 冷却或 60s 退避；
- 控制器完整回放「2 次 SSID 查询失败 + 3 次批量查询超时 + 第 6 次恢复」：0 停放、成功恢复。
"""
import json
import sys
import types
from types import SimpleNamespace as NS

import pytest

for _name in ("pystray", "customtkinter"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

import campus_reconnect as engine  # noqa: E402
import campus_session_reset as sreset  # noqa: E402
from campus_core import PortalStatus, RepairResult  # noqa: E402
from campus_resilience import (RecoveryController, RecoveryOps,  # noqa: E402
                               RecoveryPolicy)
from tests.unit.test_v01325_budget_guard import (_degraded_obs,  # noqa: E402
                                                 _tray_harness,
                                                 degraded_result)
from tools import netdiag  # noqa: E402


def test_health_batch_default_routes_uses_cim_and_is_read_only():
    query = netdiag._HEALTH_QUERIES["default_routes"]
    assert "MSFT_NetRoute" in query
    netdiag.assert_read_only(query)
    rows = netdiag.parse_default_routes(json.dumps([{
        "InterfaceIndex": 6,
        "InterfaceAlias": "WLAN",
        "DestinationPrefix": "0.0.0.0/0",
        "NextHop": "10.138.0.1",
        "RouteMetric": 0,
        "InterfaceMetric": 35,
        "Protocol": 3,
        "Store": 1,
    }]))
    assert len(rows) == 1
    assert rows[0]["if_index"] == 6
    assert rows[0]["policy_store"] == "1"


@pytest.mark.parametrize("fail_on_call", [1, 2, 3])
def test_collect_health_batch_timeout_classified_as_collect_not_ready(
        monkeypatch, tmp_path, fail_on_call):
    """初始核对(1)/二次核对(2)/portal_post_guard(3) 批量查询超时均归 E_COLLECT_NOT_READY。"""
    tray, app, repairs, logs, _cfg, _before, snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    adapter = NS(if_index=snap.wifi.if_index, name=snap.wifi.interface,
                 media="wifi", virtual=False, mac="10:11:12:13:14:15")
    tun = NS(if_index=99, name="Meta", media="ethernet", virtual=True, mac="")
    good_report = NS(
        adapters=[adapter, tun],
        default_routes=[{"if_index": snap.wifi.if_index}],
        egress={"public_ipv4": {"if_index": snap.wifi.if_index}})
    calls = {"n": 0}
    # 每次调用 monotonic 递增 5s，绕过 3s 复用缓存，精准打在 portal_post_guard 上
    now = {"t": 100.0}

    def tick():
        now["t"] += 5.0
        return now["t"]

    monkeypatch.setattr(tray.time, "monotonic", tick)

    def flaky_collect(_runner):
        calls["n"] += 1
        if calls["n"] == fail_on_call:
            raise RuntimeError("网络采集查询失败：批量查询（查询超时）")
        return good_report

    monkeypatch.setattr(netdiag, "collect_health", flaky_collect)
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs == []
    assert outcome is not None
    assert outcome.error == "E_COLLECT_NOT_READY"
    assert "批量查询" in (outcome.detail or "") or "采集未就绪" in (outcome.detail or "")


def test_wifi_state_transient_error_retries_once_and_recovers(
        monkeypatch, tmp_path):
    """netsh 瞬时返回 (None, 'error')：短重试一次拿到 SNNU 即正常放行。"""
    tray, app, repairs, _logs, _cfg, _before, _snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    seq = iter([(None, "error"), ("SNNU", "connected"),
                ("SNNU", "connected"), ("SNNU", "connected"),
                ("SNNU", "connected"), ("SNNU", "connected")])
    monkeypatch.setattr(engine, "wifi_state",
                        lambda *a: next(seq, ("SNNU", "connected")))
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs, "瞬时 netsh 错误重试恢复后应放行第一档"
    assert outcome is not None and outcome.repair.network_ok is True


@pytest.mark.parametrize("bad_state", ["error", "unknown", ""])
def test_wifi_state_persistent_error_is_collect_not_ready(
        monkeypatch, tmp_path, bad_state):
    """netsh 持续失败归 E_COLLECT_NOT_READY，不再误报 SSID 不是目标校园网。"""
    tray, app, repairs, logs, _cfg, _before, _snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    monkeypatch.setattr(engine, "wifi_state", lambda *a: (None, bad_state))
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs == []
    assert outcome is not None
    assert outcome.error == "E_COLLECT_NOT_READY"
    assert "SSID 查询失败" in (outcome.detail or "")
    assert "不是目标校园网" not in (outcome.detail or "")


@pytest.mark.parametrize("actual,expect_token", [
    (("OtherWiFi", "connected"), "实测=OtherWiFi"),
    ((None, "disconnected"), "状态=disconnected"),
    ((None, "已断开连接"), "状态=已断开连接"),
])
def test_wifi_state_real_mismatch_still_hard_blocked_with_detail(
        monkeypatch, tmp_path, actual, expect_token):
    """确认为异 SSID 或已断开：仍硬挡回 E_POST_GUARD_BLOCKED，并记录实测值。"""
    tray, app, repairs, _logs, _cfg, _before, _snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    monkeypatch.setattr(engine, "wifi_state", lambda *a: actual)
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs == []
    assert outcome is not None
    assert outcome.error == "E_POST_GUARD_BLOCKED"
    assert "不是目标校园网" in (outcome.detail or "")
    assert expect_token in (outcome.detail or "")


def test_preflight_and_relogin_reuse_recent_collect_report(
        monkeypatch, tmp_path):
    """preflight 与紧随其后的 relogin 在 3s 内只调一次 collect_health。"""
    tray, app, repairs, _logs, _cfg, _before, snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    adapter = NS(if_index=snap.wifi.if_index, name=snap.wifi.interface,
                 media="wifi", virtual=False, mac="10:11:12:13:14:15")
    tun = NS(if_index=99, name="Meta", media="ethernet", virtual=True, mac="")
    report = NS(
        adapters=[adapter, tun],
        default_routes=[{"if_index": snap.wifi.if_index}],
        egress={"public_ipv4": {"if_index": snap.wifi.if_index}})
    calls = []
    monkeypatch.setattr(
        netdiag, "collect_health", lambda r: (calls.append(1), report)[1])
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs
    assert outcome.repair.network_ok is True
    # 初始核对(force=True) + 二次核对(force=True) = 2 次；
    # preflight 与 relogin 均在 3s TTL 内复用，不再多冷起 PowerShell。
    assert len(calls) == 2


def test_session_reset_collect_not_ready_preserves_zero_cooldown(
        monkeypatch, tmp_path):
    """relogin 返回 E_COLLECT_NOT_READY 时回滚 reserved，不消耗 6h 冷却也不吃 60s 退避。"""
    journal = tmp_path / "wireless-session-reset.json"
    wifi = NS(if_index=6, source_ip="10.1.2.3", interface="WLAN")
    transport = NS(interface_bound=True, if_index=6, source_ip="10.1.2.3")
    session = NS(trust_env=False, proxies={},
                 get_adapter=lambda url: NS(transport=transport))
    monkeypatch.setattr("campus_reconnect.resolve_port", lambda s, p: (8601, "ok"))
    monkeypatch.setattr(sreset, "_identity_matches", lambda *a, **kw: True)
    now = {"t": 1000.0}
    relogin_calls = []

    def relogin():
        relogin_calls.append(now["t"])
        if len(relogin_calls) == 1:
            return NS(ok=False, error="E_COLLECT_NOT_READY",
                      detail="采集未就绪：批量查询超时")
        return NS(ok=True, repair=RepairResult(network_ok=True, auth_ok=True))

    first = sreset.reset_wireless_session(
        session=session, wifi=wifi, mac="10:11:12:13:14:15", account="u",
        journal=journal, primary_ready=lambda: True, relogin=relogin,
        enabled=True, clock=lambda: now["t"], reset_interval=21600)
    assert first.error == "E_COLLECT_NOT_READY"
    # 仅过 15 秒后重试：不得被 6 小时冷却或 60 秒 not_sent 退避挡住
    now["t"] += 15.0
    second = sreset.reset_wireless_session(
        session=session, wifi=wifi, mac="10:11:12:13:14:15", account="u",
        journal=journal, primary_ready=lambda: True, relogin=relogin,
        enabled=True, clock=lambda: now["t"], reset_interval=21600)
    assert second is not None and second.ok is True
    assert len(relogin_calls) == 2


def test_incident_1035_replay_no_parking_and_recovers(tmp_path):
    """完整回放 10:35 事件：2 次 SSID 查询失败 + 3 次批量查询超时 + 第 6 次成功。"""
    outcomes = [
        RepairResult(network_ok=False, auth_ok=True, no_login_sent=True,
                     status=PortalStatus.AUTHENTICATED_DEGRADED,
                     error_code="E_COLLECT_NOT_READY",
                     detail="采集未就绪：SSID 查询失败（状态=error）"),
        RepairResult(network_ok=False, auth_ok=True, no_login_sent=True,
                     status=PortalStatus.AUTHENTICATED_DEGRADED,
                     error_code="E_COLLECT_NOT_READY",
                     detail="采集未就绪：SSID 查询失败（状态=error）"),
        RepairResult(network_ok=False, auth_ok=True, no_login_sent=True,
                     status=PortalStatus.AUTHENTICATED_DEGRADED,
                     error_code="E_COLLECT_NOT_READY",
                     detail="采集未就绪：批量查询（查询超时）"),
        RepairResult(network_ok=False, auth_ok=True, no_login_sent=True,
                     status=PortalStatus.AUTHENTICATED_DEGRADED,
                     error_code="E_COLLECT_NOT_READY",
                     detail="采集未就绪：批量查询（查询超时）"),
        RepairResult(network_ok=False, auth_ok=True, no_login_sent=True,
                     status=PortalStatus.AUTHENTICATED_DEGRADED,
                     error_code="E_COLLECT_NOT_READY",
                     detail="采集未就绪：批量查询（查询超时）"),
        RepairResult(network_ok=True, auth_ok=True, no_login_sent=False,
                     status=PortalStatus.ONLINE, detail="重认证恢复"),
    ]
    idx = {"i": 0}
    disconnects = []
    logs = []

    def recheck():
        res = outcomes[idx["i"]]
        idx["i"] += 1
        return res

    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=lambda: degraded_result(), reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=recheck,
        disconnect_relogin=lambda: (disconnects.append(1), degraded_result())[1],
    )
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: 1000.0,
        log=logs.append,
        policy=RecoveryPolicy(manage_system_proxy=False),
    )
    for i in range(len(outcomes)):
        _out, ok, _detail, delay = controller._escalate_degraded(
            degraded_result(), 180.0)
        if i < len(outcomes) - 1:
            assert ok is False
            assert delay == 15.0
            assert controller._degraded_blocked == 0
            assert controller._degraded_parked is False
        else:
            assert ok is True
    assert disconnects == []
    assert controller._degraded_parked is False
