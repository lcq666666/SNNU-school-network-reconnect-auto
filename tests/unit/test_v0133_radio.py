"""No Windows writes, network, credentials, or real timers."""
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import campus_reconnect_tray as tray
import campus_wifi_radio as radio
from campus_core import RepairResult
from campus_resilience import RepairDeferred
from tools import netdiag


@pytest.fixture
def setup(monkeypatch):
    cfg = dict(auto_wifi_radio_enabled=True, lifeline_enabled=True, ssid="SNNU",
               allow_manual_proxy_recovery=False)
    app = NS(get_config=lambda: cfg.copy(), log=Mock(), _cancelled=lambda: False)
    wifi = NS(name="WLAN", if_index=17, category="physical-wifi", virtual=False,
              media="wifi", guid="expected")
    rows = {0: (2, 1), 1: (2, 1)}
    def enable(i):
        rows[i] = (1, 1)
    setter = Mock(side_effect=enable)
    monkeypatch.setattr(radio, "airplane_off", lambda: True)
    monkeypatch.setattr(radio, "wlan", lambda guid: nullcontext((
        lambda: [(i, *state) for i, state in rows.items()], setter)))
    return cfg, app, wifi, rows, setter


def test_radio_binary_layout():
    assert radio.decode(bytes(radio.DWORD(2)) + bytes(radio.Phy(2, 2, 1))
                        + bytes(radio.Phy(4, 1, 1))) == [(2, 2, 1), (4, 1, 1)]
    for bad in (b"", bytes(radio.DWORD(65)), bytes(radio.DWORD(2)) + bytes(12),
                bytes(radio.DWORD(2)) + bytes(24)):
        with pytest.raises(ValueError):
            radio.decode(bad)


@pytest.mark.parametrize("block", ["airplane", "disabled", "paused", "guard_off", "virtual",
                                   "hardware", "unknown", "wrong_interface", "cancelled", "on"])
def test_no_unwanted_radio_writes(monkeypatch, setup, block):
    cfg, app, wifi, rows, setter = setup
    if block == "airplane":
        monkeypatch.setattr(radio, "airplane_off", lambda: False)
    elif block == "disabled":
        cfg["auto_wifi_radio_enabled"] = False
    elif block == "guard_off":
        cfg["lifeline_enabled"] = False
    elif block == "paused":
        cfg["paused"] = True
    elif block == "cancelled":
        app._cancelled = lambda: True
    elif block == "virtual":
        wifi.virtual = True
    elif block == "hardware":
        rows[1] = (2, 2)
    elif block == "unknown":
        rows[1] = (0, 1)
    elif block == "wrong_interface":
        cfg["interface"] = "other"
    else:
        rows.update({0: (1, 1), 1: (1, 1)})
    try:
        assert not radio.ensure_radio(app, wifi)
    except RepairDeferred:
        pass
    setter.assert_not_called()


@pytest.mark.parametrize("denied", [True, False])
def test_refusal_or_missing_readback_is_not_success(setup, denied):
    _, app, wifi, _, setter = setup
    setter.side_effect = PermissionError(5, "denied") if denied else None
    with pytest.raises(RepairDeferred):
        radio.ensure_radio(app, wifi, clock=lambda: 10, pause=lambda _: None)
    setter.reset_mock()
    with pytest.raises(RepairDeferred, match="冷却"):
        radio.ensure_radio(app, wifi, clock=lambda: 30, pause=lambda _: None)
    setter.assert_not_called()


