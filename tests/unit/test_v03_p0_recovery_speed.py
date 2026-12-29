"""December outage replay. No live network, processes or credentials."""
import json

import pytest

from tools import netdiag


def test_one_process_per_snapshot(monkeypatch):
    runner = netdiag.PowerShellRunner()
    calls = []

    def execute(script):
        calls.append(script)
        return 0, json.dumps(dict(adapters=[], ip_addresses=[], dns_servers=[],
                                  default_routes=[], cim_adapters=[], egress_v4=[])), ""

    monkeypatch.setattr(runner, "_execute", execute)
    assert netdiag.collect_health(runner).adapters == []
    assert len(calls) == 1
    assert "MSFT_NetRoute" in calls[0]
    netdiag.collect_wifi_binding(runner)
    assert "MSFT_NetRoute" not in calls[1]


@pytest.mark.parametrize("output", ["{}", "invalid", '{"adapters":null}'])
def test_incomplete_batch_never_authorizes_repair(monkeypatch, output):
    runner = netdiag.PowerShellRunner()
    monkeypatch.setattr(runner, "_execute", lambda script: (0, output, ""))
    with pytest.raises(RuntimeError):
        netdiag.collect_health(runner)


def test_cim_wireless_mapping_and_timeout(monkeypatch):
    runner = netdiag.PowerShellRunner()
    data = dict(adapters=[dict(Name="WLAN", InterfaceIndex=17, InterfaceType=71,
                               NetworkAddresses=["112233445566"], InterfaceOperationalStatus=1,
                               InterfaceGuid="abc", PnPDeviceID="dev", Virtual=False)],
                ip_addresses=[], dns_servers=[])
    monkeypatch.setattr(runner, "_execute", lambda script: (0, json.dumps(data), ""))
    adapter, = netdiag.collect_wifi_binding(runner).adapters
    assert (adapter.media, adapter.if_index, adapter.mac, adapter.pnp_device_id) == (
        "wifi", 17, "112233445566", "dev")
    monkeypatch.setattr(runner, "_execute", lambda script: (1, "", "TimeoutExpired: test"))
    with pytest.raises(RuntimeError, match="超时"):
        netdiag.collect_wifi_binding(runner)


@pytest.mark.parametrize("remote, expected", [
    ("127.0.0.1:8000", False), ("[::ffff:127.0.0.1]:8000", False),
    ("[2001:db8::3]:443", True), ("203.0.113.8:443", True)])
def test_uu_fast_probe_uses_user_pid_only(monkeypatch, remote, expected):
    import campus_resilience_windows as native
    output = iter(['"GameViewer.exe","42"\n"GameViewerServer.exe","77"',
                   "TCP 0.0.0.0:123 203.0.113.9:443 ESTABLISHED 77\n"
                   f"TCP 0.0.0.0:456 {remote} ESTABLISHED 42"])
    monkeypatch.setattr(native, "_windows_output", lambda *args: next(output))
    assert native.uu_connected() is expected


def test_uu_probe_error_never_means_disconnect(monkeypatch):
    import campus_resilience_windows as native
    monkeypatch.setattr(native, "_windows_output", lambda *args: "invalid")
    monkeypatch.setattr(native, "_uu_powershell", lambda: None)
    assert native.uu_connected() is None


def test_healthy_poll_does_not_rewrite_disk(tmp_path):
    from tests.unit.test_v11_recovery_policy import make_controller
    controller, _, _ = make_controller(tmp_path, online=True, uu=True)
    controller.tick(1000)
    assert not controller.path.exists()


def test_noop_does_not_lock_out_wifi_repair(tmp_path):
    from tests.unit.test_v11_recovery_policy import make_controller
    controller, _, _ = make_controller(tmp_path)
    controller.ops.wifi_only_repair = lambda: None
    controller._try_wifi_only_repair(1000)
    controller._try_wifi_only_repair(1030)
    assert not controller._next_wifi_only


