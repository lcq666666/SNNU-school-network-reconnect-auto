"""v0.13.23 gate-deadlock fixes (2026-12-27 20:50 laptop incident).

Ghost session detected, L1 identity matched, TUN bypass worked, but
tier-one no-logout renewal was blocked twice by merged safety gates
and tier two stayed locked because tier one never executed: infinite
300 s backoff, manual recovery.  Fixes: tier-one gate grading, a
parked/alarm deadlock exit (never escalate a blocked low-risk tier
to disconnect), split gate-reason logs, and an unbound cross-target
re-probe so a single gate site failing through TUN no longer pins
the state at "collection failed".
"""
import sys
import types
from contextlib import nullcontext
from types import SimpleNamespace

for _name in ("pystray", "customtkinter"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

from campus_core import PortalStatus, RepairResult  # noqa: E402
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy  # noqa: E402


def degraded():
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=True, status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过")


def make_controller(tmp_path, *, recheck_result):
    calls = {"recheck": 0, "disconnect": 0}
    logs = []
    now = [1000.0]

    def recheck():
        calls["recheck"] += 1
        return recheck_result

    def disconnect():
        calls["disconnect"] += 1
        return degraded()

    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda value: None,
        repair=lambda: degraded(), reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=recheck, disconnect_relogin=disconnect)
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append,
        policy=RecoveryPolicy(manage_system_proxy=False,
                              repair_retry_delay=180.0))
    return controller, calls, logs, now


def test_blocked_tier1_retries_soon_then_parks_with_alarm(tmp_path):
    # v0.13.24: graded 60/180/300 backoff, then parked alarm with
    # *bounded* automatic retry (snapshot recovery must not need
    # remote/manual intervention), still never unlocking tier two.
    controller, calls, logs, now = make_controller(
        tmp_path, recheck_result=None)
    for _ in range(8):
        controller._repair(now[0])
        now[0] += 1000
    assert calls["disconnect"] == 0
    assert any("报警并停放观察" in line for line in logs)
    assert any("停放观察中" in line for line in logs)
    assert any("停放期满，自动重试第一档" in line for line in logs)
    assert calls["recheck"] >= 5


def test_parked_clears_when_network_recovers(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, recheck_result=None)
    for _ in range(5):
        controller._repair(now[0])
        now[0] += 1000
    assert controller._degraded_parked is True
    controller._reset_degraded_escalation()
    assert controller._degraded_parked is False
    assert controller._degraded_blocked == 0


def test_system_cross_reprobe_rescues_single_gate_failure(monkeypatch):
    import campus_reconnect_tray as tray
    from campus_reconnect import PathVerificationResult

    ethernet = SimpleNamespace(role="ethernet")
    wifi = SimpleNamespace(role="wifi")
    results = [PathVerificationResult(False, reliability="PROBE_UNRELIABLE"),
               PathVerificationResult(True)]
    probes = []

    def fake_verify(session, timeout=None, stop_on_failed_gate=False):
        probes.append(stop_on_failed_gate)
        # Gate-only probe fails (single site through TUN); the full
        # unbound probe with cross targets passes.
        return (False, "gate timeout") if stop_on_failed_gate else (True, "cross 3/3")

    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(object()))
    monkeypatch.setattr(tray, "verify_internet", fake_verify)
    app = SimpleNamespace(
        _build_path_verifier=lambda: SimpleNamespace(
            verify=lambda request: results.pop(0)),
        _automatic_setup_armed=False,
        log=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    assert tray.TrayApp._verify_lifeline_paths(app, ethernet, wifi) is True
    assert probes == [True, False]


def test_system_all_fail_still_unconfirmed(monkeypatch):
    import campus_reconnect_tray as tray
    from campus_reconnect import PathVerificationResult

    ethernet = SimpleNamespace(role="ethernet")
    wifi = SimpleNamespace(role="wifi")
    results = [PathVerificationResult(False, reliability="PROBE_UNRELIABLE"),
               PathVerificationResult(True)]
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(object()))
    monkeypatch.setattr(tray, "verify_internet",
                        lambda *a, **kw: (False, "all fail"))
    app = SimpleNamespace(
        _build_path_verifier=lambda: SimpleNamespace(
            verify=lambda request: results.pop(0)),
        _automatic_setup_armed=False,
        log=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    assert tray.TrayApp._verify_lifeline_paths(app, ethernet, wifi) is None
