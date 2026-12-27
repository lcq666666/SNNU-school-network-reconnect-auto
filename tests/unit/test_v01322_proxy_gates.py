"""v0.13.22 proxy gates (2026-12-27 three-party ruling).

Gate1 TUN route no longer deadlocks, gate2 unique local L1 match among
many devices, gate3 unified KNOWN_PORTS, fake-ip defence, injector
runtime-ready zero-write / persistent-only write.
"""
import copy
from types import SimpleNamespace

import pytest

import campus_reconnect as engine
from campus_core import KNOWN_PORTS
from campus_physical_route import portal_route_kind
from campus_session_reset import find_disconnect_target
from tests.fakes import FakeResponse, FakeSession


def _adapter(idx, virtual):
    return SimpleNamespace(if_index=idx, virtual=virtual)


def test_gate1_portal_route_kind():
    adapters = [_adapter(11, False), _adapter(55, True), _adapter(9, False)]
    assert portal_route_kind(11, 11, adapters) == "wifi"
    assert portal_route_kind(55, 11, adapters) == "tunnel"
    assert portal_route_kind(9, 11, adapters) == "other"
    assert portal_route_kind(None, 11, adapters) == "unknown"
    assert portal_route_kind(99, 11, adapters) == "unknown"
    assert portal_route_kind(55, 11, [_adapter(55, None)]) == "unknown"


def _reset_setup(monkeypatch, tmp_path, backend, port=8603):
    from campus_session_reset import reset_wireless_session
    session = FakeSession()
    session.trust_env = False
    transport = SimpleNamespace(interface_bound=True, if_index=5,
                                source_ip="10.0.0.2")
    session.get_adapter = lambda url: SimpleNamespace(transport=transport)
    base = "http://202.117.144.205:%d/snnuportal/" % port
    session.route(base + "userstatus.jsp", FakeResponse(200,
        '当前登录账号：123456@mobile 当前IP：10.0.0.2'
        '<iframe src="http://202.117.144.205/zili/auth_my_state.php?t=1">'
        '</iframe><a href="/snnuportal/logout">断开</a>'))
    session.route("http://202.117.144.205/zili/auth_my_state.php?t=1",
                  FakeResponse(200, backend))
    session.route(base + "logout", FakeResponse(200, "login"))
    monkeypatch.setattr(engine, "resolve_port", lambda *a: (port, "root"))
    calls = []
    args = dict(session=session,
                wifi=SimpleNamespace(if_index=5, source_ip="10.0.0.2"),
                mac="10-11-12-13-14-15", account="123456", enabled=True,
                journal=tmp_path / "reset.json", primary_ready=lambda: True,
                relogin=lambda: calls.append("login") or "restored",
                clock=lambda: 1000)
    return reset_wireless_session, session, args, calls


MULTI = ('<table>'
         '<tr><td>10.0.0.9</td><td>aa:bb:cc:dd:ee:01</td></tr>'
         '<tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr>'
         '<tr><td>10.0.0.7</td><td>aa:bb:cc:dd:ee:02</td></tr></table>')


def test_gate2_multi_device_unique_l1_proceeds(monkeypatch, tmp_path):
    reset, session, args, calls = _reset_setup(monkeypatch, tmp_path, MULTI)
    assert reset(**args) == "restored"
    assert calls == ["login"]


def test_gate2_multi_device_unique_l1_disconnect_first(monkeypatch, tmp_path):
    reset, session, args, calls = _reset_setup(monkeypatch, tmp_path, MULTI)
    assert reset(disconnect_first=True, **args) == "restored"
    assert any(c["url"].endswith("/snnuportal/logout")
               for c in session.calls)
    assert calls == ["login"]


@pytest.mark.parametrize("backend", [
    # L3 only: local IP unique, MAC masked/absent -> dry-run, no action
    '<table><tr><td>10.0.0.9</td><td>aa:bb:cc:dd:ee:01</td></tr>'
    '<tr><td>10.0.0.2</td><td>10:11:**:**:14:15</td></tr></table>',
    # duplicate local IP rows -> ambiguous, never guess
    '<table><tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr>'
    '<tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr></table>',
    # local IP row carries someone else's MAC
    '<table><tr><td>10.0.0.2</td><td>aa:bb:cc:dd:ee:01</td></tr>'
    '<tr><td>10.0.0.9</td><td>10:11:12:13:14:15</td></tr></table>',
])
def test_gate2_mismatch_never_kicks(monkeypatch, tmp_path, backend):
    reset, session, args, calls = _reset_setup(monkeypatch, tmp_path, backend)
    logs = []
    args["log"] = logs.append
    assert reset(disconnect_first=True, **args) is None
    assert not calls
    assert not any(c["url"].endswith("/snnuportal/logout")
                   for c in session.calls)


def test_gate3_all_known_ports_accepted():
    for port in KNOWN_PORTS:
        body = ('<a href="http://202.117.144.205:%d/snnuportal/logout">'
                '断开</a>' % port)
        found = find_disconnect_target(body, "http://202.117.144.205:8601")
        assert found is not None and (":%d/" % port) in found[1]
    assert find_disconnect_target(
        '<a href="http://202.117.144.205:9999/snnuportal/logout">断开</a>',
        "http://202.117.144.205:8601") is None
    assert engine.KNOWN_PORTS == KNOWN_PORTS


def test_fake_ip_defence_transport():
    from campus_transport import InterfaceTransport, is_fake_ip
    assert is_fake_ip("198.18.0.7") and is_fake_ip("198.19.255.1")
    assert not is_fake_ip("202.117.144.205")
    transport = InterfaceTransport(11, "10.138.106.199",
                                   ["198.18.0.2", "10.10.10.10"])
    assert transport.dns_servers == ["10.10.10.10"]
    transport._dns_query = lambda name, server, timeout=None: ["198.18.0.7"]
    assert transport.resolve("net.snnu.edu.cn") == []
    transport._dns_query = lambda name, server, timeout=None: [
        "198.18.0.7", "202.117.144.205"]
    assert transport.resolve("net.snnu.edu.cn") == ["202.117.144.205"]


