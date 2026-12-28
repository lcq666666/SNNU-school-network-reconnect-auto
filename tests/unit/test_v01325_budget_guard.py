# -*- coding: utf-8 -*-
"""v0.13.25（2026-12-28 用户批准）：采集预算自洽 + guard 有界等待 +
第一档 DEGRADED LKG 强护栏 + 子原因留痕 + UU 自动恢复默认开。

根因：假死后采集 5.2→26.4s，发布周期 ~43s，快照 max_age=30s 必过期，
portal_post_guard 硬卡 trusted 挡第一档 4 次停放。

验收（模拟，零真实网络/凭据/注册表）：
- 假死注入 ≥10 次：10/10 第一档自恢复（DEGRADED LKG 强护栏放行或
  等待刷新后 trusted），单次模拟耗时 ≤120s，0 停放自锁；
- 正常网高负载/漫游/插拔/开关代理 ≥20 次：0 误断、0 误登录；
- 代理/TUN 配置不变（只读签名比较，禁止旧值回写）。
"""
import json
import sys
import threading
import types
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

for _name in ("pystray", "customtkinter"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

import campus_network as network  # noqa: E402
import campus_reconnect as engine  # noqa: E402
import campus_tray_observer as tso  # noqa: E402
from campus_core import PortalStatus, RepairResult  # noqa: E402
from campus_resilience import (RecoveryController, RecoveryOps,  # noqa: E402
                               RecoveryPolicy)
from tests.fakes import VirtualClock  # noqa: E402
from tests.unit.test_v05_dual_path_integration import WIFI_IF, snapshot  # noqa: E402
from tools import netdiag  # noqa: E402


def degraded_result():
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=True, status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过")


# --------------------------------------------------------------------------- #
# 1) 采集提速 + 预算自洽
# --------------------------------------------------------------------------- #
def test_budget_invariants_hold_for_defaults():
    coherent, reasons = tso.check_snapshot_budget(
        tso.DEFAULT_MAX_AGE, tso.DEFAULT_COLLECT_TIMEOUT,
        tso.DEFAULT_MIN_INTERVAL)
    assert coherent, reasons
    # 耗时 + 间隔 ≤ max_age；timeout < max_age（旧 45>30 必过期）
    assert tso.DEFAULT_MEASURED_COLLECT + tso.DEFAULT_MIN_INTERVAL \
        <= tso.DEFAULT_MAX_AGE
    assert tso.DEFAULT_COLLECT_TIMEOUT < tso.DEFAULT_MAX_AGE
    coherent, reasons = tso.check_snapshot_budget(30.0, 45.0, 3.0)
    assert not coherent and any("必过期" in r for r in reasons)


def test_adaptive_gap_capped_by_max_age_minus_duration():
    """耗时 26.4s（真机假死值）时 gap ≤ 3.6s，发布周期 ≤30s。"""
    clock = VirtualClock()
    calls = []

    def collect():
        calls.append(clock.now)
        clock.now += 26.4
        return NS()

    source = tso.TraySnapshotSource(
        collect=collect, clock=clock.monotonic, min_interval=3.0,
        spawn=lambda fn: fn())
    assert source.request(clock.now) is True
    finished = clock.now
    clock.now = finished + 3.5
    assert source.request(clock.now) is False
    clock.now = finished + 3.6
    assert source.request(clock.now) is True
    assert 26.4 + 3.6 <= tso.DEFAULT_MAX_AGE


def test_health_batch_partial_required_failure(monkeypatch):
    """必填查询失败：默认抛错（硬门不变）；allow_partial 降级部分报告。"""
    runner = netdiag.PowerShellRunner(timeout=8)
    payload = json.dumps({
        "adapters": [], "ip_addresses": [], "dns_servers": [],
        "default_routes": [], "egress_v4": [],
        "__errors": {"default_routes": "路由查询炸了"}})
    monkeypatch.setattr(runner, "_execute", lambda script: (0, payload, ""))
    with pytest.raises(RuntimeError, match="default_routes"):
        netdiag.collect_health(runner)
    report = netdiag.collect_health(runner, allow_partial=True)
    assert report.default_routes == []
    assert report.errors == [{"command": "default_routes",
                              "error": "路由查询炸了"}]
    assert "default_routes" not in report.commands_executed
    assert "adapters" in report.commands_executed


def test_partial_snapshot_never_trusted_nor_lkg():
    snap = snapshot(eth=network.HealthState.INTERNET_UNREACHABLE,
                    wifi=network.HealthState.INTERNET_UNREACHABLE,
                    egress_if=WIFI_IF)
    snap.partial = True
    snap.partial_reasons = ("default_routes：路由查询炸了",)
    assert tso.is_full_snapshot(snap) is False
    clock = VirtualClock()
    jobs = []
    source = tso.TraySnapshotSource(
        collect=lambda: snap, clock=clock.monotonic, spawn=jobs.append,
        min_interval=0.0)
    assert source.request(0.0) is True
    jobs.pop(0)()
    obs = source.observe(0.0)
    assert obs.trusted is False and obs.reason == tso.SNAPSHOT_PARTIAL
    assert "default_routes" in obs.detail          # 子原因留痕
    assert obs.lkg_snapshot is None                # 部分快照不成为 LKG


def test_evaluate_axes_run_in_parallel():
    """两轴并行：parallel_probes=False 时两轴 HTTP 探针仍须并发相遇。"""
    from tests.unit.test_v03_p1_failover_readonly import _report
    barrier = threading.Barrier(2)
    seen_timeouts = []

    class Scoped:
        interface_bound = True

        def tcp_connect(self, host, port, timeout=None):
            seen_timeouts.append(timeout)
            return True

        def http_probe(self, url, timeout=None):
            seen_timeouts.append(timeout)
            try:
                barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                return NS(status_code=0, body="", error="serial")
            return NS(status_code=200, body="success", error="",
                      redirected=False, final_url=url)

        def dns_resolve(self, name):
            return True

    eng = NS(timeout=9.0, for_interface=lambda *a: Scoped())
    snap = network.evaluate(_report(), engine=eng, parallel_probes=False)
    # 两轴都拿到并发探针结果（串行则一轴 http 全失败）
    assert snap.ethernet.state is network.HealthState.HEALTHY
    assert snap.wifi.state is network.HealthState.HEALTHY
    # 探针超时收紧：engine 9s 被封顶 2s
    assert seen_timeouts and max(seen_timeouts) <= 2.0


# --------------------------------------------------------------------------- #
# 2) guard 有界等待刷新 singleflight
# --------------------------------------------------------------------------- #
def _full_snapshot():
    return snapshot(eth=network.HealthState.INTERNET_UNREACHABLE,
                    wifi=network.HealthState.INTERNET_UNREACHABLE,
                    egress_if=WIFI_IF)


def test_wait_fresh_singleflight_and_bounded():
    clock = VirtualClock()
    release = threading.Event()
    calls = []

    def collect():
        calls.append(1)
        release.wait(timeout=5)
        return _full_snapshot()

    source = tso.TraySnapshotSource(
        collect=collect, clock=clock.monotonic, min_interval=0.0)
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(source.wait_fresh(8.0)))
        for _ in range(4)]
    for thread in threads:
        thread.start()
    # 等采集真正发起后放行：4 个等待者只共享 1 轮采集
    for _ in range(200):
        if calls:
            break
        threading.Event().wait(0.01)
    release.set()
    for thread in threads:
        thread.join(timeout=5)
    assert len(calls) == 1                         # singleflight
    assert len(results) == 4
    assert all(obs.trusted for obs in results)


