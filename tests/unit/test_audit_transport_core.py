# -*- coding: utf-8 -*-
"""Focused offline unit tests for audit fixes in transport/core/reconnect/captcha."""
from __future__ import annotations

import argparse
import logging
import socket
import ssl
import types
from types import SimpleNamespace

import pytest
import requests
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.util import Timeout
from urllib3.util import connection as urllib3_connection
from urllib3 import poolmanager

import campus_captcha as captcha
import campus_reconnect as engine
from campus_core import (
    E_AUTH_CAPTCHA,
    E_AUTH_REJECTED,
    PortalStatus,
    RepairAdapters,
    RepairOptions,
    StatusPageResult,
    check_redirect_target,
    format_login_account,
    parse_status_page,
    repair_service,
)
from campus_recovery_deadline import CampusDeadlineExpired
from campus_transport import InterfaceTransport, _ScopedHTTPSConnection, _ScopedHTTPSPool
from tests.fakes import FakeRegistry, FakeResponse, FakeSession

LOG = logging.getLogger("campus")
BASE = "http://202.117.144.205:8601"
CAPTCHA_FORM = (
    "<form action='login'><input type='hidden' name='nonce' value='n1'>"
    "<input name='verifycode' maxlength='4'><img id='verifycode' src='captcha.jpg'></form>"
)


class _RecordingSocket:
    def __init__(self, readback=7):
        self.readback = readback
        self.events = []
        self.closed = False

    def setsockopt(self, *args):
        self.events.append(("set", *args))

    def getsockopt(self, *args):
        self.events.append(("get", *args))
        return self.readback

    def bind(self, address):
        self.events.append(("bind", address))

    def settimeout(self, value):
        self.events.append(("timeout", value))

    def connect(self, address):
        self.events.append(("connect", address))

    def close(self):
        self.closed = True


def _make_transport(sock=None, timeout=3.0):
    sock = sock or _RecordingSocket()
    return InterfaceTransport(
        7, "192.0.2.2", ["192.0.2.53"],
        timeout=timeout, platform="win32", socket_factory=lambda *a: sock,
    )


def test_scoped_https_pool_inherits_https_pool_and_preserves_tls_attrs():
    ctx = ssl.create_default_context()
    t = _make_transport()
    pool = _ScopedHTTPSPool(
        "portal.example", port=443, transport=t,
        cert_reqs="CERT_REQUIRED",
        ca_certs="C:/fake/ca.pem",
        ca_cert_dir="C:/fake/capath",
        ca_cert_data="PEM",
        ssl_context=ctx,
        server_hostname="sni.example",
        timeout=Timeout(connect=1.25, read=2.5),
    )
    assert isinstance(pool, HTTPSConnectionPool)
    assert pool.cert_reqs == "CERT_REQUIRED"
    conn = pool._new_conn()
    assert isinstance(conn, _ScopedHTTPSConnection)
    assert conn.transport is t
    assert conn.cert_reqs in ("CERT_REQUIRED", ssl.CERT_REQUIRED)
    assert conn.ca_certs == "C:/fake/ca.pem"
    assert conn.ca_cert_dir == "C:/fake/capath"
    assert conn.ca_cert_data == "PEM"
    assert conn.ssl_context is ctx
    assert conn.server_hostname == "sni.example"
    assert conn.timeout == 1.25


def test_scoped_transport_threads_per_request_timeout_and_urllib3_timeout(monkeypatch):
    sock = _RecordingSocket()
    t = _make_transport(sock, timeout=9.0)
    resolve_timeouts = []
    monkeypatch.setattr(
        t, "resolve",
        lambda host, timeout=None: (resolve_timeouts.append(timeout), ["198.51.100.1"])[1],
    )
    assert t.tcp_connect("portal.example", 443, timeout=0.75) is True
    assert resolve_timeouts[-1] == 0.75
    assert ("timeout", 0.75) in sock.events

    sock2 = _RecordingSocket()
    t2 = _make_transport(sock2, timeout=9.0)
    assert t2.tcp_connect("198.51.100.2", 443, timeout=Timeout(total=0.4, connect=2.0)) is True
    assert ("timeout", 0.4) in sock2.events


