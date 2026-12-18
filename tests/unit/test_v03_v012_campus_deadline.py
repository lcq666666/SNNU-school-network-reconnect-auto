import pytest

from campus_recovery_deadline import (CampusDeadlineExpired, bounded_wait,
                                      campus_deadline, operation_timeout)
from campus_resilience import CampusRecoveryWindow


def test_bounded_work_cannot_reopen_window_and_stops_before_post():
    now = [100.0]
    window = CampusRecoveryWindow(clock=lambda: now[0])
    with window.scope():
        assert operation_timeout(60) == 45
    now[0] = 142.0
    with window.scope():
        assert operation_timeout(8) == 3
        with pytest.raises(CampusDeadlineExpired):
            operation_timeout(1, reserve=4)
    now[0] = 145.0
    with pytest.raises(CampusDeadlineExpired), window.scope():
        operation_timeout(1)
    assert window.exhausted
    window.clear()
    with window.scope():
        assert operation_timeout(60) == 45


def test_wait_uses_remaining_time_only():
    durations = []
    with campus_deadline(10, clock=lambda: 8):
        bounded_wait(durations.append, 20)
    assert durations == [2]


@pytest.mark.parametrize("backups,disabled,expected", [
    ([], [], True), (["A"], ["A"], True), (["A"], [], False),
])
def test_next_scheduled_retry_after_expiry(backups, disabled, expected):
    now = [0]
    window = CampusRecoveryWindow(clock=lambda: now[0])
    config = dict(backup_wifi_profiles=backups, backup_wifi_disabled=disabled,
                  auto_switch_authorized=True, failover_mode="AUTO")
    with window.scope():
        assert operation_timeout(60) == 45
    now[0] = 34
    window.prepare_retry(config)
    with window.scope():
        assert operation_timeout(60) == 11
    now[0] = 69
    window.prepare_retry(config)
    assert (not window.exhausted) == expected
    now[0] = 105
    window.prepare_retry(config)
    assert not window.exhausted


def test_portal_request_does_not_start_after_deadline(monkeypatch):
    import requests
    from campus_reconnect import direct_session

    seen = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: seen.append(k["timeout"]))
    with campus_deadline(120, clock=lambda: 118), direct_session() as session:
        session.post("http://example.invalid", timeout=(3, 8))
    with campus_deadline(120, clock=lambda: 120), direct_session() as session:
        with pytest.raises(CampusDeadlineExpired):
            session.post("http://example.invalid")
    assert seen[0].total == 2
    assert len(seen) == 1


def test_three_reliable_samples_are_required_for_auth(tmp_path):
    from dataclasses import replace
    from tests.unit.test_v11_recovery_policy import make_controller

    controller, calls, settings = make_controller(tmp_path)
    controller.policy = replace(controller.policy, confirmation_delay=0, failure_samples=3)
    controller.tick(1000)
    settings["online"] = None
    controller.tick(1001)
    settings["online"] = False
    controller.tick(1002)
    controller.tick(1003)
    assert not calls
    controller.tick(1004)
    assert calls == ["repair"]


def test_device_limit_is_retained_but_bounded_on_restart(tmp_path):
    from campus_resilience import read_device_limit
    path = tmp_path / "device-limit.json"
    path.write_text('{"retry_at": 1800}', encoding="utf8")
    assert read_device_limit(path, clock=lambda: 1500, monotonic=lambda: 20) == 320
    assert read_device_limit(path, clock=lambda: 2000, monotonic=lambda: 20) == 20
    assert read_device_limit(path, clock=lambda: 0, monotonic=lambda: 20) == 920