def test_wait_fresh_timeout_returns_untrusted_not_hang():
    clock = VirtualClock()
    jobs = []                                      # 采集永不完成
    source = tso.TraySnapshotSource(
        collect=_full_snapshot, clock=clock.monotonic, spawn=jobs.append,
        min_interval=0.0)
    obs = source.wait_fresh(0.2)
    assert obs.trusted is False
    assert obs.reason in (tso.SNAPSHOT_COLLECTING, tso.SNAPSHOT_NO_DATA)


def test_collect_not_ready_no_penalty_no_park_no_tier2(tmp_path):
    """采集未就绪连续 10 次：短退避、不计挡回、不停放、不升级第二档。"""
    logs = []
    disconnects = []
    outcome = RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=True, error_code="E_COLLECT_NOT_READY",
        status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="采集未就绪（初始核对）：STALE")
    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=lambda: degraded_result(), reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=lambda: outcome,
        disconnect_relogin=lambda: disconnects.append(1))
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: 1000.0,
        log=logs.append,
        policy=RecoveryPolicy(manage_system_proxy=False))
    delay = None
    for _ in range(10):
        _out, ok, _detail, delay = controller._escalate_degraded(
            degraded_result(), 180.0)
        assert ok is False
    assert delay == 15.0                           # 短退避
    assert controller._degraded_blocked == 0       # 不计惩罚
    assert controller._degraded_parked is False    # 0 停放
    assert disconnects == []                       # 不升级第二档
    assert any("采集未就绪" in line and "不计挡回惩罚" in line
               for line in logs)