def test_parallel_checks_use_separate_bound_sessions(monkeypatch):
    import threading
    from types import SimpleNamespace
    import campus_reconnect as cr
    barrier = threading.Barrier(4, timeout=5)
    closed = []
    sessions = []

    def session():
        item = SimpleNamespace(trust_env=False)
        item.close = lambda: closed.append(id(item))
        sessions.append(item)
        return item

    def probe(item, spec, timeout):
        barrier.wait()
        return cr.ProbeResult(True, spec.url), False

    monkeypatch.setattr(cr, "_scoped_site_probe", probe)
    scope = SimpleNamespace(interface_bound=True, bind_session=lambda s: True)
    verifier = cr.PathVerifier(SimpleNamespace(for_interface=lambda *a: scope),
                               session_factory=session, parallel=True)
    path = cr.PathVerificationRequest("wifi", 17, "10.0.0.2", dns_servers=("10.0.0.1",))
    assert verifier.verify(path).allows_recovery
    assert len(set(closed)) == len(sessions) == 4


@pytest.mark.parametrize("mac,expected", [
    ("101112131415", True), ("1011.1213.1415", True),
    ("10111213141500", False), ("10:11:12:13:14:15:16", False)])
def test_exact_mac_formats(monkeypatch, tmp_path, mac, expected):
    from tests.unit.test_v097_session_reset import setup_reset
    from tests.fakes import FakeResponse
    reset, session, args, calls = setup_reset(monkeypatch, tmp_path)
    session.route("http://202.117.144.205/zili/auth_my_state.php?test=1",
                  FakeResponse(200, f"<tr><td>10.0.0.2</td><td>{mac}</td></tr>"))
    reset(**args)
    assert bool(calls) is expected


def test_degraded_recheck_during_auth_cooldown(tmp_path):
    from tests.unit.test_v11_recovery_policy import make_controller
    controller, calls, status = make_controller(tmp_path)
    controller.ops.recheck_degraded = lambda: calls.append("check")
    controller.tick(1000)
    controller.tick(1030)
    controller.tick(1090)
    calls.clear()
    controller.tick(1100)
    assert not calls
    controller.tick(1120)
    controller.tick(1125)
    assert calls == ["check"]
    status["online"] = status["uu"] = True
    controller.tick(1130)
    assert controller.state["stage"] == "healthy"
    assert calls == ["check"]


def test_uu_observe_deadline_is_respected(tmp_path):
    from tests.unit.test_v11_recovery_policy import make_controller
    controller, calls, _ = make_controller(tmp_path, online=True)
    controller.tick(1000)
    controller.tick(1001)
    assert controller.state["stage"] == "uu_observe"
    assert not calls


def test_dhcp_transition_ignores_link_local_and_tentative_addresses():
    from types import SimpleNamespace
    from campus_reconnect import _wifi_source_ip
    report = SimpleNamespace(ip_addresses=[
        dict(if_index=17, address_family="IPv4", ip_address=ip, address_state=state)
        for ip, state in [("169.254.1.2", "4"), ("10.0.0.3", "Tentative"), ("10.0.0.4", "4")]])
    from campus_network import _pick_ipv4
    assert _wifi_source_ip(report, 17) == _pick_ipv4(report, 17) == "10.0.0.4"


def test_address_changed_after_login_never_resets(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from campus_core import PortalStatus, RepairResult
    from campus_reconnect_tray import TrayApp
    from tools import netdiag
    wifi = SimpleNamespace(if_index=17, source_ip="10.0.0.4", interface="WLAN")
    app = SimpleNamespace(_cancelled=lambda: False, log=Mock(),
                          get_config=lambda: dict(standby_session_reset_enabled=True),
                          _last_auth_binding=(17, "10.0.0.2", "WLAN"),
                          snapshot_source=lambda: SimpleNamespace(observe=lambda t: SimpleNamespace(
                              trusted=True, snapshot=SimpleNamespace(wifi=wifi))))
    monkeypatch.setattr(netdiag, "collect_health", lambda r: pytest.fail("address changed"))
    result = RepairResult(auth_ok=True, network_ok=False, status=PortalStatus.AUTHENTICATED_DEGRADED)
    assert TrayApp._reset_degraded_wifi_session(app, result) is None


def test_uu_outage_has_priority_over_standby_auth(tmp_path):
    from tests.unit.test_v11_recovery_policy import make_controller
    controller, calls, _ = make_controller(tmp_path, online=True, uu=False)
    controller.ops.standby_repair = lambda: calls.append("standby")
    for now in (1000, 1030, 1060):
        controller.tick(now)
    assert calls == ["uu"]
