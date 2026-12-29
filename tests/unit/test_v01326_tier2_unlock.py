"""v0.13.26 four-root-cause: tier1 submitted, public unconfirmed.

2026-12-29: reserve=15s vs probe sleeps 3+5+8 -> deadline expired was
reported as STOPPING/network_ok=None, and resilience reset degraded
escalation, locking tier2 forever.  Both layers are covered here.
"""
from campus_core import PortalStatus, RepairResult
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy


def _controller(tmp_path, repair, disconnect, logs, now):
    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=repair, reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=None, disconnect_relogin=disconnect)
    return RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append,
        policy=RecoveryPolicy(manage_system_proxy=False,
                              repair_retry_delay=180.0))


def _submitted(network_ok):
    return RepairResult(
        network_ok=network_ok, auth_ok=True, no_login_sent=False,
        status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已认证，公网复核未完成")


def test_submitted_tier1_unconfirmed_unlocks_tier2(tmp_path):
    for network_ok in (None, False):
        now, logs, tier2 = [1000.0], [], {"n": 0}

        def disconnect():
            tier2["n"] += 1
            return RepairResult(network_ok=True, auth_ok=True,
                                no_login_sent=False)

        controller = _controller(
            tmp_path, repair=lambda: _submitted(network_ok),
            disconnect=disconnect, logs=logs, now=now)
        for _ in range(6):
            controller._repair(now[0])
            now[0] += 200
            if tier2["n"]:
                break
        assert tier2["n"] == 1, (network_ok, logs)
        assert any("第一档已提交登录" in line for line in logs)


def test_reserve_covers_probe_delays():
    import inspect

    import campus_session_reset as reset
    source = inspect.getsource(reset.reset_wireless_session)
    assert "reserve=55 if disconnect_first else 40" in source
    assert "reserve=50 if disconnect_first else 40" in source
