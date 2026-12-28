"""Backup-network switching: debounce gate + tray fault injection (offline).

Faults injected here: campus keeps failing, recovery parks, the backup
list is empty / disabled, a second switch is attempted inside the
15-minute budget, and campus returns too soon after a backup switch.
No real network, netsh, credentials or UU process is touched: every
Windows-facing call in the tray path is replaced with a fake.
"""
import sys
import types
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

for _name in ("pystray", "customtkinter"):
    if _name not in sys.modules:
        try:
            __import__(_name)
        except Exception:
            sys.modules[_name] = types.ModuleType(_name)
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

from campus_backup_network import (  # noqa: E402
    BackupNetworkGate, backup_network_enabled, failure_threshold,
    switch_interval)
from campus_resilience import CampusRecoveryWindow  # noqa: E402

CFG = {"backup_wifi_profiles": ["Phone"], "backup_wifi_disabled": []}


def test_switch_defaults_on_but_empty_list_never_acts():
    gate = BackupNetworkGate()
    assert backup_network_enabled({}) is True
    assert backup_network_enabled({"backup_network_enabled": False}) is False
    assert backup_network_enabled({"backup_network_enabled": "yes"}) is False
    # Default empty list: even a parked incident must not switch.
    decision = gate.can_enter({}, now=1000.0, parked=True)
    assert decision.allowed is False
    assert "未配置" in decision.reason
    # All configured profiles disabled is also no action.
    cfg = {"backup_wifi_profiles": ["Phone"], "backup_wifi_disabled": ["Phone"]}
    assert gate.can_enter(cfg, now=1000.0, parked=True).allowed is False
    # Explicit switch off wins over a configured list.
    cfg = dict(CFG, backup_network_enabled=False)
    assert gate.can_enter(cfg, now=1000.0, parked=True).allowed is False
    assert gate.can_return(cfg, now=1000.0).allowed is False


def test_consecutive_failure_threshold_and_recovery_reset():
    gate = BackupNetworkGate()
    gate.note_failure(0.0)
    gate.note_failure(1.0)          # same observation round: deduped
    assert gate.consecutive_failures == 1
    gate.note_failure(10.0)
    assert gate.can_enter(CFG, now=10.0).allowed is False   # 2/3
    gate.note_failure(20.0)
    assert gate.can_enter(CFG, now=20.0).allowed is True    # 3/3
    gate.note_recovered()
    assert gate.can_enter(CFG, now=30.0).allowed is False


def test_parked_bypasses_threshold_but_not_list_or_interval():
    gate = BackupNetworkGate()
    assert gate.can_enter(CFG, now=0.0, parked=True).allowed is True
    gate.note_attempt(0.0)
    blocked = gate.can_enter(CFG, now=60.0, parked=True)
    assert blocked.allowed is False
    assert blocked.retry_at == 900.0


def test_fifteen_minute_budget_covers_enter_and_return():
    gate = BackupNetworkGate()
    gate.note_active("Phone", now=1000.0)
    assert gate.can_return(CFG, now=1000.0 + 899).allowed is False
    assert gate.can_return(CFG, now=1000.0 + 900).allowed is True
    gate.note_returned(1900.0)
    for _ in range(3):
        gate.note_failure(1900.0 + 10 * gate.consecutive_failures)
    assert gate.can_enter(CFG, now=1900.0 + 899).allowed is False
    assert gate.can_enter(CFG, now=1900.0 + 900).allowed is True
    # Config can only make the budget more conservative, never shorter.
    assert switch_interval({"backup_network_switch_interval": 30}) == 900.0
    assert switch_interval({"backup_network_switch_interval": 1800}) == 1800.0
    assert switch_interval({"backup_network_switch_interval": "x"}) == 900.0
    assert failure_threshold({"backup_network_failure_threshold": 1}) == 2
    assert failure_threshold({}) == 3


def test_config_keys_known_and_window_respects_switch():
    from campus_core import load_config_text
    text = ('{"backup_network_enabled": false,'
            ' "backup_network_switch_interval": 900,'
            ' "backup_network_failure_threshold": 3}')
    assert not load_config_text(text).unknown_keys
    base = {"auto_switch_authorized": True, "failover_mode": "AUTO",
            "backup_wifi_profiles": ["Phone"]}
    assert CampusRecoveryWindow.backup_enabled(base) is True
    assert CampusRecoveryWindow.backup_enabled(
        dict(base, backup_network_enabled=False)) is False
    assert CampusRecoveryWindow.backup_enabled(
        dict(base, backup_wifi_profiles=[])) is False


def _tray_app(cfg, *, parked=False):
    import campus_reconnect_tray as tray
    app = NS(
        get_config=lambda: dict(cfg),
        _cancelled=lambda: False,
        _lifeline=NS(_degraded_parked=parked),
        log=Mock(),
        snapshot_source=lambda: NS(invalidate=Mock()),
        _build_path_verifier=lambda: NS(
            verify=lambda request: NS(allows_recovery=True)),
    )
    app._backup_gate = lambda: tray.TrayApp._backup_gate(app)
    app._campus_parked = lambda: tray.TrayApp._campus_parked(app)
    return tray, app


def _authorized_cfg(**extra):
    cfg = {"auto_switch_authorized": True, "failover_mode": "AUTO",
           "lifeline_enabled": True, "ssid": "SNNU",
           "backup_wifi_profiles": ["Phone"], "backup_wifi_disabled": []}
    cfg.update(extra)
    return cfg


