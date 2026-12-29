"""v0.13.24-A (2026-12-28 12:04): fake-ip gate, guard sub-reasons,
POST-not-sent journal cooldown, untrusted-snapshot deadlock gap.

Hard acceptance: the laptop recovers fully self-contained -- offline
fault injection covers ghost session -> tier-one guard blocked (no
cooldown consumed) -> graded retry succeeds, or tier two after a
really-executed tier one -> public verification.  Defaults on;
failures alarm in the log.  No network, no credentials, no Windows.
"""
import json
import sys
import types
from contextlib import nullcontext
from types import SimpleNamespace as NS

import pytest

for _name in ("pystray", "customtkinter"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

import campus_reconnect as engine  # noqa: E402
from campus_core import PortalStatus, RepairResult  # noqa: E402
from campus_resilience import (RecoveryController, RecoveryOps,  # noqa: E402
                               RecoveryPolicy)
from campus_session_reset import has_confirmed_internet_failure  # noqa: E402
from tests.fakes import FakeResponse, FakeSession  # noqa: E402
from tests.unit.test_v097_session_reset import setup_reset  # noqa: E402


def degraded(**kw):
    kw.setdefault("no_login_sent", True)
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过", **kw)


# ---------------- 1) fake-ip gate ----------------

def test_transport_fake_ip_only_is_inconclusive_not_unreachable():
    from campus_transport import FakeIpResolutionError, InterfaceTransport
    transport = InterfaceTransport(11, "10.138.106.199", ["10.10.10.10"])
    transport._dns_query = lambda name, server, timeout=None: ["198.18.0.7"]
    assert transport.resolve("www.baidu.com") == []
    with pytest.raises(FakeIpResolutionError, match="fake-ip"):
        transport._connect_socket("www.baidu.com", 80)
    # Mixed answers: the real address wins (resolve real IP, skip fake).
    transport._dns_query = lambda name, server, timeout=None: [
        "198.19.1.1", "110.242.68.3"]
    assert transport.resolve("www.baidu.com") == ["110.242.68.3"]
    # Literal fake-ip target is rejected, never connected to.
    with pytest.raises(FakeIpResolutionError):
        transport._connect_socket("198.18.0.9", 80)


def _verifier_session(gate_error):
    session = FakeSession()
    session.trust_env = False
    session.route(engine.VERIFY_GATE.url, gate_error)
    for spec in engine.VERIFY_CROSS:
        session.route(spec.url, FakeResponse(
            200, "<title>%s</title>" % spec.expect))
    scoped = NS(interface_bound=True,
                bind_session=lambda s: setattr(s, "trust_env", False) or True)
    return engine.PathVerifier(
        engine=NS(for_interface=lambda *a: scoped),
        session_factory=lambda: session)


def test_path_verifier_fake_ip_gate_is_unreliable_not_failure():
    import requests
    verifier = _verifier_session(requests.ConnectionError(
        "fake-ip DNS answer for www.baidu.com (198.18.0.0/15 hijack)"))
    path = engine.PathVerificationRequest(
        "wifi", 5, "10.0.0.2", "WLAN", dns_servers=("10.10.10.10",))
    result = verifier.verify(path)
    assert result.verified is False
    assert result.reliability == engine.PATH_PROBE_UNRELIABLE
    assert "fake-ip" in result.reason
    # Never usable as ghost-session / relogin evidence.
    assert has_confirmed_internet_failure(result) is False
    gate = verifier.verify_gate(path)
    assert gate.reliability == engine.PATH_PROBE_UNRELIABLE


def test_path_verifier_all_fake_dns_servers_unreliable():
    verifier = _verifier_session(FakeResponse(200, "<title>x</title>"))
    path = engine.PathVerificationRequest(
        "wifi", 5, "10.0.0.2", "WLAN", dns_servers=("198.18.0.2",))
    result = verifier.verify(path)
    assert result.reliability == engine.PATH_PROBE_UNRELIABLE
    assert "fake-ip" in result.reason


def test_verify_internet_fake_ip_detail_not_plain_failure():
    import requests
    session = FakeSession()
    session.route(engine.VERIFY_GATE.url, requests.ConnectionError(
        "fake-ip address rejected: 198.18.0.7"))
    for spec in engine.VERIFY_CROSS:
        session.route(spec.url, requests.ConnectionError("fake-ip hijack"))
    ok, detail = engine.verify_internet(session)
    assert ok is False
    assert "fake-ip" in detail and "不判公网失败" in detail


# ---------------- 3) POST not sent: journal ----------------

def test_guard_blocked_post_uses_graded_short_backoff(monkeypatch, tmp_path):
    reset, _session, args, calls = setup_reset(monkeypatch, tmp_path)
    logs = []
    args["log"] = logs.append
    blocked = NS(ok=False, error="E_POST_GUARD_BLOCKED",
                 detail="安全复核未通过：网络快照不可信（stale）")
    args["relogin"] = lambda: calls.append("login") or blocked
    assert reset(**args) is blocked
    journal = json.loads(args["journal"].read_text(encoding="utf-8"))
    assert journal["stage"] == "not_sent"
    assert journal["blocked_count"] == 1
    assert journal["next_retry_at"] == 1000 + 60
    assert any("POST 未发出" in line and "不消耗" in line for line in logs)
    # Inside the short backoff: refused, relogin not called again.
    args["clock"] = lambda: 1030
    assert reset(**args) .error == "E_SESSION_RESET_COOLDOWN" and calls == ["login"]
    # After 60 s (not 6 h) it retries; second block grades to 180 s.
    args["clock"] = lambda: 1061
    assert reset(**args) is blocked
    journal = json.loads(args["journal"].read_text(encoding="utf-8"))
    assert journal["blocked_count"] == 2
    assert journal["next_retry_at"] == 1061 + 180
    # Then a real relogin succeeds and verification-shaped result returns.
    args["clock"] = lambda: 1061 + 181
    args["relogin"] = lambda: calls.append("login") or NS(ok=True)
    assert reset(**args).ok is True
    assert json.loads(args["journal"].read_text(encoding="utf-8"))["stage"] == "finished"


def test_preflight_guard_blocks_before_journal_reserve(monkeypatch, tmp_path):
    reset, _session, args, calls = setup_reset(monkeypatch, tmp_path)
    logs = []
    assert reset(**args, preflight=lambda: False, log=logs.append) is None
    assert not args["journal"].exists()          # zero cooldown consumed
    assert calls == []
    assert any("POST 前安全复核未通过" in line for line in logs)


def test_disconnect_without_trusted_entry_not_sent(monkeypatch, tmp_path):
    reset, _session, args, calls = setup_reset(monkeypatch, tmp_path)
    assert reset(**args, disconnect_first=True) is None
    assert calls == []
    journal = json.loads(args["journal"].read_text(encoding="utf-8"))
    assert journal["stage"] == "not_sent"
    assert journal["next_retry_at"] == 1000 + 60


def test_deadline_session_guard_reason_and_not_sent_marker():
    session = engine.DeadlineSession()
    session.portal_post_guard = lambda req: False
    session.portal_post_guard_reason = lambda: "网络快照不可信（stale）"
    with pytest.raises(engine.PortalPostGuardBlocked) as caught:
        session.post("http://202.117.144.205/login", data={})
    assert caught.value.guard_reason == "网络快照不可信（stale）"
    assert "POST 未发出" in str(caught.value)


# ---------------- 2)+4) tray guard sub-reason / snapshot ----------------

def _tray_app(monkeypatch, tmp_path, observations, logs):
    import campus_network as network
    import campus_reconnect_tray as tray
    from tests.unit.test_v05_dual_path_integration import WIFI_IF, snapshot
    from tools import netdiag
    snap = snapshot(eth=network.HealthState.INTERNET_UNREACHABLE,
                    wifi=network.HealthState.INTERNET_UNREACHABLE,
                    egress_if=WIFI_IF)
    adapter = NS(if_index=WIFI_IF, name=snap.wifi.interface,
                 media="wifi", virtual=False, mac="10:11:12:13:14:15")
    report = NS(adapters=[adapter], default_routes=[])
    repairs = []
    state = {"observations": list(observations), "collect_requests": 0}

    def observe(now):
        # _observe_snapshot requests a fresh collection (non-blocking);
        # observe() alone would keep serving the untrusted cache.
        state["collect_requests"] += 1
        trusted = state["observations"].pop(0) \
            if state["observations"] else True
        return NS(trusted=trusted, snapshot=snap,
                  reason="" if trusted else "stale",
                  detail="" if trusted else "已 120s", mode="REFUSED")

    class ScopedTransport:
        interface_bound = True
        if_index = WIFI_IF
        source_ip = snap.wifi.source_ip

        def bind_session(self, bound):
            return True

    app = NS(
        get_config=lambda: {"standby_session_reset_enabled": True,
                            "portal_disconnect_relogin_enabled": True,
                            "ssid": "SNNU"},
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
               warning=lambda *a: None),
    )
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray, "direct_session",
                        lambda: nullcontext(NS()))
    monkeypatch.setattr(tray, "get_credentials", lambda: ("123456", "pw"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(engine, "_wifi_source_ip",
                        lambda *a: snap.wifi.source_ip)
    monkeypatch.setattr(engine, "wifi_state", lambda *a: ("SNNU", "x"))
    monkeypatch.setattr(network, "_interface_dns",
                        lambda *a: snap.wifi.dns_servers)
    monkeypatch.setattr(network, "WindowsProbeEngine",
                        lambda **kw: NS(for_interface=lambda *a:
                                        ScopedTransport()))
    monkeypatch.setattr(network.NetworkObserver, "route_lookup",
                        lambda self, target: NS(if_index=WIFI_IF))
    monkeypatch.setattr(netdiag, "collect_health", lambda r: report)
    monkeypatch.setattr("campus_hot_standby._check_safe_remote",
                        lambda *a: True)
    return tray, app, repairs, state


def test_snapshot_untrusted_requests_recollect_and_logs_reason(
        monkeypatch, tmp_path):
    logs = []
    tray, app, repairs, state = _tray_app(
        monkeypatch, tmp_path, observations=[False], logs=logs)
    outcome = tray.TrayApp._reset_degraded_wifi_session(app, degraded())
    # v0.13.25：等待超期仍 stale ⇒ 采集未就绪（短退避不计惩罚），
    # 不再返回 None 让控制器按挡回计惩罚/停放。
    assert outcome.error == "E_COLLECT_NOT_READY" and repairs == []
    assert "stale" in outcome.detail
    assert state["collect_requests"] >= 1
    assert any("采集未就绪" in line and "stale" in line for line in logs)
    assert not (tmp_path / "wireless-session-reset.json").exists()


def test_portal_post_guard_logs_subreason_and_no_journal(
        monkeypatch, tmp_path):
    # Trusted through identity/verification, untrusted at the
    # preflight POST guard: sub-reason logged, POST never sent,
    # journal never reserved (no 6 h cooldown).
    logs = []
    tray, app, repairs, _state = _tray_app(
        monkeypatch, tmp_path,
        observations=[True, True, False], logs=logs)
    import campus_session_reset as sreset
    monkeypatch.setattr(
        sreset, "reset_wireless_session",
        lambda **kw: kw["relogin"]() if kw["preflight"]() else None)
    outcome = tray.TrayApp._reset_degraded_wifi_session(app, degraded())
    # Preflight passed, snapshot went untrusted before relogin:
    # guard blocks with sub-reason, repair/POST never runs.
    # stale 属采集未就绪：短退避不计惩罚（v0.13.25），子原因仍留痕。
    assert outcome.error == "E_COLLECT_NOT_READY" and repairs == []
    assert "网络快照不可信" in outcome.detail
    assert any("portal_post_guard 挡回" in line
               and "网络快照不可信" in line for line in logs)
    assert not (tmp_path / "wireless-session-reset.json").exists()


# ---------------- full-chain fault injection ----------------

def _controller(tmp_path, *, recheck, disconnect, logs, now):
    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=lambda: degraded(), reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=recheck, disconnect_relogin=disconnect)
    return RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append,
        policy=RecoveryPolicy(manage_system_proxy=False,
                              repair_retry_delay=180.0))


