"""Offline rehearsal with two simulated interfaces. No Windows or portal I/O."""
from contextlib import nullcontext
from types import SimpleNamespace as NS
import logging

import pytest

import campus_hot_standby as hot
from tests.fakes import FakeResponse
from tests.unit.test_v097_session_reset import setup_reset


def test_remote_wlan_even_private_blocks(monkeypatch):
    probe = NS(error=None, ports=[], clients=[])
    app = NS(remote=NS(ops=NS(probe=lambda: probe)), get_config=lambda: {"remote_guard": True})
    monkeypatch.setattr("campus_uu_watch.evidence", lambda: (set(), 0, 0, 0, 0))
    probe.ports = [dict(state="Established", local_address="10.0.0.2", remote_address="10.0.1.1")]
    monkeypatch.setattr("campus_route_safety.quiet_probe", lambda *args: True)
    assert not hot.safe_remote(app, "10.0.0.2")
    probe.ports.clear()
    assert hot.safe_remote(app, "10.0.0.2")
    probe.error = "unknown"
    assert not hot.safe_remote(app, "10.0.0.2")


@pytest.mark.parametrize("case", [
    "disabled", "uu", "changed_uu", "same_account", "wrong_provider", "multiple", "wrong_frame",
    "untrusted", "unknown", "healthy", "lost_wired", "expired", "online", "offline", "still_bad",
])
def test_standby(monkeypatch, tmp_path, case):
    _, session, args, _ = setup_reset(monkeypatch, tmp_path)
    frame = "http://202.117.144.205/zili/auth_my_state.php?test=1"
    session.proxies = {}
    session.portal_post_guard = None
    if case in ("multiple", "wrong_frame"):
        rows = '<tr><td>10.0.0.2</td><td>10:11:12:13:14:15</td></tr>'
        if case == "multiple":
            rows += '<tr><td>10.0.0.3</td></tr><tr><td>10.0.0.4</td></tr>'
        owner = "654321" if case == "wrong_frame" else "123456"
        session.route(frame, FakeResponse(200, f'<input name="vloginid" value="{owner}@mobile"><table>{rows}</table>'))
    wired = hot.engine.PathVerificationRequest("ethernet", 9, "10.0.0.1", "LAN")
    wifi = hot.engine.PathVerificationRequest("wifi", 5, "10.0.0.2", "WLAN")
    snapshot = NS(ethernet=NS(if_index=9, source_ip=wired.source_ip), wifi=args["wifi"])
    cfg = dict(lifeline_enabled=True, standby_reauth_enabled=case != "disabled",
               standby_session_reset_enabled=True, yys="unicom" if case == "wrong_provider" else "mobile")
    passed = NS(allows_recovery=True)
    failed = NS(allows_recovery=False, reliability="ok", gate_result=NS(ok=False),
                cross_results=[NS(ok=False), NS(ok=False)])
    posts, alerts, probes = [], [], []
    def verify(path):
        if path == wired:
            return failed if case == "lost_wired" else passed
        return passed if posts and case != "still_bad" else failed

    app = NS(log=logging.getLogger("offline"), _cancelled=lambda: False, get_config=lambda: cfg,
             snapshot_source=lambda: NS(observe=lambda now: NS(snapshot=snapshot, trusted=case != "untrusted")),
             notify=lambda *a: alerts.append(a), _lifeline=NS(last_uu=True),
             _build_path_verifier=lambda: NS(verify=verify))
    guard = hot.HotStandby(app, clock=lambda: 1000)
    monkeypatch.setattr(hot, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(hot, "live_links", lambda *a: NS(guid="id", mac=args["mac"]))
    monkeypatch.setattr(hot, "scoped", lambda path: nullcontext(session if path == wifi else object()))
    monkeypatch.setattr(hot, "safe_remote", lambda *a: case != "uu" and
                        (case != "changed_uu" or len(probes) < 3))

    def status(s, port):
        if s is not session:
            return NS(status=hot.PortalStatus.ONLINE, account="123456" if case == "same_account" else "654321")
        probes.append(port)
        if case == "unknown":
            return None
        state = hot.PortalStatus.AUTH_REQUIRED if case == "offline" else hot.PortalStatus.ONLINE
        return NS(status=state, account="123456")
    monkeypatch.setattr(hot, "status", status)
    monkeypatch.setattr(hot.engine, "keyring", NS(get_password=lambda *a: "123456"))
    monkeypatch.setattr(hot.engine, "get_credentials", lambda: ("123456", "fake"))
    monkeypatch.setattr(hot.engine, "wifi_state", lambda *a: ("SNNU", "connected"))

    def login(s, *args, **kwargs):
        req = NS(url=hot.engine.portal_base(8602) + hot.engine.LOGIN_ACTION)
        if case == "changed_uu":
            probes.append(8602)
        if not s.portal_post_guard(req):
            return NS(ok=False)
        assert not s.portal_post_guard(req)
        posts.append(True)
        return NS(ok=True)
    monkeypatch.setattr(hot.engine, "portal_login_detailed", login)
    for _ in range(2):
        guard.tick(wired, None, wifi)
    assert not probes
    if case == "expired":
        guard.last -= 100
    if case == "healthy":
        guard.tick(wired, wifi, None)
    guard.tick(wired, None, wifi)
    # "multiple": unique local IP+MAC (L1) among other devices now
    # proceeds per 2026-12-27 ruling; mismatch cases still refuse.
    assert bool(posts) == (case in ("online", "offline", "still_bad", "multiple")), guard.detail
    assert ("无线公网已通过" == guard.detail) == (case in ("online", "offline", "multiple"))
    if case in ("disabled", "uu"):
        assert "疑似假在线" in guard.detail
    if posts:
        guard.inspect(NS(if_index=5, interface="WLAN", source_ip=wifi.source_ip))
        assert len(posts) == 1
    assert not any("logoff" in c["url"] for c in session.calls)


def test_install_metadata_overwrites_stale(monkeypatch, tmp_path):
    from tools import build_release
    monkeypatch.setattr(build_release, "ONEDIR_EXE", tmp_path / "app.exe")
    target = tmp_path / "build_info.json"
    target.write_bytes(b"old")
    source = tmp_path / "manifest.json"
    source.write_bytes(b"new")
    build_release.stage_install_manifest(source)
    assert target.read_bytes() == source.read_bytes()


def test_block_before_transport(monkeypatch):
    import requests
    with hot.engine.DeadlineSession() as session:
        session.trust_env = False
        session.portal_post_guard = lambda req: False
        monkeypatch.setattr(requests.Session, "send", lambda *a, **k: pytest.fail("unexpected send"))
        with pytest.raises(requests.RequestException, match="安全复核"):
            session.post("http://example.invalid/login")


def test_real_link_gate_offline(monkeypatch):
    import campus_network as network
    import campus_physical_route as routes
    from tools import netdiag

    wired = hot.engine.PathVerificationRequest("ethernet", 9, "10.0.0.1", "LAN")
    wifi = hot.engine.PathVerificationRequest("wifi", 5, "10.0.0.2", "WLAN")
    cards = {p.role: NS(virtual=False, if_index=p.interface_index, name=p.interface_alias,
                        guid=p.role, mac=p.role, status="Up") for p in (wired, wifi)}
    monkeypatch.setattr(netdiag, "collect_health", lambda runner: object())
    monkeypatch.setattr(hot.engine, "_load_adapters_config", lambda: {})
    monkeypatch.setattr(network, "resolve_roles", lambda *a: cards)
    monkeypatch.setattr(network, "_interface_dns", lambda *a: [])
    monkeypatch.setattr(hot.engine, "_wifi_source_ip", lambda r, i: {9: wired, 5: wifi}[i].source_ip)
    monkeypatch.setattr(hot.engine, "wifi_state", lambda name: ("SNNU", "connected"))
    route = NS(if_index=9)
    monkeypatch.setattr(routes.PhysicalObserver, "route_lookup", lambda *a: route)
    assert hot.live_links(wired, wifi, {}) == cards["wifi"]
    route.if_index = 5
    assert hot.live_links(wired, wifi, {}) is None
    route.if_index = 9
    cards["wifi"].virtual = True
    assert hot.live_links(wired, wifi, {}) is None
