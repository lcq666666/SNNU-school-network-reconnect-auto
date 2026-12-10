from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from threading import Event
from unittest.mock import Mock

import pytest

import campus_reconnect_tray as tray
from campus_core import RepairResult
from campus_resilience import RepairDeferred
from tests.unit.test_v11_recovery_policy import make_controller
from tools import netdiag


def test_empty_routes_and_failed_query_are_distinct(fake_runner):
    responses = {name: '[]' for name in netdiag.COMMANDS}
    responses['default_routes'] = (0, '', '')
    fake_runner.responses.update(responses)
    assert netdiag.collect_health(fake_runner).default_routes == []
    responses['default_routes'] = (1, '', 'TimeoutExpired: diagnostic')
    fake_runner.responses.update(responses)
    with pytest.raises(RuntimeError, match='default_routes.*查询超时'):
        netdiag.collect_health(fake_runner)


def test_unknown_network_allows_only_scoped_wifi_with_bounded_retries(tmp_path):
    controller, calls, status = make_controller(tmp_path, online=None)
    action = Mock(side_effect=[RepairDeferred('DHCP'), 'Portal checked'])
    controller.ops.wifi_only_repair = action
    controller.tick(1000, allow_reboot=True)
    controller.tick(1029, allow_reboot=True)
    action.assert_not_called()
    controller.tick(1030, allow_reboot=True)
    controller.tick(1044, allow_reboot=True)
    assert action.call_count == 1
    controller.tick(1045, allow_reboot=True)
    controller.tick(1200, allow_reboot=True)
    assert action.call_count == 2
    assert calls == []
    assert controller.last_network is None and controller.last_uu is None
    status.update(online=True, uu=True)
    controller.tick(1300, allow_reboot=True)
    assert action.call_count == 2
    assert calls == []


def test_wifi_only_recovery_respects_recent_normal_auth(tmp_path):
    controller, calls, status = make_controller(tmp_path, online=False)
    controller.policy = replace(controller.policy, manage_system_proxy=False)
    controller.ops.network_repair = Mock(return_value=(False, 'offline'))
    action = Mock(return_value='checked')
    controller.ops.wifi_only_repair = action
    for tick in (1000, 1030, 1090):
        controller.tick(tick)
    assert calls == ['repair']
    status['online'] = None
    for tick in (1100, 1130, 1269):
        controller.tick(tick)
    action.assert_not_called()
    controller.tick(1270)
    action.assert_called_once()


@pytest.mark.parametrize('ssid,state,ip,expected', [
    (None, '已断开', None, 'connect'),
    (None, 'error', None, None),
    ('Other Wi-Fi', 'connected', '10.0.0.2', None),
    ('SNNU', 'connected', '169.254.1.2', 'renew'),
    ('SNNU', 'connected', '10.0.0.2', 'portal'),
])
def test_wifi_only_repair_uses_confirmed_interface(monkeypatch, ssid, state, ip, expected):
    adapter = SimpleNamespace(if_index=7, name='WLAN', virtual=False,
                              media='wifi', category='physical-wifi')
    report = SimpleNamespace(adapters=[adapter], ip_addresses=[
        {'if_index': 7, 'address_family': 'IPv4', 'ip_address': ip},
    ])
    monkeypatch.setattr(netdiag, 'collect_wifi_binding', Mock(return_value=report))
    monkeypatch.setattr(tray.engine, '_load_adapters_config', lambda: {})
    monkeypatch.setattr(tray, 'wifi_state', Mock(return_value=(ssid, state)))
    connect = Mock(return_value=True)
    renew = Mock(return_value=True)
    monkeypatch.setattr(tray, 'wifi_reconnect', connect)
    monkeypatch.setattr(tray, 'wifi_renew', renew)
    repaired = RepairResult(auth_ok=True, network_ok=True)
    app = SimpleNamespace(get_config=lambda: {'profile': 'saved'}, log=Mock(),
                          _repair_standby_wifi=Mock(return_value=SimpleNamespace(repair=repaired)))
    if expected == 'portal':
        assert tray.TrayApp._repair_lifeline_wifi(app, wifi_only=True) is repaired
        args, kwargs = app._repair_standby_wifi.call_args
        assert vars(args[0]) == {'interface': 'WLAN', 'if_index': 7, 'source_ip': ip}
        assert kwargs == {'standby': False, 'reconnect_wifi': False}
    else:
        with pytest.raises(RepairDeferred):
            tray.TrayApp._repair_lifeline_wifi(app, wifi_only=True)
        app._repair_standby_wifi.assert_not_called()
    if expected == 'connect':
        connect.assert_called_once_with('SNNU', app.log, profile='saved', interface='WLAN')
    else:
        connect.assert_not_called()
    if expected == 'renew':
        renew.assert_called_once_with('WLAN', app.log)
    else:
        renew.assert_not_called()


@pytest.mark.parametrize('system_online', [True, False])
def test_tray_reaches_scoped_auth_after_repeated_missing_routes(monkeypatch, tmp_path, system_online):
    now = [1000.0]
    app = SimpleNamespace(
        get_config=lambda: {'lifeline_enabled': True, 'lifeline_reboot_enabled': True},
        _lifeline_busy=Event(), _repair_busy=Event(), _lifeline_next=0, _lifeline=None,
        _active_role_hint=lambda: 'wifi',
        _observe_snapshot=Mock(side_effect=RuntimeError('default_routes')),
        _automatic_setup_armed=False, _cancelled=lambda: False,
        _repair_lifeline_wifi=Mock(return_value=RepairResult(auth_ok=True, network_ok=True)),
        _recover_authenticated_degraded_wifi=lambda result: result,
        set_state=Mock(), log=Mock(),
    )
    app._verify_lifeline_paths = tray.TrayApp._verify_lifeline_paths.__get__(app)
    monkeypatch.setattr(tray, 'direct_session', lambda: nullcontext(object()))
    monkeypatch.setattr(tray, 'verify_internet', lambda *a, **kw: (system_online, 'test'))
    monkeypatch.setattr(tray, 'data_directory', lambda: tmp_path)
    monkeypatch.setattr(tray.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(tray.TrayApp, '_observe_lifeline_uu', lambda _app: None)
    monkeypatch.setattr(tray.threading, 'Thread', lambda *, target, **kw: SimpleNamespace(start=target))
    from campus_resilience import RecoveryController
    original_tick = RecoveryController.tick
    monkeypatch.setattr(RecoveryController, 'tick',
                        lambda self, **kw: original_tick(self, now=now[0], **kw))
    for moment in (1000.0, 1010.0, 1020.0, 1030.0):
        now[0] = moment
        tray.TrayApp._lifeline_tick(app)
    if system_online:
        app._repair_lifeline_wifi.assert_not_called()
    else:
        app._repair_lifeline_wifi.assert_called_once_with(wifi_only=True)
        assert app._lifeline.last_network is None



def test_positive_physical_evidence_does_not_authorize_wifi_only_repair(monkeypatch):
    from campus_reconnect import PathVerificationResult

    monkeypatch.setattr(tray, 'direct_session', lambda: nullcontext(object()))
    monkeypatch.setattr(tray, 'verify_internet', lambda *a, **kw: (False, 'test'))
    verifier = SimpleNamespace(verify=lambda request: PathVerificationResult(True))
    app = SimpleNamespace(_build_path_verifier=lambda: verifier, log=Mock())
    fallback = Mock()
    assert tray.TrayApp._verify_lifeline_paths(
        app, SimpleNamespace(role='ethernet'), None, on_missing_evidence=fallback) is None
    fallback.assert_not_called()