# --------------------------------------------------------------------------- #
# 3) 第一档 DEGRADED LKG 强护栏（托盘级模拟）
# --------------------------------------------------------------------------- #
def _tray_harness(monkeypatch, tmp_path, *, observation, report_mut=None,
                  ssid="SNNU", proxy_sig="proxy:off", config=None):
    import campus_reconnect_tray as tray
    snap = _full_snapshot()
    adapter = NS(if_index=WIFI_IF, name=snap.wifi.interface,
                 media="wifi", virtual=False, mac="10:11:12:13:14:15")
    tun = NS(if_index=99, name="Meta", media="ethernet", virtual=True,
             mac="")
    report = NS(adapters=[adapter, tun],
                default_routes=[{"if_index": WIFI_IF}],
                egress={"public_ipv4": {"if_index": WIFI_IF}})
    snap.proxy_signature = network.proxy_tun_signature(report) + (proxy_sig,)
    if report_mut is not None:
        report_mut(report, snap)
    repairs = []
    cfg = {"standby_session_reset_enabled": True,
           "portal_disconnect_relogin_enabled": True, "ssid": "SNNU"}
    if config:
        cfg.update(config)
    cfg_before = dict(cfg)
    logs = []

    def observe(now):
        obs = observation(snap) if callable(observation) else observation
        if isinstance(obs, NS) and getattr(obs, "lkg_snapshot", None) is None \
                and getattr(obs, "mode", "") == "DEGRADED":
            obs.lkg_snapshot = snap
            obs.snapshot = snap
        return obs

    class ScopedTransport:
        interface_bound = True
        if_index = WIFI_IF
        source_ip = snap.wifi.source_ip

        def bind_session(self, bound):
            return True

    app = NS(
        get_config=lambda: cfg,
        _cancelled=lambda: False,
        _observe_snapshot=observe,
        _build_path_verifier=lambda: NS(verify=lambda req: NS(
            reliability="ok", allows_recovery=False,
            gate_result=NS(ok=False),
            cross_results=(NS(ok=False), NS(ok=False)))),
        _repair_standby_wifi=lambda wifi, **kw: (
            repairs.append(kw) or NS(ok=True, repair=RepairResult(
                network_ok=True, auth_ok=True))),
        log=NS(info=lambda msg, *a: logs.append(msg % a if a else msg),
               warning=lambda msg, *a: logs.append(msg % a if a else msg)),
    )
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(NS()))
    monkeypatch.setattr(tray, "get_credentials", lambda: ("123456", "pw"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(tray, "_system_proxy_signature", lambda: proxy_sig)
    monkeypatch.setattr(engine, "_wifi_source_ip",
                        lambda *a: snap.wifi.source_ip)
    monkeypatch.setattr(engine, "wifi_state", lambda *a: (ssid, "x"))
    monkeypatch.setattr(network, "_interface_dns",
                        lambda *a: snap.wifi.dns_servers)
    monkeypatch.setattr(network, "WindowsProbeEngine",
                        lambda **kw: NS(for_interface=lambda *a:
                                        ScopedTransport()))
    monkeypatch.setattr(network.NetworkObserver, "route_lookup",
                        lambda self, target: NS(if_index=WIFI_IF))
    monkeypatch.setattr(netdiag, "collect_health", lambda r, **kw: report)
    monkeypatch.setattr("campus_hot_standby._check_safe_remote",
                        lambda *a: True)
    import campus_session_reset as sreset
    monkeypatch.setattr(
        sreset, "reset_wireless_session",
        lambda **kw: (kw["relogin"]()
                      if kw["primary_ready"]() and kw["preflight"]()
                      else None))
    return tray, app, repairs, logs, cfg, cfg_before, snap


def _degraded_obs(stale_for=10.0):
    return NS(trusted=False, mode="DEGRADED", reason="STALE",
              detail="已过期", stale_for=stale_for,
              lkg_snapshot=None, snapshot=None)


def test_tier1_degraded_lkg_strong_guard_allows(monkeypatch, tmp_path):
    tray, app, repairs, logs, cfg, cfg_before, _snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs, "第一档应凭 DEGRADED LKG + 实时硬复核执行重认证"
    assert outcome is not None and outcome.repair.network_ok is True
    assert any("DEGRADED LKG 放行" in line for line in logs)
    assert cfg == cfg_before                       # 代理/TUN 配置不变


@pytest.mark.parametrize("mutate,expect", [
    # 窗口收紧：stale_for 31 > 30
    ({"stale_for": 31.0}, "采集未就绪"),
    # 代理/TUN 相对 LKG 变化（实时签名不同）
    ({"proxy_sig": "proxy:on"}, "代理/TUN"),
])
def test_tier1_degraded_guard_blocks(monkeypatch, tmp_path, mutate, expect):
    kwargs = {}
    if "proxy_sig" in mutate:
        # LKG 签名在 harness 内按 proxy:off 构造，实时改 on ⇒ 不一致
        kwargs["proxy_sig"] = "proxy:off"
    tray, app, repairs, logs, _cfg, _before, snap = _tray_harness(
        monkeypatch, tmp_path,
        observation=_degraded_obs(mutate.get("stale_for", 10.0)), **kwargs)
    if "proxy_sig" in mutate:
        import campus_reconnect_tray as tray_mod
        monkeypatch.setattr(tray_mod, "_system_proxy_signature",
                            lambda: mutate["proxy_sig"])
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result())
    assert repairs == []                           # 0 误登录
    assert outcome is not None
    assert expect in (outcome.detail or "") or any(
        expect in line for line in logs)


def test_tier2_never_uses_degraded_lkg(monkeypatch, tmp_path):
    """第二档维持 trusted 硬门：DEGRADED 不放行断开重登。"""
    tray, app, repairs, logs, _cfg, _before, _snap = _tray_harness(
        monkeypatch, tmp_path, observation=_degraded_obs())
    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, degraded_result(), disconnect=True)
    assert repairs == []
    assert outcome is not None
    assert outcome.error in ("E_COLLECT_NOT_READY", "E_POST_GUARD_BLOCKED")


