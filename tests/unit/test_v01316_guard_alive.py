"""v0.13.16 guard alive recheck: never kill a live tray process early.

2026-12-26 13:29 soak: degraded round stacked several 25s PowerShell
timeouts, heartbeat went stale 68.5s and the guard killed a live process.
"""
import campus_task_guard as guard


def _supervisor(tmp_path, clock, calls, alive, logs=None, retire=None):
    path = tmp_path / guard.HEARTBEAT_FILE
    guard.write_heartbeat(path, active=True, pid=4242, now=1000.0)
    return guard.GuardSupervisor(
        lambda: calls.append("launch"), heartbeat=path,
        clock=lambda: clock[0], stale_after=45, launch_grace=0,
        retire=retire, alive_check=alive,
        alive_stale_limit=600, log=(logs.append if logs is not None else None))


def test_alive_stale_process_is_not_launched_or_retired(tmp_path):
    clock, calls, logs, retired = [1100.0], [], [], []
    sup = _supervisor(tmp_path, clock, calls, lambda rec: True, logs,
                      retire=lambda rec: retired.append(rec) or True)
    for _ in range(5):  # age 100..160s, well past 45s stale threshold
        status = sup.check_once()
        assert status.action == "alive_stale"
        clock[0] += 15
    assert calls == [] and retired == []
    assert len(logs) == 1 and "仍存活" in logs[0]  # warn once per episode


def test_alive_but_stale_past_limit_is_retired_and_launched(tmp_path):
    clock, calls, retired = [1700.0], [], []  # age 700s > 600s limit
    sup = _supervisor(tmp_path, clock, calls, lambda rec: True,
                      retire=lambda rec: retired.append(rec) or True)
    assert sup.check_once().action == "launched"
    assert calls == ["launch"] and len(retired) == 1


def test_dead_process_launched_immediately(tmp_path):
    clock, calls = [1100.0], []
    sup = _supervisor(tmp_path, clock, calls, lambda rec: False)
    assert sup.check_once().action == "launched"
    assert calls == ["launch"]


def test_alive_check_failure_falls_back_to_launch(tmp_path):
    clock, calls = [1100.0], []

    def boom(rec):
        raise OSError("probe failed")

    sup = _supervisor(tmp_path, clock, calls, boom)
    assert sup.check_once().action == "launched"
    assert calls == ["launch"]


def test_alive_stale_recovers_to_healthy_without_restart(tmp_path):
    clock, calls = [1100.0], []
    sup = _supervisor(tmp_path, clock, calls, lambda rec: True)
    assert sup.check_once().action == "alive_stale"
    guard.write_heartbeat(tmp_path / guard.HEARTBEAT_FILE, active=True,
                          pid=4242, now=clock[0])
    assert sup.check_once().action == "healthy"
    assert calls == [] and sup.restarts == []
