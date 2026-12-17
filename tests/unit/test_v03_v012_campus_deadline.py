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