def test_try_backup_blocked_before_any_windows_call(monkeypatch):
    import campus_reconnect_tray as tray
    # Empty list / switch off: no probe, no netsh, no reconnect.
    monkeypatch.setattr(tray, "verify_internet",
                        Mock(side_effect=AssertionError("must not probe")))
    for cfg in (_authorized_cfg(backup_wifi_profiles=[]),
                _authorized_cfg(backup_network_enabled=False)):
        _tray, app = _tray_app(cfg, parked=True)
        assert tray.TrayApp._try_backup_wifi(app) is False
    # Below the consecutive-failure threshold: probe says offline, gate
    # still blocks before any interface work.
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(object()))
    monkeypatch.setattr(tray, "verify_internet", lambda *a, **kw: (False, "down"))
    _tray, app = _tray_app(_authorized_cfg())
    assert tray.TrayApp._try_backup_wifi(app) is False
    assert app._backup_retry_at > 0


def test_parked_switches_to_saved_backup_and_marks_uu_path(monkeypatch):
    import campus_network
    import campus_physical_route
    import campus_reconnect_tray as tray
    import campus_saved_wifi
    from tools import netdiag

    tray_mod, app = _tray_app(_authorized_cfg(), parked=True)
    state = {"ssid": "SNNU"}
    reconnects = []
    probes = iter([(False, "campus down"), (False, "still down"),
                   (True, "backup up")])
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(object()))
    monkeypatch.setattr(tray, "verify_internet",
                        lambda *a, **kw: next(probes))
    monkeypatch.setattr(tray, "wifi_state",
                        lambda iface=None: (state["ssid"], "connected"))
    monkeypatch.setattr(
        tray, "wifi_reconnect",
        lambda ssid, log, profile=None, interface=None, timeout=None,
        wait=None: reconnects.append((ssid, profile)) or state.update(
            ssid=ssid) or True)
    monkeypatch.setattr(tray.engine, "wifi_interfaces", lambda: [
        NS(name="WLAN", ssid="SNNU", profile="SNNU", connected=True)])
    monkeypatch.setattr(tray.engine, "_load_adapters_config", lambda: {})
    monkeypatch.setattr(tray.engine, "_wifi_source_ip",
                        lambda report, if_index: "192.168.1.20")
    monkeypatch.setattr(tray.engine, "_ipv4_ready", lambda iface: True)
    monkeypatch.setattr(
        tray.engine, "_run_console",
        lambda args: (0, 'SSID name : "Phone"')
        if "profile" in args else (0, ""))
    monkeypatch.setattr(campus_saved_wifi, "saved_wifi",
                        lambda run, iface=None: ["SNNU", "Phone"])
    monkeypatch.setattr(campus_saved_wifi, "visible_wifi",
                        lambda run, iface: {"SNNU", "Phone"})
    monkeypatch.setattr(campus_network, "_interface_dns",
                        lambda report, if_index: ("192.168.1.1",))
    wifi = NS(name="WLAN", if_index=12, virtual=False)
    monkeypatch.setattr(campus_network, "resolve_roles",
                        lambda report, cfg: {"wifi": wifi, "ethernet": None})
    monkeypatch.setattr(
        campus_network, "NetworkObserver",
        lambda runner: NS(observe_wifi_binding=lambda: object()))
    monkeypatch.setattr(netdiag, "PowerShellRunner", lambda timeout=None: object())
    monkeypatch.setattr(
        campus_physical_route, "PhysicalObserver",
        lambda observer, runner: NS(
            physical=set(), route_lookup=lambda target: NS(if_index=12)))

    assert tray_mod.TrayApp._try_backup_wifi(app) is True
    # Only the Windows-saved profile is joined; no password is involved.
    assert reconnects == [("Phone", "Phone")]
    gate = app._backup_gate()
    assert gate.active_backup == "Phone"
    assert gate.last_switch_at is not None
    # UU trigger point: verified backup egress is handed to the UU check.
    assert app._uu_verified_path.role == "wifi"
    assert app._uu_verified_path.interface_index == 12
    # A second episode inside 15 minutes is refused by the gate.
    monkeypatch.setattr(tray, "verify_internet", lambda *a, **kw: (False, "down"))
    app._backup_retry_at = 0
    assert tray_mod.TrayApp._try_backup_wifi(app) is False
    assert reconnects == [("Phone", "Phone")]


def test_return_to_campus_waits_out_switch_budget(monkeypatch):
    import campus_reconnect_tray as tray
    import campus_route_safety
    import campus_saved_wifi

    _tray, app = _tray_app(_authorized_cfg(remote_guard=True))
    app.remote = object()
    app._campus_visible_since = 0.0
    gate = app._backup_gate()
    import time
    gate.note_active("Phone", now=time.monotonic())
    monkeypatch.setattr(campus_route_safety, "safe_return", lambda app: True)
    monkeypatch.setattr(campus_saved_wifi, "visible_wifi",
                        lambda run, iface: {"SNNU", "Phone"})
    monkeypatch.setattr(tray.engine, "wifi_interfaces", lambda: [
        NS(name="WLAN", ssid="Phone", profile="Phone", connected=True)])
    monkeypatch.setattr(
        tray, "wifi_reconnect",
        Mock(side_effect=AssertionError("must not switch inside budget")))
    assert tray.TrayApp._maybe_return_to_campus_wifi(app) is None
    # Stability evidence is kept for when the budget expires.
    assert app._campus_visible_since == 0.0