def test_fake_ip_interface_dns_filtered():
    from campus_network import _interface_dns
    report = SimpleNamespace(dns_servers=[
        {"if_index": 11, "server_addresses": ["198.18.0.2", "10.10.10.10"]},
        {"if_index": 9, "server_addresses": ["8.8.8.8"]}])
    assert _interface_dns(report, 11) == ["10.10.10.10"]


def _compat_fixture(tmp_path):
    from campus_proxy_compat import Compatibility
    root = tmp_path / "verge"
    (root / "profiles").mkdir(parents=True)
    (root / "verge.yaml").write_text(
        "use_default_bypass: true\nsystem_proxy_bypass: localhost\n",
        encoding="utf-8")
    (root / "profiles.yaml").write_text(
        "items:\n- {uid: Script, type: script, file: Script.js}\n",
        encoding="utf-8")
    (root / "profiles" / "Script.js").write_text(
        "function main(config) { return config; }", encoding="utf-8")
    reg = {"ProxyOverride": {"value": "<local>", "type": 1}}
    compat = Compatibility(
        tmp_path / "data", lambda: copy.deepcopy(reg),
        lambda item: reg.update(ProxyOverride=copy.deepcopy(item)),
        refresh=lambda: True, client_running=lambda: True)
    return compat, root, reg


def test_injector_runtime_ready_and_persistent_write_while_running(tmp_path):
    compat, root, _reg = _compat_fixture(tmp_path)
    (root / "clash-verge.yaml").write_text(
        "rules: ['IP-CIDR,202.117.144.205/32,DIRECT,no-resolve', "
        "'DOMAIN,net.snnu.edu.cn,DIRECT', 'MATCH,Proxy']\n"
        "tun: {enable: true, route-exclude-address: [202.117.144.205/32]}\n"
        "dns: {fake-ip-filter: [net.snnu.edu.cn]}\n", encoding="utf-8")
    assert compat.runtime_ready(root) is True
    runtime_before = (root / "clash-verge.yaml").read_bytes()
    # persistent source missing -> write persistent only, runtime untouched
    compat.apply(root, allow_running=True)
    assert (root / "clash-verge.yaml").read_bytes() == runtime_before
    assert "202.117.144.205" in (root / "profiles" / "Script.js").read_text()
    assert compat.persistent_ready(root) is True
    # second apply: zero file writes (mtimes/content stable, still succeeds)
    script = root / "profiles" / "Script.js"
    before = (script.read_bytes(), script.stat().st_mtime_ns)
    compat.apply(root, allow_running=True)
    assert (script.read_bytes(), script.stat().st_mtime_ns) == before


def test_injector_dns_config_fake_ip_filter(tmp_path):
    compat, root, _reg = _compat_fixture(tmp_path)
    (root / "dns_config.yaml").write_text(
        "dns:\n  enable: true\n  fake-ip-filter: ['*.lan']\n",
        encoding="utf-8")
    compat.apply(root, allow_running=True)
    text = (root / "dns_config.yaml").read_text(encoding="utf-8")
    assert "net.snnu.edu.cn" in text and "*.lan" in text
    assert compat.persistent_ready(root) is True


def test_disconnect_target_bound_to_local_identity():
    body = ('<form method="post" action="/snnuportal/logout">'
            '<input type="hidden" name="ip" value="10.0.0.9">'
            '<input type="submit" value="断开"></form>'
            '<form method="post" action="/snnuportal/offline">'
            '<input type="hidden" name="ip" value="10.0.0.2">'
            '<input type="submit" value="断开"></form>')
    base = "http://202.117.144.205:8601"
    # ambiguous without identity hints: refuse rather than kick first
    assert find_disconnect_target(body, base) is None
    found = find_disconnect_target(body, base, identity_hints=("10.0.0.2",))
    assert found is not None and found[1].endswith("/snnuportal/offline")
    assert found[2].get("ip") == "10.0.0.2"


def test_transport_without_dns_still_binds_literal_portal():
    from campus_transport import InterfaceTransport
    transport = InterfaceTransport(11, "10.138.106.199", ["198.18.0.2"])
    assert transport.dns_servers == []
    assert transport.resolve("net.snnu.edu.cn") == []


def test_dynamic_portal_port_limited_to_whitelist():
    from campus_reconnect import _port_from_text
    assert _port_from_text(":8605/snnuportal/login.jsp") == 8605
    assert _port_from_text(":9999/snnuportal/login.jsp") is None


def test_auto_setup_runtime_ready_zero_write(tmp_path):
    from campus_auto_setup import AutomaticSetup
    compat, root, reg = _compat_fixture(tmp_path)
    (root / "clash-verge.yaml").write_text(
        "rules: ['IP-CIDR,202.117.144.205/32,DIRECT,no-resolve', "
        "'DOMAIN,net.snnu.edu.cn,DIRECT', 'MATCH,Proxy']\n"
        "tun: {enable: true, route-exclude-address: [202.117.144.205/32]}\n"
        "dns: {fake-ip-filter: [net.snnu.edu.cn]}\n", encoding="utf-8")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    lifecycle = SimpleNamespace(pause=lambda: [], resume=lambda t: None)
    setup = AutomaticSetup(compat, lambda: [root], lifecycle)
    result = setup.run()
    assert result.ready and not result.changed
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert reg["ProxyOverride"]["value"] == "<local>"