def test_full_chain_ghost_guard_blocked_retry_then_verified(
        monkeypatch, tmp_path):
    """假死 -> 第一档 guard 失败（快照不可信）不耗冷却 -> 分级重试
    成功 -> 公网验证通过。全离线、自包含、默认开。"""
    reset, _session, args, calls = setup_reset(monkeypatch, tmp_path)
    now = [1000.0]
    logs = []
    attempts = {"n": 0}

    def relogin():
        attempts["n"] += 1
        if attempts["n"] == 1:
            # Race: preflight passed, POST guard blocks at send time.
            return NS(ok=False, error="E_POST_GUARD_BLOCKED",
                      detail="安全复核未通过：网络快照不可信（stale）")
        return NS(ok=True, repair=RepairResult(network_ok=True,
                                               auth_ok=True))

    def recheck():
        # Real journal logic drives the cooldown, not a stub.
        result = reset(**dict(args, clock=lambda: now[0],
                              relogin=relogin, log=logs.append,
                              preflight=lambda: attempts["n"] >= 0))
        if result is None:
            return None
        if getattr(result, "error", None) == "E_POST_GUARD_BLOCKED":
            return degraded(no_login_sent=True,
                            error_code="E_POST_GUARD_BLOCKED")
        return result.repair

    disconnects = []
    controller = _controller(
        tmp_path, recheck=recheck, logs=logs, now=now,
        disconnect=lambda: disconnects.append(1) or degraded())
    for _ in range(6):
        controller._repair(now[0])
        now[0] += 200
        if controller._degraded_blocked == 0 and attempts["n"] >= 2:
            break
    assert attempts["n"] == 2                    # blocked once, retried
    assert disconnects == []                     # tier two never unlocked
    assert any("POST 未发出" in line for line in logs)
    journal = json.loads(args["journal"].read_text(encoding="utf-8"))
    assert journal["stage"] == "finished"        # verified success


