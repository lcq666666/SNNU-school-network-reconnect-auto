from types import SimpleNamespace as Namespace
from unittest.mock import Mock

import pytest

from campus_resilience import LifelineRoutePolicy


def request(index, role="ethernet"):
    return Namespace(interface_index=index, source_ip="10.0.0.2", role=role)


def test_emergency_can_use_verified_wifi_when_ethernet_fails():
    policy = LifelineRoutePolicy()
    eth, wifi = request(9), request(12, "wifi")
    assert policy.choose(10, 9, False, {"wifi": wifi}, {"ethernet": eth}) is None
    assert policy.choose(20, 9, False, {"wifi": wifi}, {"ethernet": eth}) is None
    assert policy.choose(30, 9, False, {"wifi": wifi}, {"ethernet": eth}) == wifi


def test_a_bad_system_probe_does_not_authorize_switch_without_active_failure():
    policy = LifelineRoutePolicy()
    assert policy.choose(10, 9, False, {"wifi": request(12)}, {}) is None


def test_wired_failback_requires_stable_independent_checks():
    policy = LifelineRoutePolicy()
    eth = request(9)
    for now in (0, 30, 60, 90):
        assert policy.choose(now, 12, True, {"ethernet": eth}, {}) is None
    assert policy.choose(120, 12, True, {"ethernet": eth}, {}) == eth
    policy.note_attempt(120)
    assert policy.choose(121, 12, True, {"ethernet": eth}, {}) is None


def test_address_change_restarts_stability_clock():
    policy = LifelineRoutePolicy()
    eth = request(9)
    for now in (0, 30, 60, 90):
        assert policy.choose(now, 12, True, {"ethernet": eth}, {}) is None
    eth.source_ip = "10.0.0.8"
    assert policy.choose(120, 12, True, {"ethernet": eth}, {}) is None


@pytest.mark.parametrize("authorized,expected", [(True, True), (False, None)])
def test_verified_wifi_with_broken_system_route_uses_authorized_callback(authorized, expected, monkeypatch):
    from contextlib import nullcontext

    import campus_reconnect_tray as tray
    from campus_reconnect import PathVerificationResult, ProbeResult

    eth, wifi = request(9), request(12, "wifi")
    failed = ProbeResult(False)
    app = Namespace(
        _build_path_verifier=lambda: Namespace(verify=lambda target: (
            PathVerificationResult(False, gate_result=failed, cross_results=(failed, failed))
            if target == eth else PathVerificationResult(True))),
        _automatic_setup_armed=False, log=Mock(),
    )
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(None))
    monkeypatch.setattr(tray, "verify_internet", lambda *args, **kwargs: (False, "test"))
    choose = Mock(return_value=authorized)
    result = tray.TrayApp._verify_lifeline_paths(app, eth, wifi, on_routes=choose)
    assert result is expected
    choose.assert_called_once_with(False, {"wifi": wifi}, {"ethernet": eth})


def test_route_is_rolled_back_when_windows_selected_it_but_internet_fails():
    from campus_route_guard import RouteGuardError, RouteStatus
    from tests.unit.test_v03_p5_route_guard import ETH_IF, _guard, _ops

    ops = _ops()
    record = _guard(ops).apply("wifi", postcheck=lambda: (False, "公网未通过"))
    assert record.status is RouteStatus.ROLLED_BACK and record.rolled_back
    assert record.verification.ok
    assert record.error == RouteGuardError.PUBLIC_CHECK_FAILED.value
    assert ops.metrics[ETH_IF]["ipv4_metric"] == 10