def test_direct_session_scopes_ipv4_without_mutating_global_urllib3(monkeypatch):
    orig_family = urllib3_connection.allowed_gai_family
    orig_pools = dict(poolmanager.pool_classes_by_scheme)
    seen_families = []

    def fake_getaddrinfo(host, port, family=0, socktype=0):
        seen_families.append(family)
        raise socket.gaierror("offline test")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with engine.direct_session() as session:
        adapter = session.get_adapter("https://example.com")
        with pytest.raises(requests.ConnectionError):
            adapter.send(requests.Request("GET", "http://example.com/").prepare(), timeout=0.5)
    assert seen_families and all(f == socket.AF_INET for f in seen_families)
    assert urllib3_connection.allowed_gai_family is orig_family
    assert poolmanager.pool_classes_by_scheme == orig_pools


@pytest.mark.parametrize("interface", [None, "", "   "])
def test_wifi_renew_rejects_missing_interface(monkeypatch, interface):
    called = []
    monkeypatch.setattr(engine.subprocess, "run", lambda *a, **kw: called.append(a))
    assert engine.wifi_renew(interface, LOG, wait=lambda: True) is False
    assert called == []


def test_route_recover_checks_single_instance(monkeypatch):
    monkeypatch.setattr(engine, "ensure_single_instance", lambda log: False)
    monkeypatch.setattr(engine, "_route_roles", lambda observer, ssid: (None, None, None))
    called = []
    monkeypatch.setattr(engine, "_build_route_guard", lambda *a, **kw: called.append(a))
    ns = argparse.Namespace(
        apply=None, auto=False, yes=False, recover=True, ssid="SNNU", json=False,
    )
    assert engine.route(FakeSession(), ns, LOG) == 1
    assert called == []


def test_bounded_reads_stream_and_close_responses(monkeypatch):
    events = {"chunks": 0, "closed": 0}

    class StreamingResp:
        status_code = 200
        url = "http://example.com/"
        headers = {}
        encoding = "utf-8"

        def iter_content(self, chunk_size=1):
            for _ in range(1000):
                events["chunks"] += 1
                yield b"a" * 300

        def close(self):
            events["closed"] += 1

    class StreamSession:
        def get(self, url, **kwargs):
            assert kwargs.get("stream") is True
            return StreamingResp()

    raw = engine.decode_body(StreamingResp(), limit=512)
    assert len(raw) == 512
    assert events["chunks"] == 2
    events["chunks"] = 0
    events["closed"] = 0
    spec = engine.DEFAULT_PROBES[0]
    engine.probe_online(StreamSession(), probes=(spec,))
    assert events["closed"] == 1
    assert events["chunks"] <= 670

    events["chunks"] = 0
    events["closed"] = 0
    engine.verify_site(StreamSession(), spec)
    assert events["closed"] == 1

    events["chunks"] = 0
    events["closed"] = 0
    engine._scoped_site_probe(StreamSession(), spec, (1.0, 1.0))
    assert events["closed"] == 1

    t = _make_transport()
    events["chunks"] = 0
    events["closed"] = 0
    monkeypatch.setattr(
        requests, "Session",
        lambda: SimpleNamespace(
            trust_env=True, mount=lambda *a: None,
            get=lambda url, **kw: (
                StreamingResp() if kw.get("stream") is True
                else (_ for _ in ()).throw(AssertionError("stream=True required"))
            ),
            close=lambda: None,
        ),
    )
    res = t.http_probe("http://portal.example/")
    assert len(res.body) == 512
    assert events["chunks"] == 2
    assert events["closed"] == 1


def test_fix_bypass_refreshes_and_shares_matcher_with_status(monkeypatch, capsys):
    reg = FakeRegistry(values={"ProxyEnable": 1, "ProxyServer": "127.0.0.1:7897",
                               "ProxyOverride": "localhost;202.117.144.205:*"})
    refreshed = []
    import campus_windows
    monkeypatch.setattr(engine, "winreg", reg)
    monkeypatch.setattr(engine, "read_proxy_settings", lambda: {
        "enable": 1, "server": "127.0.0.1:7897", "bypass": reg.values["ProxyOverride"],
    })
    monkeypatch.setattr(campus_windows, "default_refresh", lambda: (refreshed.append(True), True)[1])
    assert engine.fix_bypass(LOG) is True
    assert refreshed == [True]
    assert reg.values["ProxyOverride"] == "localhost;202.117.144.205:*;net.snnu.edu.cn"

    reg.values["ProxyOverride"] = "202.117.144.205:*;net.snnu.edu.cn:*"
    monkeypatch.setattr(engine, "wifi_state", lambda interface=None: ("SNNU", "已连接"))
    monkeypatch.setattr(engine, "resolve_port", lambda sess, requested: (8601, "fake"))
    monkeypatch.setattr(engine, "portal_reachable", lambda sess, port: True)
    monkeypatch.setattr(engine, "probe_online", lambda sess: [])
    monkeypatch.setattr(engine, "read_status_page", lambda sess, port: None)
    monkeypatch.setattr(engine, "get_credentials", lambda: None)
    engine.status(FakeSession(), argparse.Namespace(port=8601, ssid="SNNU"))
    out = capsys.readouterr().out
    assert "已包含 Portal 地址" in out


