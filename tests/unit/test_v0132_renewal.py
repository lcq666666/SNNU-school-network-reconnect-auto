"""Replay the four slow Portal checks from Dec 18 with no network or process access."""
import pytest

from campus_recovery_deadline import CampusDeadlineExpired, seconds_left
from campus_resilience import CampusRecoveryWindow
from tests.unit.test_v097_session_reset import setup_reset


@pytest.mark.parametrize("elapsed", [43, 48, 51, 54])
def test_slow_confirmed_session_reaches_bound_login(monkeypatch, tmp_path, elapsed):
    now = [0]
    window = CampusRecoveryWindow(clock=lambda: now[0])
    reset, session, args, calls = setup_reset(monkeypatch, tmp_path)
    from types import SimpleNamespace
    from unittest.mock import Mock
    from campus_core import PortalStatus, RepairResult
    from campus_reconnect_tray import TrayApp

    def renew(result):
        now[0] = elapsed
        assert seconds_left() == 180 - elapsed
        restored = reset(**args)
        assert reset(**args) .error == "E_SESSION_RESET_COOLDOWN"
        return restored

    app = SimpleNamespace(get_config=lambda: dict(standby_session_reset_enabled=True),
                          log=Mock(), _recover_authenticated_degraded_wifi=renew)
    with window.scope():
        now[0] = 13
        result = RepairResult(auth_ok=True, network_ok=False,
                              status=PortalStatus.AUTHENTICATED_DEGRADED)
        assert TrayApp._renew_lifeline_session(app, window, result) == "restored"
    assert calls == ["login"]
    assert [c["url"].split("/")[-1].split("?")[0] for c in session.calls] == [
        "userstatus.jsp", "auth_my_state.php"]


@pytest.mark.parametrize("enabled,backups,total", [
    (False, [], 45), (True, ["backup"], 45), (True, [], 180),
])
def test_rechecks_cannot_extend_again_or_resurrect_expired_attempt(enabled, backups, total):
    now = [100]
    cfg = dict(standby_session_reset_enabled=enabled, failover_mode="AUTO",
               auto_switch_authorized=True, backup_wifi_profiles=backups)
    window = CampusRecoveryWindow(clock=lambda: now[0])
    with window.scope():
        assert seconds_left() == 45
        for elapsed in (10, 20, 40):
            now[0] = 100 + elapsed
            with window.renewal_scope(cfg):
                assert seconds_left() == total - elapsed
    now[0] = 100 + total
    with pytest.raises(CampusDeadlineExpired):
        window.renewal_scope(cfg)
    window.clear()
    with window.scope():
        assert seconds_left() == 45


@pytest.mark.parametrize("elapsed,still_failed", [(168, True), (54, False)])
def test_no_logoff_without_time_or_after_recovery(monkeypatch, tmp_path, elapsed, still_failed):
    reset, session, args, calls = setup_reset(monkeypatch, tmp_path)
    args["primary_ready"] = lambda: still_failed
    now = [0]
    window = CampusRecoveryWindow(clock=lambda: now[0])
    with window.scope(), window.renewal_scope(dict(standby_session_reset_enabled=True)):
        now[0] = elapsed
        if still_failed:
            with pytest.raises(CampusDeadlineExpired):
                reset(**args)
        else:
            assert reset(**args) is None
    assert not args["journal"].exists() and not calls
    assert not any(c["url"].endswith("/logoff") for c in session.calls)
