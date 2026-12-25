"""Portal stale-session escalation (v0.13.11).

2026-12-25 15:10 on the second laptop: Portal kept reporting the account
online while public probes failed, and four consecutive rounds were
check-only ("仅检查，未提交登录") until the network healed itself after
~3m52s.  After two consecutive degraded check-only rounds the controller
must escalate once per outage to the verified session renewal, then back
off instead of looping every ~30 s.
"""
from campus_core import PortalStatus, RepairResult
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy


def degraded():
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=True, status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过")


def make_controller(tmp_path, *, repair_results, recheck_result=None):
    calls = {"repair": 0, "recheck": 0}
    logs = []
    now = [1000.0]
    results = list(repair_results)

    def repair():
        calls["repair"] += 1
        return results.pop(0) if len(results) > 1 else results[0]

    def recheck():
        calls["recheck"] += 1
        return recheck_result

    ops = RecoveryOps(
        network_ok=lambda: False,
        uu_ok=lambda: None,
        restart_uu=lambda: False,
        proxy_snapshot=lambda: None,
        proxy_disable=lambda: None,
        proxy_restore=lambda value: None,
        repair=repair,
        reboot_ready=lambda: False,
        reboot=lambda: None,
        cancel_reboot=lambda: None,
        recheck_degraded=recheck,
    )
    policy = RecoveryPolicy(manage_system_proxy=False, repair_retry_delay=180.0)
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append, policy=policy)
    return controller, calls, logs, now


def test_first_degraded_round_does_not_escalate(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded()])
    assert controller._repair(now[0]) is False
    assert calls["recheck"] == 0
    # Short check-only retry is preserved for the first round.
    assert controller.state["next_action"] == now[0] + 30.0
    assert any("连续第 1/2 轮" in line for line in logs)


def test_second_degraded_round_escalates_and_backs_off(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded()], recheck_result=degraded())
    controller._repair(now[0])
    now[0] += 31
    assert controller._repair(now[0]) is False
    assert calls["recheck"] == 1
    # Still no login sent: back off to the escalation interval, and do
    # not schedule the 30 s degraded recheck loop any more.
    assert controller.state["next_action"] == now[0] + 300.0
    assert controller._next_degraded_check is None
    assert any("升级为核验后无注销重认证" in line for line in logs)
    assert any("退避 300 秒" in line for line in logs)


def test_escalation_only_once_per_outage(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded()], recheck_result=degraded())
    controller._repair(now[0])
    now[0] += 31
    controller._repair(now[0])
    now[0] += 301
    controller._repair(now[0])
    assert calls["recheck"] == 1
    assert controller.state["next_action"] == now[0] + 300.0


def test_escalation_login_sent_uses_normal_retry(tmp_path):
    renewed = RepairResult(
        network_ok=False, auth_ok=True, no_login_sent=False,
        detail="登录已提交，公网待复核")
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded()], recheck_result=renewed)
    controller._repair(now[0])
    now[0] += 31
    assert controller._repair(now[0]) is False
    assert calls["recheck"] == 1
    assert any("升级结果：已提交登录" in line for line in logs)


def test_recovery_resets_degraded_counter(tmp_path):
    online = RepairResult(network_ok=True, auth_ok=True, detail="公网已恢复")
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded(), online, degraded(), degraded()],
        recheck_result=degraded())
    controller._repair(now[0])          # degraded round 1
    now[0] += 31
    assert controller._repair(now[0]) is True   # recovered -> reset
    now[0] += 181
    controller._repair(now[0])          # degraded round 1 again
    assert calls["recheck"] == 0
    now[0] += 31
    controller._repair(now[0])          # degraded round 2 -> escalate
    assert calls["recheck"] == 1


def test_non_degraded_failure_resets_counter(tmp_path):
    other = RepairResult(network_ok=False, auth_ok=False, no_login_sent=True,
                         detail="Portal 登录页不可达")
    controller, calls, logs, now = make_controller(
        tmp_path, repair_results=[degraded(), other, degraded()],
        recheck_result=degraded())
    controller._repair(now[0])
    now[0] += 31
    controller._repair(now[0])
    now[0] += 31
    controller._repair(now[0])
    assert calls["recheck"] == 0