def test_isp_account_format_avoids_double_suffix(capsys, monkeypatch):
    assert format_login_account("20210001@mobile", "isp", "mobile") == "20210001@mobile"
    assert format_login_account("20210001@unicom", "isp", "mobile") == "20210001@mobile"
    assert format_login_account("20210001", "isp", "mobile") == "20210001@mobile"
    assert format_login_account("20210001@mobile", "isp", "") == "20210001@mobile"

    captured = []
    adapters = RepairAdapters(
        wifi_state=lambda: ("SNNU", "已连接"),
        wifi_reconnect=lambda ssid: True,
        resolve_port=lambda s, r: (8601, "fake"),
        portal_reachable=lambda s, p: True,
        probe_online=lambda s: (False, ""),
        login=lambda *a: (captured.append(a), (False, "stop"))[1],
    )
    repair_service(
        object(), RepairOptions(ssid="SNNU", operator="mobile", account_format="isp"),
        lambda: 0.0, adapters, lambda: ("20210001@mobile", "pw"),
    )
    assert captured[0][1] == "20210001@mobile"

    monkeypatch.setattr(engine, "wifi_state", lambda: ("SNNU", "已连接"))
    monkeypatch.setattr(engine, "resolve_port", lambda s, p: (8601, "fake"))
    monkeypatch.setattr(engine, "portal_reachable", lambda s, p: True)
    monkeypatch.setattr(engine, "get_credentials", lambda: ("20210001@mobile", "pw"))
    engine.dry_run(FakeSession(), argparse.Namespace(port=8601, account_format="isp", yys="mobile"), LOG)
    out = capsys.readouterr().out
    assert "@@" not in out
    assert len(out.split("将提交的载荷 : ")[1].splitlines()[0]) < 120


def test_parse_status_page_prefers_online_marker_and_login_short_circuits(monkeypatch):
    page = "<div>当前登录账号：<span>20210001@mobile</span></div><script>var tip='验证码';</script>"
    result = parse_status_page(page, expected_account="20210001")
    assert result.status is PortalStatus.ONLINE
    assert result.account == "20210001"

    session = FakeSession()
    session.route(BASE + "/snnuportal/login.jsp", FakeResponse(200, "<html>login</html>"))
    monkeypatch.setattr(
        engine, "read_status_page",
        lambda *a, **kw: StatusPageResult(
            PortalStatus.NEEDS_USER, error_code=E_AUTH_CAPTCHA, detail="需要验证码"
        ),
    )
    outcome = engine.portal_login_detailed(session, "20210001", "pw", "mobile", 8601, LOG)
    assert outcome.ok is False
    assert outcome.status is PortalStatus.NEEDS_USER
    assert outcome.error_code == E_AUTH_CAPTCHA
    assert outcome.no_login_sent is True
    assert session.posts() == []


@pytest.mark.parametrize("exc_cls", [CampusDeadlineExpired, ModuleNotFoundError])
def test_captcha_does_not_swallow_deadline_or_import_error(exc_cls):
    session = FakeSession()
    session.route(BASE + "/snnuportal/captcha.jpg", FakeResponse(200, b"img", headers={"Content-Type": "image/jpeg"}))

    def boom(_image):
        raise exc_cls("stop")

    with pytest.raises(exc_cls):
        captcha.login_with_captcha(
            session, CAPTCHA_FORM, BASE + "/snnuportal/login.jsp",
            {"account": "20210001"}, {}, lambda r: (r.text, None),
            recognize=boom, max_attempts=2,
        )


