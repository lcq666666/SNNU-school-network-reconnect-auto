"""Configuration and retry timing on the production lifeline paths."""
from dataclasses import replace
from unittest.mock import Mock

import pytest

import campus_reconnect_tray as tray
from campus_core import LoginOutcome, PortalStatus, RepairResult, load_config_text
from tests.unit.test_f14_repair_service import _run
from tests.unit.test_v11_recovery_policy import make_controller


def test_autologon_prompt_is_known_but_unknown_keys_stay_isolated():
    result = load_config_text('{"autologon_prompted": true, "typo": false}')
    assert result.unknown_keys == ("typo",)


@pytest.mark.parametrize("configured,expected", [(60, 180), (180, 180), (600, 600)])
def test_failover_uses_consistent_floor(configured, expected):
    app = tray.TrayApp.__new__(tray.TrayApp)
    app.config = {"cooldown": configured}
    assert app._failover_auth_cooldown() == expected
    assert not tray.FailoverPolicy(auth_cooldown=expected).validate()
    assert app._cooldown() == configured


def offline(tmp_path):
    controller, calls, status = make_controller(tmp_path)
    controller.policy = replace(controller.policy, repair_retry_delay=300,
                                manage_system_proxy=False, network_repair_delay=5)
    controller.state.update(stage="network_repair", outage_at=980)
    return controller, calls, status


@pytest.mark.parametrize("scenario,delay", [
    ("unreachable", 15), ("reused", 30), ("failed_post", 300),
    ("degraded_after_post", 300), ("password", 300), ("unknown", 300),
    ("captcha_form_unknown", 15)])
def test_only_proven_no_submit_can_retry_early(tmp_path, scenario, delay):
    controller, _, _ = offline(tmp_path)
    result = {
        "unreachable": _run(reachable=False)[0],
        "reused": _run(login=LoginOutcome(True, "existing", already_authenticated=True))[0],
        "failed_post": _run(login=LoginOutcome(False, "timeout", error_code="E_PORTAL_UNREACHABLE"))[0],
        "degraded_after_post": _run(login=LoginOutcome(True, "accepted"))[0],
        "password": RepairResult(needs_user=True, retryable=False, error_code="E_AUTH_REJECTED"),
        "unknown": RepairResult(),
        "captcha_form_unknown": RepairResult(
            detail="captcha form unavailable", status=PortalStatus.NEEDS_USER,
            error_code="E_AUTH_CAPTCHA", needs_user=True, no_login_sent=True),
    }[scenario]
    controller.ops.repair = Mock(return_value=result)
    controller.tick(1000)
    assert controller.state["next_action"] == 1000 + delay
    controller.tick(999 + delay)
    assert controller.ops.repair.call_count == 1
    controller.tick(1000 + delay)
    assert controller.ops.repair.call_count == 2


def test_repeat_outage_after_read_only_success(tmp_path):
    controller, _, status = offline(tmp_path)
    controller.ops.repair = Mock(return_value=_run(probe=(True, "healthy"))[0])
    controller.ops.network_repair = lambda: (True, "linked")
    controller.tick(1000)
    status.update(online=True, uu=True)
    controller.tick(1010)
    status["online"] = False
    for now in (1020, 1050, 1060):
        controller.tick(now)
    assert controller.ops.repair.call_count == 2


def test_independent_wifi_retries_prelogin_timeout(tmp_path):
    controller, _, status = offline(tmp_path)
    status["online"] = None
    controller.ops.wifi_only_repair = Mock(return_value=_run(reachable=False)[0])
    for now in (1000, 1030, 1044):
        controller.tick(now)
    assert controller.ops.wifi_only_repair.call_count == 1
    controller.tick(1045)
    assert controller.ops.wifi_only_repair.call_count == 2


def test_real_auth_cooldown_survives_brief_recovery(tmp_path):
    controller, _, status = offline(tmp_path)
    controller.ops.repair = Mock(return_value=RepairResult(
        network_ok=True, auth_ok=True, status=PortalStatus.ONLINE))
    controller.ops.network_repair = lambda: (True, "linked")
    controller.tick(1000)
    status.update(online=True, uu=True)
    controller.tick(1010)
    status["online"] = False
    for now in (1020, 1050, 1060, 1299):
        controller.tick(now)
    assert controller.ops.repair.call_count == 1
    controller.tick(1300)
    assert controller.ops.repair.call_count == 2


def test_already_connected_wifi_skips_empty_repair_cycle(tmp_path):
    controller, _, _ = offline(tmp_path)
    controller.state.update(stage="healthy", outage_at=None)
    controller.ops.network_repair = lambda: None
    controller.ops.repair = Mock(return_value=_run(reachable=False)[0])
    controller.tick(1000)
    controller.tick(1029)
    controller.ops.repair.assert_not_called()
    controller.tick(1030)
    controller.ops.repair.assert_called_once()
    assert controller.state["next_action"] == 1045


def test_relogin_during_degraded_check_starts_new_budget(tmp_path):
    # The repair round itself must not count as a submitted tier-1
    # renewal here: since v0.13.26 an auth-confirmed, public-unconfirmed
    # submitted result is tier-1 evidence that unlocks tier 2, so no
    # degraded recheck is scheduled after it (see the next test).  A
    # failed POST still schedules the recheck, and a relogin submitted
    # during that check restarts the POST budget from the relogin.
    controller, _, _ = offline(tmp_path)
    controller.ops.repair = Mock(return_value=_run(
        login=LoginOutcome(False, "timeout",
                           error_code="E_PORTAL_UNREACHABLE"))[0])
    controller.ops.recheck_degraded = Mock(return_value=RepairResult(auth_ok=True))
    controller.tick(1000)
    controller.tick(1030)
    controller.tick(1300)
    controller.ops.recheck_degraded.assert_called_once()
    controller.ops.repair.assert_called_once()
    assert controller.state["next_action"] == 1330


def test_submitted_degraded_counts_as_tier1_without_recheck(tmp_path):
    # v0.13.26: tier-1 already submitted, public access unconfirmed.
    # Scheduling the 30 s degraded recheck (and its budget restart)
    # would re-lock tier 2, so the round counts toward escalation
    # instead; without a disconnect tier the next repair still waits
    # the full POST spacing.
    controller, _, _ = offline(tmp_path)
    controller.ops.repair = Mock(return_value=_run(login=(True, "ok"))[0])
    controller.ops.recheck_degraded = Mock(return_value=RepairResult(auth_ok=True))
    controller.tick(1000)
    assert controller.state["next_action"] == 1300
    controller.tick(1030)
    controller.ops.recheck_degraded.assert_not_called()
    controller.ops.repair.assert_called_once()
    controller.tick(1300)
    assert controller.ops.repair.call_count == 2
    assert controller.state["next_action"] == 1600


def test_login_page_get_failure_is_not_post_timeout():
    import requests
    from campus_reconnect import portal_login_detailed
    session = Mock()
    session.get.side_effect = requests.Timeout()
    outcome = portal_login_detailed(session, "fake", "fake", "mobile", 8601, Mock())
    session.post.assert_not_called()
    assert _run(login=outcome)[0].no_login_sent
