"""Offline route decisions and restricted writer. No real Windows writes."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

import campus_metric_tasks as tasks
import campus_reconnect_tray as tray
import campus_route_safety as safety
from campus_resilience import LifelineRoutePolicy
from tests.unit.test_v03_p5_route_guard import _guard, _ops
from tests.unit.test_v03_v012_lifeline_routes import request


def adapters():
    return {r: NS(if_index=i, category="physical-" + r, virtual=False,
                  name=r, guid=f"00000000-0000-0000-0000-{i:012d}")
            for r, i in (("ethernet", 9), ("wifi", 12))}


def test_task_registration_is_separate_from_execution(monkeypatch):
    run = Mock(return_value=True)
    monkeypatch.setattr(tasks, "_run", run)
    assert tasks.register(adapters())
    register, check = [call.args[0] for call in run.call_args_list]
    assert "RunAs" in register and "RegisterTaskDefinition" in register
    assert "$install=$false" in check
    assert ".Run(" not in register + check
    assert "ActiveStore" in register and "Get-NetAdapter -Physical" in register
    assert "Trigger" not in register.replace("Triggers.Count", "")
    assert "ProxyEnable" not in register
    assert len(tasks.specs(adapters())) == 10


@pytest.mark.parametrize("key", [(12, "IPv4", 10), (9, "IPv6", 50),
                                  (11, "IPv4", 10), (9, "IPv4;exit", 10)])
def test_writer_rejects_arbitrary_commands(key):
    run = Mock(return_value=True)
    writer = tasks.TaskWriter(adapters(), run)
    assert not writer.set_metric(*key)
    run.assert_not_called()
    assert writer.set_metric(9, "IPv4", 150)
    assert writer.restore_automatic(12, "IPv6")
    assert all(".Run($null)" in c.args[0] for c in run.call_args_list)


@pytest.mark.parametrize("field,value", [("if_index", 12), ("guid", "';exit"),
                                          ("virtual", True), ("category", "virtual")])
def test_task_identity_bound_to_two_physical_adapters(field, value):
    roles = adapters()
    setattr(roles["ethernet"], field, value)
    with pytest.raises(ValueError):
        tasks.specs(roles)


def test_unrestorable_snapshot_prevents_any_write():
    writer = tasks.TaskWriter(adapters(), Mock())
    change = dict(if_index=9, family="IPv4", old=5, old_automatic="Enabled", new=150)
    assert writer.reversible([change])
    assert not writer.reversible([dict(change, old=None)])
    assert not writer.reversible([dict(change, old_automatic="Disabled")])
    writer.can_commit = lambda: False
    assert not writer.reversible([change])
    ops = _ops()
    ops.reversible = lambda changes: False
    result = _guard(ops).apply("wifi", "missing snapshot")
    assert not result.ok and not ops.writes


def test_no_failback_on_stale_samples_or_changed_source():
    p = LifelineRoutePolicy()
    eth, wifi = request(9), request(12, "wifi")
    for t in (0, 1, 2, 3, 125):
        assert p.choose(t, 12, True, {"ethernet": eth}, {}) is None
    for t in (130, 140):
        assert p.choose(t, 9, False, {"wifi": wifi}, {"ethernet": eth}) is None
    eth.source_ip = "10.0.0.99"
    assert p.choose(150, 9, False, {"wifi": wifi}, {"ethernet": eth}) is None


def test_quiet_background_and_active_stream(monkeypatch):
    probe = NS(error=None, clients=[dict(pid=2, process_name="GameViewer")],
               ports=[dict(pid=2, state="Established", remote_port=443)], udp_endpoints=[])
    sample = ({2}, 1, 1, 0, 1)
    assert safety.quiet_probe(probe, sample)
    for busy in [({2}, 2, 1, 0, 1), ({2}, 1, 3, 0, 1), ({2}, 1, 1, 0, 2),
                 ({2}, 1, 1, 1, 0), ({3}, 1, 1, 0, 1), None]:
        assert not safety.quiet_probe(probe, busy)
    guard = NS(status=lambda: NS(at=t), last_probe=probe)
    app = NS(remote=guard, _cancelled=lambda: False, get_config=lambda: {"remote_guard": True})
    monkeypatch.setattr("campus_uu_watch.evidence", lambda: sample)
    for t, expected in [(0, False), (30, False), (60, True)]:
        assert safety.safe_return(app, clock=lambda: t) == expected
    probe.error = "unknown"
    assert not safety.safe_return(app, clock=lambda: 65)
    probe.error = None
    assert not safety.safe_return(app, clock=lambda: 70)


@pytest.mark.parametrize("ssid,allowed,permission,recovered,expected", [
    ("SNNU", [], True, False, True), ("Phone", ["Phone"], True, False, True),
    ("Phone", [], True, False, False), ("SNNU", [], False, False, False),
    ("SNNU", [], True, True, False),
])
def test_cable_still_connected(monkeypatch, tmp_path, ssid, allowed, permission, recovered, expected):
    import campus_network as network
    from tools import netdiag
    roles = adapters()
    cfg = dict(lifeline_enabled=True, auto_switch_authorized=True, failover_mode="AUTO",
               backup_wifi_profiles=allowed)
    fail = NS(ok=False)
    bad = NS(reliability="ok", allows_recovery=False, gate_result=fail, cross_results=[fail, fail])
    good = NS(allows_recovery=True)
    eth, wifi = request(9), request(12, "wifi")
    wifi.dns_servers = ("10.0.0.1",)
    app = NS(get_config=lambda: cfg, _cancelled=lambda: False, log=Mock(), notify=Mock(),
             snapshot_source=Mock(), _build_path_verifier=lambda: NS(
                 verify=lambda path: good if path is wifi or recovered else bad))
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray.engine, "LOG_DIR", tmp_path)
    monkeypatch.setattr(tray.engine, "_load_adapters_config", lambda: {})
    monkeypatch.setattr(tray.engine, "wifi_interfaces", lambda: [NS(name="wifi", profile=ssid, ssid=ssid)])
    monkeypatch.setattr(tray, "wifi_state", lambda _: (ssid, "connected"))
    monkeypatch.setattr(tray, "direct_session", lambda: nullcontext(None))
    monkeypatch.setattr(tray, "verify_internet", lambda *a, **kw: (False, "offline"))
    monkeypatch.setattr(netdiag, "collect_health", lambda _: object())
    monkeypatch.setattr(network, "resolve_roles", lambda *a: roles)
    monkeypatch.setattr(network.NetworkObserver, "route_lookup", lambda *a: NS(if_index=9))
    monkeypatch.setattr(network, "_interface_dns", lambda *a: wifi.dns_servers)
    monkeypatch.setattr(tray.engine, "_wifi_source_ip", lambda *a: wifi.source_ip)
    monkeypatch.setattr(tasks.TaskWriter, "ready", lambda _: permission)
    committed = []

    def apply(role, reason, precheck, postcheck):
        ok, _ = precheck()
        if ok:
            committed.append(role)
        return NS(ok=ok, detail="", error="")

    monkeypatch.setattr(tray.engine, "_build_route_guard", lambda *a: NS(apply=apply))
    monkeypatch.setattr(tray.time, "monotonic", lambda: t)
    for t in (10, 20, 30):
        ok = tray.TrayApp._lifeline_route_tick(app, False, {"wifi": wifi}, {"ethernet": eth})
        assert ok == (expected and t == 30)
    assert committed == (["wifi"] if expected else [])
    assert app.notify.called == (not permission)

def default(idx, route, interface, prefix="0.0.0.0/0"):
    return dict(destination_prefix=prefix, if_index=idx, route_metric=route, interface_metric=interface)


@pytest.mark.parametrize("cost,expected", [(10, 9), (50, None), (150, 12)])
def test_split_tunnel_distinguishes_physical_defaults(cost, expected):
    from campus_physical_route import physical_default
    cards = list(adapters().values())
    for card in cards:
        card.status = "Up"
    tunnel = NS(if_index=55, virtual=True, description="Meta Tunnel")
    rows = [default(9, 0, cost), default(12, 5, 45), default(55, 0, 0, "0.0.0.0/1"),
            default(12, 256, 45, "::/0")]
    report = NS(adapters=cards + [tunnel], default_routes=rows)
    assert physical_default(report, 55, "IPv4") == expected
    assert physical_default(report, 55, "IPv6") == 12
    report.default_routes.append(default(55, 0, 1))
    assert physical_default(report, 55, "IPv4") is None
    tunnel.description = "Other VPN"
    assert physical_default(report, 55, "IPv6") is None


def test_healthy_path_cannot_fail_back_during_session(monkeypatch):
    from campus_network import NetworkObserver
    from tools import netdiag
    eth, wifi = request(9), request(12, "wifi")
    cfg = dict(lifeline_enabled=True, auto_switch_authorized=True, failover_mode="AUTO")
    app = NS(get_config=lambda: cfg, _cancelled=lambda: False, log=Mock())
    monkeypatch.setattr(tray.time, "monotonic", lambda: t)
    monkeypatch.setattr(NetworkObserver, "route_lookup", lambda *a: NS(if_index=12))
    monkeypatch.setattr(safety, "safe_return", lambda _: False)
    monkeypatch.setattr(netdiag, "collect_health", Mock(side_effect=AssertionError))
    for t in range(0, 601, 30):
        assert not tray.TrayApp._lifeline_route_tick(app, True, {"ethernet": eth, "wifi": wifi}, {})
    assert app.log.info.called
    netdiag.collect_health.assert_not_called()