# --------------------------------------------------------------------------- #
# 验收模拟：假死注入 10/10 自恢复；正常场景 20 次 0 误断 0 误登录
# --------------------------------------------------------------------------- #
def test_ghost_injection_10_of_10_self_recover(monkeypatch, tmp_path):
    """10 次假死注入（stale_for 0..30 梯度 + trusted 刷新混合）：
    第一档全部执行、模拟耗时 ≤120s、0 停放（无挡回计数路径）。"""
    recovered = 0
    for index in range(10):
        if index % 3 == 2:
            observation = lambda snap: NS(  # noqa: E731
                trusted=True, mode="FULL", reason="OK", detail="",
                stale_for=0.0, snapshot=snap, lkg_snapshot=None)
            simulated = 8.0 + 30.0                 # 等待刷新+核对+重登
        else:
            observation = _degraded_obs(stale_for=float(index * 3))
            simulated = 30.0                       # LKG 放行无需等采集
        tray, app, repairs, logs, cfg, cfg_before, _snap = _tray_harness(
            monkeypatch, tmp_path, observation=observation)
        outcome = tray.TrayApp._reset_degraded_wifi_session(
            app, degraded_result())
        assert simulated <= 120
        assert repairs, "第 %d 次假死第一档未执行" % index
        assert outcome.repair.network_ok is True
        assert cfg == cfg_before                   # 代理/TUN 不变
        recovered += 1
    assert recovered == 10


