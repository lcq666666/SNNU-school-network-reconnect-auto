"""v0.13.14 guard false-positive fixes: launch grace + heartbeat publisher."""
import threading

import campus_reconnect_tray as tray
import campus_task_guard as guard


def test_guard_launch_grace_suppresses_duplicate_launch(tmp_path):
    calls = []
    clock = [1000.0]
    guard.write_heartbeat(tmp_path / guard.HEARTBEAT_FILE, active=True, now=0.0)
    supervisor = guard.GuardSupervisor(
        lambda: calls.append("launch"),
        heartbeat=tmp_path / guard.HEARTBEAT_FILE,
        clock=lambda: clock[0], stale_after=45, launch_grace=120)
    assert supervisor.check_once().action == "launched"
    clock[0] += 30
    assert supervisor.check_once().action == "starting"
    clock[0] += 60
    assert supervisor.check_once().action == "starting"
    assert calls == ["launch"]
    clock[0] += 31  # past grace, heartbeat still stale -> launch again
    assert supervisor.check_once().action == "launched"
    assert calls == ["launch", "launch"]


def test_guard_grace_does_not_block_healthy_or_stopped(tmp_path):
    path = tmp_path / guard.HEARTBEAT_FILE
    clock = [1000.0]
    guard.write_heartbeat(path, active=True, now=0.0)
    supervisor = guard.GuardSupervisor(
        lambda: None, heartbeat=path, clock=lambda: clock[0],
        stale_after=45, launch_grace=120)
    assert supervisor.check_once().action == "launched"
    guard.write_heartbeat(path, active=True, now=clock[0])
    assert supervisor.check_once().action == "healthy"
    guard.write_heartbeat(path, active=False, now=clock[0])
    assert supervisor.check_once().action == "stopped"


def _bare_app(monkeypatch):
    app = object.__new__(tray.TrayApp)
    app.stop_event = threading.Event()
    app.config = {}
    app._heartbeat = 1000.0
    app._external_heartbeat_at = 0.0
    writes = []
    monkeypatch.setattr(
        tray, "write_heartbeat",
        lambda **kw: writes.append(kw))
    return app, writes


def test_publisher_renews_while_worker_progressed_recently(monkeypatch):
    app, writes = _bare_app(monkeypatch)
    # Worker iteration running for 120s (long collection): still publish.
    assert app._heartbeat_publish_once(now_monotonic=1120.0) is True
    assert len(writes) == 1 and writes[0]["active"] is True


def test_publisher_stops_when_worker_truly_stuck(monkeypatch):
    app, writes = _bare_app(monkeypatch)
    age = tray.HEARTBEAT_PUBLISH_MAX_WORKER_AGE + 1
    assert app._heartbeat_publish_once(now_monotonic=1000.0 + age) is False
    assert writes == []


def test_publisher_idle_before_worker_start_and_after_stop(monkeypatch):
    app, writes = _bare_app(monkeypatch)
    app._heartbeat = 0.0
    assert app._heartbeat_publish_once(now_monotonic=1000.0) is False
    app._heartbeat = 1000.0
    app.stop_event.set()
    assert app._heartbeat_publish_once(now_monotonic=1010.0) is False
    assert writes == []