def test_captcha_lockout_and_refresh_error_handling():
    for msg in ("账号已锁定", "账户冻结", "尝试次数过多", "操作过于频繁"):
        session = FakeSession()
        session.route(BASE + "/snnuportal/captcha.jpg", FakeResponse(200, b"img", headers={"Content-Type": "image/jpeg"}))
        session.route(BASE + "/snnuportal/login", FakeResponse(200, msg))
        outcome = captcha.login_with_captcha(
            session, CAPTCHA_FORM, BASE + "/snnuportal/login.jsp",
            {"account": "20210001"}, {}, lambda r: (r.text, None),
            recognize=lambda _img: "1234", max_attempts=2,
        )
        assert outcome.status is PortalStatus.NEEDS_USER
        assert outcome.error_code == E_AUTH_REJECTED
        assert len(session.posts()) == 1

    # Refresh error is handled separately (only one GET to page_url after failed attempt)
    session = FakeSession()
    session.route(BASE + "/snnuportal/captcha.jpg", FakeResponse(200, b"img", headers={"Content-Type": "image/jpeg"}))
    session.route(BASE + "/snnuportal/login", FakeResponse(200, "验证码错误"))
    session.route(BASE + "/snnuportal/login.jsp", requests.ConnectionError("refresh failed"))
    outcome = captcha.login_with_captcha(
        session, CAPTCHA_FORM, BASE + "/snnuportal/login.jsp",
        {"account": "20210001"}, {}, lambda r: (r.text, None),
        recognize=lambda _img: "1234", max_attempts=2,
    )
    assert outcome.status is PortalStatus.NEEDS_USER
    assert "刷新验证码页面失败" in outcome.detail
    refreshes = [c for c in session.calls if c["url"].endswith("login.jsp")]
    assert len(refreshes) == 1


def test_snnu_ops_non_web_scopes_wifi_state_to_interface(monkeypatch):
    seen_interfaces = []
    report = types.SimpleNamespace(
        adapters=[types.SimpleNamespace(name="WLAN", if_index=5)],
        ip_addresses=[{"if_index": 5, "address_family": "IPv4", "ip_address": "192.0.2.5"}],
    )
    observer = types.SimpleNamespace(observe=lambda target_ssid=None: report,
                                     route_lookup=lambda target: None)
    monkeypatch.setattr(
        engine, "wifi_state",
        lambda interface=None: (seen_interfaces.append(interface), ("OTHER", "connected"))[1],
    )
    ops = engine._snnu_ops(FakeSession(), observer, LOG, "WLAN", require_web=False)
    ops.repair(FakeSession(), RepairOptions(ssid="SNNU", operator="mobile"))
    assert seen_interfaces == ["WLAN"]


def test_check_redirect_target_and_bool_port():
    # scheme mismatch rejected
    ok, _t, _e = check_redirect_target(
        "https://202.117.144.205:8601/snnuportal/userstatus.jsp", BASE,
        allowed_paths=("/snnuportal/userstatus.jsp",),
    )
    assert ok is False
    # default port normalization
    ok, _t, _e = check_redirect_target(
        "http://202.117.144.205:80/snnuportal/userstatus.jsp",
        "http://202.117.144.205",
        allowed_paths=("/snnuportal/userstatus.jsp",),
    )
    assert ok is True
    ok, _t, _e = check_redirect_target(
        "https://202.117.144.205/snnuportal/userstatus.jsp",
        "https://202.117.144.205:443",
        allowed_paths=("/snnuportal/userstatus.jsp",),
    )
    assert ok is True
    # bare endswith rejected, slash boundary allowed for relative suffix
    ok, _t, _e = check_redirect_target(
        "/evil/snnuportal/userstatus.jsp", BASE,
        allowed_paths=("/snnuportal/userstatus.jsp",),
    )
    assert ok is False
    ok, _t, _e = check_redirect_target(
        "/snnuportal/fakeuserstatus.jsp", BASE,
        allowed_paths=("userstatus.jsp",),
    )
    assert ok is False
    ok, _t, _e = check_redirect_target(
        "/snnuportal/userstatus.jsp", BASE,
        allowed_paths=("userstatus.jsp",),
    )
    assert ok is True
    # bool port rejected
    assert RepairOptions.from_mapping({"port": True}).port is None
    assert RepairOptions.from_mapping({"port": False}).port is None
    assert RepairOptions.from_mapping({"port": 8601}).port == 8601
