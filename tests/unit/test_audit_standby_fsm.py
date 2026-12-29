"""Focused offline unit tests for standby, session reset, dual-path, failover, and observer fixes."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
import json
import logging
import threading
import time

import pytest

import campus_dual_path as dp
import campus_hot_standby as hot
import campus_reconnect as cr
import campus_tray_failover as tf
import campus_tray_observer as tso
from campus_failover import (FailoverMode, FailoverPolicy, FailoverState,
                             NetworkFailoverManager, OpKind, OpOutcome, OpRequest)
from campus_network import (EgressInfo, HealthAxis, HealthState, InterfaceHealth,
                            NetworkHealthSnapshot, SystemHealth)
from campus_recovery import PATH_ETHERNET, PATH_WIFI
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy
from tests.fakes import FakeOpExecutor, FakeResponse
from tests.unit.test_v097_session_reset import setup_reset


def _snap(eth_state, wifi_state, egress_if=10, *, eth_if=10, wifi_if=20,
          eth_ip="192.168.1.2", wifi_ip="10.0.0.2", wifi_only=False):
    eth = (None if eth_state is None else InterfaceHealth(
        HealthAxis.ETHERNET_HEALTH, "ETH", eth_if, eth_state, source_ip=eth_ip,
        dns_servers=["192.168.1.1"]))
    wifi = (None if wifi_state is None else InterfaceHealth(
        HealthAxis.WIFI_HEALTH, "WLAN", wifi_if, wifi_state, source_ip=wifi_ip,
        dns_servers=["10.0.0.1"]))
    sys_h = SystemHealth(online=(egress_if is not None),
                         egress=(EgressInfo(if_index=egress_if) if egress_if is not None else None))
    return NetworkHealthSnapshot(ethernet=eth, wifi=wifi, system=sys_h, wifi_only=wifi_only)


def _standby_harness(monkeypatch, tmp_path, *, cfg, online, login_fn,
                     journal_data=None, auth_data=None, now_wall=100_000.0):
    _, session, args, _ = setup_reset(monkeypatch, tmp_path)
    session.proxies = {}
    session.portal_post_guard = None
    wired = hot.engine.PathVerificationRequest("ethernet", 9, "10.0.0.1", "LAN")
    wifi = hot.engine.PathVerificationRequest("wifi", 5, "10.0.0.2", "WLAN")
    link = NS(if_index=5, interface="WLAN", source_ip="10.0.0.2")
    adapter = NS(guid="id", mac=args["mac"])
    tmp_path.mkdir(parents=True, exist_ok=True)
    journal = tmp_path / "wireless-session-reset.json"
    auth_file = tmp_path / "standby-auth.json"
    if journal_data is not None:
        journal.write_text(journal_data if isinstance(journal_data, str) else json.dumps(journal_data), encoding="utf8")
    if auth_data is not None:
        auth_file.write_text(auth_data if isinstance(auth_data, str) else json.dumps(auth_data), encoding="utf8")
    passed = NS(allows_recovery=True)
    failed = NS(allows_recovery=False, reliability="ok", gate_result=NS(ok=False),
                cross_results=[NS(ok=False), NS(ok=False)])
    app = NS(log=logging.getLogger("offline"), _cancelled=lambda: False, get_config=lambda: cfg,
             notify=lambda *a: None, _lifeline=NS(last_uu=True),
             _build_path_verifier=lambda: NS(verify=lambda p: passed if p == wired else failed))
    guard = hot.HotStandby(app, clock=lambda: 1000.0)
    guard.wired, guard.wifi = wired, wifi
    monkeypatch.setattr(hot, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(hot, "live_links", lambda *a: adapter)
    monkeypatch.setattr(hot, "scoped", lambda p: nullcontext(session if p == wifi else object()))
    monkeypatch.setattr(hot, "safe_remote", lambda *a: True)
    monkeypatch.setattr(hot, "status", lambda s, port: (
        NS(status=hot.PortalStatus.ONLINE, account="654321") if s is not session
        else NS(status=(hot.PortalStatus.ONLINE if online else hot.PortalStatus.AUTH_REQUIRED), account="123456")))
    monkeypatch.setattr(hot.engine, "keyring", NS(get_password=lambda *a: "123456"))
    monkeypatch.setattr(hot.engine, "get_credentials", lambda: ("123456", "fake"))
    monkeypatch.setattr(hot.engine, "portal_login_detailed", login_fn)
    monkeypatch.setattr(hot.time, "time", lambda: now_wall)
    original = NS(status=(hot.PortalStatus.ONLINE if online else hot.PortalStatus.AUTH_REQUIRED), account="123456")
    return guard, session, link, adapter, original, journal


def test_h1_reset_interval_custom_and_clamped(monkeypatch, tmp_path):
    reset, _, args, calls = setup_reset(monkeypatch, tmp_path)
    assert reset(**args, reset_interval=3600) == "restored"
    args["clock"] = lambda: 4599
    assert reset(**args, reset_interval=3600).error == "E_SESSION_RESET_COOLDOWN"
    args["clock"] = lambda: 4600
    assert reset(**args, reset_interval=3600) == "restored"
    assert calls == ["login", "login"]

    seen = {}
    monkeypatch.setattr(hot, "reset_wireless_session", lambda **kw: seen.update(kw) or NS(ok=True))
    cfg_low = dict(standby_session_reset_cooldown=60)
    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "low", cfg=cfg_low, online=True, login_fn=lambda *a, **k: NS(ok=True))
    guard.authenticate(session, 8602, link, adapter, cfg_low, original)
    assert seen["reset_interval"] == 60 and seen["operator"] == "mobile"

    seen.clear()
    cfg_high = dict(standby_session_reset_cooldown=999999)
    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "high", cfg=cfg_high, online=True, login_fn=lambda *a, **k: NS(ok=True))
    guard.authenticate(session, 8602, link, adapter, cfg_high, original)
    assert seen["reset_interval"] == 300 and seen["operator"] == "mobile"


def test_h1_reserved_journal_expiry_and_corrupt_files(monkeypatch, tmp_path):
    cfg = dict(standby_session_reset_cooldown=3600)
    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "bad_j", cfg=cfg, online=False,
        login_fn=lambda *a, **k: pytest.fail("must not login"), journal_data="{bad")
    assert "待确认事务" in guard.authenticate(session, 8602, link, adapter, cfg, original).detail

    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "bad_a", cfg=cfg, online=False,
        login_fn=lambda *a, **k: pytest.fail("must not login"), auth_data="{bad")
    assert "记录异常" in guard.authenticate(session, 8602, link, adapter, cfg, original).detail

    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "active_r", cfg=cfg, online=False,
        login_fn=lambda *a, **k: pytest.fail("must not login"),
        journal_data={"stage": "reserved", "last_attempt": 99_800.0, "if_index": 5}, now_wall=100_000.0)
    assert "待确认事务" in guard.authenticate(session, 8602, link, adapter, cfg, original).detail

    guard, session, link, adapter, original, journal = _standby_harness(
        monkeypatch, tmp_path / "expired_r", cfg=cfg, online=False,
        login_fn=lambda *a, **k: NS(ok=True),
        journal_data={"stage": "reserved", "last_attempt": 90_000.0, "if_index": 5}, now_wall=100_000.0)
    guard.authenticate(session, 8602, link, adapter, cfg, original)
    assert json.loads(journal.read_text(encoding="utf8"))["stage"] == "finished"


def test_h1_before_post_allows_single_captcha_followup(monkeypatch, tmp_path):
    cfg = dict(yys="mobile", standby_session_reset_cooldown=3600)
    url = hot.engine.portal_base(8602) + hot.engine.LOGIN_ACTION
    results = {}

    def login_fn(s, name, pwd, operator, port, *a, **kw):
        results["op"] = operator
        plain = NS(url=url, body="account=123456&password=fake")
        cap = NS(url=url, body="account=123456&randCode=1234")
        results["first"] = s.portal_post_guard(plain)
        results["dup_plain"] = s.portal_post_guard(plain)
        results["captcha"] = s.portal_post_guard(cap)
        results["third"] = s.portal_post_guard(cap)
        return NS(ok=True)

    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "cap", cfg=cfg, online=False, login_fn=login_fn)
    guard.authenticate(session, 8602, link, adapter, cfg, original)
    assert results == {"op": "mobile", "first": True, "dup_plain": False, "captcha": True, "third": False}


def test_h1_captcha_followup_checks_devices_when_online(monkeypatch, tmp_path):
    cfg = dict(yys="mobile", standby_session_reset_cooldown=3600)
    url = hot.engine.portal_base(8602) + hot.engine.LOGIN_ACTION
    frame = "http://202.117.144.205/zili/auth_my_state.php?test=1"
    allowed_second = {}

    def login_fn(s, *a, **kw):
        assert s.portal_post_guard(NS(url=url, body="account=123456"))
        s.route(frame, FakeResponse(200, "<table><tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr>"
                                         "<tr><td>10.0.0.9</td></tr></table>"))
        allowed_second["ok"] = s.portal_post_guard(NS(url=url, body="account=123456&captcha=1234"))
        return NS(ok=False)

    guard, session, link, adapter, original, _ = _standby_harness(
        monkeypatch, tmp_path / "cap_on", cfg=cfg, online=True, login_fn=login_fn)
    guard.authenticate(session, 8602, link, adapter, cfg, original)
    # 2026-12-27 ruling: extra device row no longer blocks when the
    # local IP+MAC row is the unique L1 match.
    assert allowed_second["ok"] is True


def test_h2_owner_casefold_and_safe_remote_ipv6(monkeypatch, tmp_path):
    reset, session, args, _ = setup_reset(monkeypatch, tmp_path)
    frame = "http://202.117.144.205/zili/auth_my_state.php?test=1"
    session.route(frame, FakeResponse(
        200, '<input name="vloginid" value="123456@MOBILE">'
             '<table><tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr></table>'))
    assert reset(**args, operator="mobile") == "restored"

    probe = NS(error=None, ports=[], clients=[])
    app = NS(remote=NS(ops=NS(probe=lambda: probe)), get_config=lambda: {"remote_guard": True})
    monkeypatch.setattr("campus_uu_watch.evidence", lambda: (set(), 0, 0, 0, 0))
    monkeypatch.setattr("campus_route_safety.quiet_probe", lambda *a: True)
    probe.ports = [dict(state="Established", local_address="::ffff:10.0.0.2")]
    assert not hot.safe_remote(app, "10.0.0.2")
    probe.ports = [dict(state="Established", local_address="2001:0db8::1%5")]
    assert not hot.safe_remote(app, "10.0.0.2", wifi_ipv6=("2001:db8::1",))
    probe.ports = [dict(state="Established", local_address="2001:db8::9")]
    assert hot.safe_remote(app, "10.0.0.2", wifi_ipv6=("2001:db8::1",))
    assert hot._wifi_ipv6_addresses(object(), 5) == ()


def test_h4_gate_validates_epoch_if_and_ip_and_sync_network_invalidates():
    executor = FakeOpExecutor()
    gate = dp.VerifiedActionGate(mode=FailoverMode.AUTO, executor=executor, clock=lambda: 10.0)
    gate.update_network(network_epoch=2, identities={PATH_WIFI: (20, "10.0.0.2")})
    gate.note_verification(cr.PathVerificationResult(
        verified=True, role=PATH_WIFI, interface_index=20, source_ip="10.0.0.2"), now=10.0)
    req = OpRequest(OpKind.METRIC_WRITE, "sw", {"target": "wifi"})
    assert gate.block_reason(req) is None
    gate.update_network(network_epoch=3, identities={PATH_WIFI: (20, "10.0.0.2")})
    assert "世代" in gate.block_reason(req) and gate.needs_reverification(PATH_WIFI)
    gate.update_network(network_epoch=2, identities={PATH_WIFI: (99, "10.0.0.2")})
    assert "网卡" in gate.block_reason(req)
    gate.update_network(network_epoch=2, identities={PATH_WIFI: (20, "10.0.0.9")})
    assert "源地址" in gate.block_reason(req)
    # Request payload mismatch also blocked directly.
    gate.update_network(network_epoch=2, identities={PATH_WIFI: (20, "10.0.0.2")})
    assert "源地址" in gate.block_reason(OpRequest(
        OpKind.METRIC_WRITE, "sw", {"target": "wifi", "source_ip": "10.0.0.5"}))

    ctrl = dp.DualPathRecoveryController(clock=lambda: 10.0)
    tick1 = ctrl.tick(NS(at=10.0, state=FailoverState.ETHERNET_PRIMARY, previous_state=None, preferred="ethernet"),
                      _snap(HealthState.HEALTHY, HealthState.HEALTHY, 10))
    ctrl.gate.note_verification(cr.PathVerificationResult(
        verified=True, role=PATH_ETHERNET, interface_index=10, source_ip="192.168.1.2"), now=10.0)
    ctrl.gate.note_verification(cr.PathVerificationResult(
        verified=True, role=PATH_WIFI, interface_index=20, source_ip="10.0.0.2"), now=10.0)
    ctrl._attempted = {PATH_ETHERNET: 10.0, PATH_WIFI: 10.0}
    # IP change on wifi forgets only wifi.
    ctrl.tick(NS(at=15.0, state=FailoverState.ETHERNET_PRIMARY, previous_state=None, preferred="ethernet"),
              _snap(HealthState.HEALTHY, HealthState.HEALTHY, 10, wifi_ip="10.0.0.3"))
    assert ctrl.gate.evidence(PATH_WIFI) is None and PATH_WIFI not in ctrl._attempted
    assert ctrl.gate.evidence(PATH_ETHERNET) is not None
    # Active ethernet HEALTHY -> INTERNET_UNREACHABLE bumps epoch & forgets ethernet.
    ep_before = ctrl.network_epoch
    ctrl.tick(NS(at=20.0, state=FailoverState.ETHERNET_PRIMARY, previous_state=None, preferred="ethernet"),
              _snap(HealthState.INTERNET_UNREACHABLE, HealthState.HEALTHY, 10, wifi_ip="10.0.0.3"))
    assert ctrl.network_epoch == ep_before + 1 and ctrl.gate.evidence(PATH_ETHERNET) is None
    # Egress change forgets both roles.
    ctrl.gate.note_verification(cr.PathVerificationResult(verified=True, role=PATH_ETHERNET), now=25.0)
    ctrl.gate.note_verification(cr.PathVerificationResult(verified=True, role=PATH_WIFI), now=25.0)
    ctrl._attempted = {PATH_ETHERNET: 25.0, PATH_WIFI: 25.0}
    ctrl.tick(NS(at=25.0, state=FailoverState.WIFI_BACKUP_ACTIVE, previous_state=None, preferred="wifi"),
              _snap(HealthState.INTERNET_UNREACHABLE, HealthState.HEALTHY, 20, wifi_ip="10.0.0.3"))
    assert ctrl.gate.evidence(PATH_ETHERNET) is None and ctrl.gate.evidence(PATH_WIFI) is None
    assert ctrl._attempted == {} and tick1.network_epoch == 1


def test_h6_failover_transitions_and_rollbacks():
    # WIFI_SWITCHING stays if rollback METRIC_WRITE fails to execute.
    def refuse_exec(req):
        return OpOutcome(req.kind, gate_passed=True, attempted=False, executed=False, detail="blocked")
    mgr = NetworkFailoverManager(mode=FailoverMode.AUTO, executor=refuse_exec)
    mgr.state = FailoverState.WIFI_SWITCHING
    mgr.state_since = 0.0
    mgr.last_tick_at = 0.0
    assert mgr.tick(10.0, _snap(HealthState.HEALTHY, HealthState.HEALTHY, 10)).state is FailoverState.WIFI_SWITCHING

    # ETHERNET_FAILBACK submits rollback target=wifi on eth_fail; stays if failed before timeout, escalates at timeout.
    mgr_fb = NetworkFailoverManager(mode=FailoverMode.AUTO, executor=refuse_exec,
                                    policy=FailoverPolicy(switch_timeout=30.0))
    mgr_fb.state = FailoverState.ETHERNET_FAILBACK
    mgr_fb.state_since = 0.0
    mgr_fb.last_tick_at = 0.0
    r1 = mgr_fb.tick(10.0, _snap(HealthState.INTERNET_UNREACHABLE, HealthState.HEALTHY, 20))
    assert r1.state is FailoverState.ETHERNET_FAILBACK
    assert r1.plan[0].kind is OpKind.METRIC_WRITE and r1.plan[0].payload["target"] == "wifi"
    r2 = mgr_fb.tick(40.0, _snap(HealthState.INTERNET_UNREACHABLE, HealthState.HEALTHY, 20))
    assert r2.state is FailoverState.MANUAL_REQUIRED

    # ETHERNET_RECOVERY_CHECK resets counters on eth_unknown and re-anchors on eth_ok.
    mgr_rc = NetworkFailoverManager(mode=FailoverMode.AUTO, executor=FakeOpExecutor())
    mgr_rc.state = FailoverState.ETHERNET_RECOVERY_CHECK
    mgr_rc.recovery_since = 0.0
    mgr_rc.recovery_successes = 4
    mgr_rc.last_tick_at = 0.0
    mgr_rc.tick(15.0, _snap(HealthState.UNKNOWN, HealthState.HEALTHY, 20))
    assert mgr_rc.recovery_since is None and mgr_rc.recovery_successes == 0
    mgr_rc.tick(30.0, _snap(HealthState.HEALTHY, HealthState.HEALTHY, 20))
    assert mgr_rc.recovery_since == 30.0 and mgr_rc.recovery_successes == 1

    # wifi_only keeps state on UNKNOWN, enters BOTH_OFFLINE on reliable failure.
    mgr_wo = NetworkFailoverManager(mode=FailoverMode.AUTO, executor=FakeOpExecutor())
    assert mgr_wo.tick(0.0, _snap(None, HealthState.UNKNOWN, None, wifi_only=True)).state is FailoverState.ETHERNET_PRIMARY
    assert mgr_wo.tick(15.0, _snap(None, HealthState.LINK_DOWN, None, wifi_only=True)).state is FailoverState.BOTH_OFFLINE

    # WIFI_BACKUP_ACTIVE transitions on wifi_captive when eth is UNKNOWN (not eth_ok).
    mgr_ba = NetworkFailoverManager(mode=FailoverMode.AUTO, executor=FakeOpExecutor())
    mgr_ba.state = FailoverState.WIFI_BACKUP_ACTIVE
    mgr_ba.last_tick_at = 0.0
    assert mgr_ba.tick(10.0, _snap(HealthState.UNKNOWN, HealthState.CAPTIVE_PORTAL, 20)).state is FailoverState.WIFI_PREPARING


def test_m_bridge_executor_attached_and_invalidate():
    bridge = tf.TrayFailoverBridge(mode="AUTO", authorized=True, executor_factory=FakeOpExecutor)
    assert bridge.executor_attached is True
    bridge.set_snapshot_trust(False, "bad")
    assert isinstance(bridge.manager.scheduler.executor, tso.RefusingExecutor)
    assert bridge.executor_attached is False
    bridge.invalidate_executor()
    assert bridge._executor is None and bridge._graded is None
    assert isinstance(bridge.manager.scheduler.executor, tso.RefusingExecutor)
    bridge.set_snapshot_trust(True, "ok")
    assert bridge.executor_attached is True
    bridge.invalidate_executor()
    assert bridge._executor is None and bridge.executor_attached is False


def test_m_resilience_monotonic_stale_outage_and_recheck_error(tmp_path):
    calls = []
    wall = {"t": 10_000.0}
    mono = {"t": 100.0}
    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: False, restart_uu=lambda: None,
        proxy_snapshot=lambda: None, proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=lambda: (False, "down"), reboot_ready=lambda: True,
        reboot=lambda: calls.append("reboot"), cancel_reboot=lambda: None,
        recheck_degraded=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    journal = tmp_path / "recovery.json"
    journal.write_text(json.dumps({
        "stage": "network_repair", "outage_at": 1000.0, "next_action": 0.0,
        "last_reboot": None, "proxy_before": None, "reboot_pending": False,
    }), encoding="utf-8")
    ctrl = RecoveryController(journal, ops, clock=lambda: wall["t"], monotonic=lambda: mono["t"],
                              policy=RecoveryPolicy(manage_system_proxy=False))
    # Stale reloaded outage_at (9000s old on wall clock) must not trigger immediate reboot.
    ctrl.tick(allow_reboot=True)
    assert calls == []
    # Huge wall-clock NTP jump forward must not trigger reboot while monotonic moved only 60s.
    wall["t"] += 5000.0
    mono["t"] += 60.0
    ctrl.state["next_action"] = 0.0
    ctrl.tick(allow_reboot=True)
    assert calls == []
    # recheck_degraded exception must be caught cleanly.
    ctrl.state["next_action"] = wall["t"] + 120.0
    ctrl._next_degraded_check = wall["t"] - 1.0
    ctrl.tick()
    assert calls == []
    # Once monotonic reaches 900s (and repair cooldown elapsed), reboot triggers.
    wall["t"] += 900.0
    mono["t"] += 900.0
    ctrl.state["next_action"] = 0.0
    ctrl.tick(allow_reboot=True)
    assert calls == ["reboot"]


def test_l_bounded_lists_and_rlock_reentrancy():
    mgr = NetworkFailoverManager(mode=FailoverMode.MONITOR)
    for i in range(230):
        mgr.tick(float(i), _snap(HealthState.HEALTHY, HealthState.HEALTHY, 10))
    assert isinstance(mgr.history, list) and len(mgr.history) == 200

    gate = dp.VerifiedActionGate(mode=FailoverMode.AUTO, executor=FakeOpExecutor(), clock=lambda: 1.0)
    for i in range(230):
        gate.begin_round(i + 1)
        gate.submit(OpRequest(OpKind.METRIC_WRITE, "sw", {"target": "wifi"}))
    assert isinstance(gate.gate_blocked, list) and len(gate.gate_blocked) == 200

    ref = tso.RefusingExecutor("no")
    for _ in range(230):
        ref.execute(OpRequest(OpKind.METRIC_WRITE, "x"))
    assert isinstance(ref.refused, list) and len(ref.refused) == 200

    graded = tso.GradedExecutor(FakeOpExecutor(), grace_left=60.0, epoch=1, now=0.0)
    for i in range(230):
        graded.update(grace_left=60.0, epoch=i, now=float(i * 200))
        graded.execute(OpRequest(OpKind.METRIC_WRITE, "deny"))
        graded.execute(OpRequest(OpKind.PORTAL_POST, "ok"))
    assert isinstance(graded.refused, list) and len(graded.refused) == 200
    assert isinstance(graded.allowed, list) and len(graded.allowed) == 200

    src_holder = {}
    def _reentrant_log(_msg):
        src_holder["src"].observe(time.monotonic())

    src = tso.TraySnapshotSource(collect=lambda: _snap(HealthState.HEALTHY, HealthState.HEALTHY, 10),
                                 clock=lambda: 10.0, min_interval=0.0, log=_reentrant_log)
    src_holder["src"] = src
    assert isinstance(src._lock, type(threading.RLock()))
    assert src.collect_now() is not None