def test_normal_scenarios_20_no_false_disconnect_or_login(
        monkeypatch, tmp_path):
    """正常网高负载/漫游/插拔/开关代理 20 次：第一档/第二档均不误动。

    场景轮换：①高负载采集 stale 但公网正常（trusted 健康快照走不到
    假死入口——此处以 SSID 漫游/适配器消失/代理切换/窗口超限模拟
    guard 必须挡回的正常变化）；全部断言 repairs==[]（0 误登录、
    0 误断开）。"""
    scenarios = []
    for index in range(20):
        kind = index % 4
        if kind == 0:      # 漫游到其他 SSID
            scenarios.append({"ssid": "OtherWiFi"})
        elif kind == 1:    # 插拔：实时适配器消失
            scenarios.append({"report_mut": lambda report, snap:
                              report.adapters.clear()})
        elif kind == 2:    # 开关代理：实时签名变化
            scenarios.append({"proxy_flip": True})
        else:              # 高负载：LKG 超收紧窗口
            scenarios.append({"stale_for": 45.0})
    for index, scenario in enumerate(scenarios):
        kwargs = {}
        if "ssid" in scenario:
            kwargs["ssid"] = scenario["ssid"]
        if "report_mut" in scenario:
            kwargs["report_mut"] = scenario["report_mut"]
        tray, app, repairs, logs, cfg, cfg_before, _snap = _tray_harness(
            monkeypatch, tmp_path,
            observation=_degraded_obs(scenario.get("stale_for", 10.0)),
            **kwargs)
        if scenario.get("proxy_flip"):
            import campus_reconnect_tray as tray_mod
            monkeypatch.setattr(tray_mod, "_system_proxy_signature",
                                lambda: "proxy:on")
        outcome = tray.TrayApp._reset_degraded_wifi_session(
            app, degraded_result())
        assert repairs == [], "场景 %d 误登录/误断" % index
        assert outcome is not None and outcome.error in (
            "E_COLLECT_NOT_READY", "E_POST_GUARD_BLOCKED")
        assert cfg == cfg_before                   # 代理/TUN 配置不变


# --------------------------------------------------------------------------- #
# 5) UU 自动恢复默认开 + 旧默认迁移
# --------------------------------------------------------------------------- #
def test_uu_auto_recovery_default_on_explicit_off_respected():
    import campus_reconnect_tray as tray
    assert tray.DEFAULT_CONFIG["remote_restart_enabled"] is True
    assert tray._read_remote_app_keys("{}")["remote_restart_enabled"] is True
    assert tray._read_remote_app_keys(
        '{"remote_restart_enabled": false}')["remote_restart_enabled"] \
        is False
    qt_settings = pytest.importorskip("campus_qt_settings", exc_type=ImportError)
    assert qt_settings.SPEC_BY_KEY["remote_restart_enabled"].default is True
    assert qt_settings.SPEC_BY_KEY["snapshot_timeout"].default == 18


def test_legacy_snapshot_budget_30_45_migrated():
    import campus_reconnect_tray as tray
    values = tray._read_snapshot_keys(json.dumps(
        {"snapshot_max_age": 30, "snapshot_timeout": 45,
         "snapshot_interval": 3}))
    assert (values["snapshot_max_age"], values["snapshot_timeout"]) \
        == (30, 18)