def test_full_chain_executed_tier1_then_tier2_then_verified(tmp_path):
    """第一档真的发出但仍假死 -> 第二档断开重登 -> 验证通过；
    guard 挡回的第二档不消耗唯一机会。"""
    now = [1000.0]
    logs = []
    tier2 = {"n": 0}

    def disconnect():
        tier2["n"] += 1
        if tier2["n"] == 1:
            return degraded(error_code="E_POST_GUARD_BLOCKED")
        return RepairResult(network_ok=True, auth_ok=True,
                            no_login_sent=False)

    controller = _controller(
        tmp_path, logs=logs, now=now,
        recheck=lambda: degraded(no_login_sent=False),
        disconnect=disconnect)
    for _ in range(12):
        controller._repair(now[0])
        now[0] += 200
        if tier2["n"] >= 2:
            break
    assert tier2["n"] == 2                       # blocked once, retried
    assert any("第二档结果：已提交登录" in line for line in logs)
    assert any("挡回" in line for line in logs)


def test_defaults_on_for_self_contained_recovery():
    import campus_reconnect_tray as tray
    assert tray.DEFAULT_CONFIG["standby_session_reset_enabled"] is True
    assert tray.DEFAULT_CONFIG["portal_disconnect_relogin_enabled"] is True
    assert RecoveryPolicy().degraded_disconnect_enabled is True