@pytest.mark.parametrize("case", ["normal", "other", "no_profile", "dhcp", "changed", "already", "no_public"])
def test_radio_to_fresh_auth_binding(setup, monkeypatch, case):
    cfg, app, wifi, rows, setter = setup
    def report(adapter, ip):
        return NS(adapters=[adapter], ip_addresses=[
            dict(if_index=17, address_family="IPv4", ip_address=ip)])
    fresh = NS(**vars(wifi))
    if case == "changed":
        fresh.guid = "changed"
    monkeypatch.setattr(netdiag, "collect_wifi_binding", Mock(side_effect=[
        report(wifi, None), report(fresh, "10.0.0.7")]))
    monkeypatch.setattr(tray.engine, "_load_adapters_config", lambda: {})
    linked = [False]
    def state(interface):
        assert interface == "WLAN"
        if rows[0][0] == 1 and case == "other":
            return "Private", "connected"
        if linked[0] or (case == "already" and rows[0][0] == 1):
            return "SNNU", "connected"
        return None, "disconnected"
    monkeypatch.setattr(tray.engine, "wifi_state", state)
    monkeypatch.setattr(tray, "wifi_state", state)
    monkeypatch.setattr(tray.engine, "_ipv4_ready", lambda _: case != "dhcp")
    monkeypatch.setattr(tray.engine, "_run_console", lambda args: (
        0, "" if case == "no_profile" else " All User Profile : SNNU"))
    def connect(target, log, *, profile, interface, wait, timeout):
        assert target == profile == "SNNU" and interface == "WLAN"
        assert all(sw == hw == 1 for sw, hw in rows.values())
        linked[0] = True
        return wait()
    monkeypatch.setattr(tray.engine, "wifi_reconnect", connect)
    monkeypatch.setattr(tray, "wifi_reconnect", Mock(side_effect=AssertionError))
    app._repair_standby_wifi = Mock(return_value=NS(
        repair=RepairResult(auth_ok=True, network_ok=case != "no_public")))
    if case in ("normal", "already", "no_public"):
        result = tray.TrayApp._repair_lifeline_wifi(app, wifi_only=True)
        assert result.network_ok == (case != "no_public")
        assert setter.call_count == 2
        args, kwargs = app._repair_standby_wifi.call_args
        assert args[0].source_ip == "10.0.0.7" and args[0].if_index == 17
        assert kwargs == {"standby": False, "reconnect_wifi": False}
        assert linked[0] == (case != "already")
    else:
        with pytest.raises(RepairDeferred):
            tray.TrayApp._repair_lifeline_wifi(app, wifi_only=True)
        app._repair_standby_wifi.assert_not_called()
        assert linked[0] == (case in ("changed", "dhcp"))


def test_no_route_recovers_without_touching_proxy(setup, monkeypatch, tmp_path):
    from campus_resilience import RecoveryController
    import campus_resilience_windows as native
    cfg, app, _, _, _ = setup
    now = [1000.0]
    app._lifeline_busy = Event()
    app._repair_busy = Event()
    app._lifeline_next = 0
    app._lifeline = None
    app._active_role_hint = lambda: "wifi"
    app._automatic_setup_armed = False
    app._observe_snapshot = Mock(side_effect=RuntimeError("no route"))
    app._wake_policy = Mock()
    app.set_state = Mock()
    app._verify_lifeline_paths = tray.TrayApp._verify_lifeline_paths.__get__(app)
    app._repair_lifeline_wifi = Mock(return_value=RepairResult(auth_ok=True, network_ok=True))
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(object()))
    monkeypatch.setattr(tray, "verify_internet", lambda *a, **kw: (now[0] >= 1030, "test"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(tray.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(tray.TrayApp, "_observe_lifeline_uu", lambda _app: True)
    monkeypatch.setattr(tray.threading, "Thread", lambda *, target, **kw: NS(start=target))
    for name in ("proxy_disable", "proxy_restore", "set_manual_proxy_enabled"):
        monkeypatch.setattr(native, name, Mock(side_effect=AssertionError))
    tick = RecoveryController.tick
    monkeypatch.setattr(RecoveryController, "tick", lambda self, **kw: tick(self, now=now[0], **kw))
    for t in (1000, 1010, 1020, 1030):
        now[0] = t
        tray.TrayApp._lifeline_tick(app)
    app._repair_lifeline_wifi.assert_called_once_with(wifi_only=True)
    assert app._lifeline.last_network is True
    for name in ("proxy_disable", "proxy_restore", "set_manual_proxy_enabled"):
        getattr(native, name).assert_not_called()


def test_record_portal_reply_without_secrets():
    app = NS(log=Mock())
    req = NS(method="POST", url="http://202.117.144.205:8602/snnuportal/login?secret=x")
    response = NS(request=req, status_code=302)
    tray.TrayApp._note_portal_post(app, response)
    assert app.log.info.call_args.args[1] == 302
    assert "secret" not in str(app.log.info.call_args)
    req.method = "GET"
    tray.TrayApp._note_portal_post(app, response)
    app.log.info.assert_called_once()


def test_radio_opt_in_is_strict_and_persisted(monkeypatch, tmp_path):
    from campus_qt_controller import normalize_settings_payload
    key = "auto_wifi_radio_enabled"
    assert tray.DEFAULT_CONFIG[key] is False
    assert normalize_settings_payload({key: True}) == {key: True}
    assert tray._sanitize_config({key: True}) == {key: True}
    for raw, enabled in [('{}', False), ('{"auto_wifi_radio_enabled": "true"}', False),
                         ('{"auto_wifi_radio_enabled": true}', True)]:
        monkeypatch.setattr(tray, "_read_config_text", lambda: (raw, tmp_path / "test.json"))
        assert tray.load_config()[key] is enabled
