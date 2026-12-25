# -*- coding: utf-8 -*-
"""V0.13.10 CPU 修复：共享 SSL 上下文 / 验证缓存退避 / 自适应采集 / 日志降噪。

背景（2026-12-25 本机实测，已安装版 OpenSSL 3.0.16、同系
3.0.18 环境复现）：requests/urllib3 默认每条新 HTTPS 连接重复
``load_verify_locations(certifi)``，单次约 3.2 CPU 秒；接口验证
每轮多站 HTTPS 使后台进程平均占满约 82% 单核。修复后 verify(ethernet)
CPU 13.5s -> 0.03~0.06s。本文件全程假件，零真实网络。
"""
from __future__ import annotations

import logging
import ssl
import threading
from types import SimpleNamespace

import campus_reconnect as cr
import campus_transport as tr
from campus_tray_observer import TraySnapshotSource
from tests.fakes import FakePathEngine, FakeResponse, FakeSession


def _title_page(spec) -> FakeResponse:
    if spec.mode == cr.PROBE_EXACT:
        return FakeResponse(200, spec.expect, url=spec.url)
    body = ("<HTML><HEAD><TITLE>%s</TITLE></HEAD><BODY>%s</BODY></HTML>"
            % (spec.expect, spec.expect))
    return FakeResponse(200, body, url=spec.url)


def _healthy_session() -> FakeSession:
    session = FakeSession()
    for spec in [cr.VERIFY_GATE] + list(cr.VERIFY_CROSS):
        session.route(spec.url, _title_page(spec))
    return session


def _eth(source_ip="10.0.0.5", **kwargs) -> cr.PathVerificationRequest:
    return cr.PathVerificationRequest(
        role=cr.PATH_ROLE_ETHERNET, interface_index=12,
        source_ip=source_ip, interface_alias="Ethernet",
        gateway="10.0.0.1", dns_servers=("10.0.0.1",), **kwargs)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _verifier(clock, healthy=True, **kwargs):
    made = []

    def factory():
        made.append(1)
        return _healthy_session() if healthy else FakeSession()

    verifier = cr.PathVerifier(
        FakePathEngine(), session_factory=factory,
        cache_enabled=True, clock=clock, **kwargs)
    return verifier, made


# --------------------------------------------------------------------------- #
# 共享 SSL 上下文
# --------------------------------------------------------------------------- #
def test_shared_ssl_context_is_singleton():
    assert tr.shared_ssl_context() is tr.shared_ssl_context()


def test_scoped_pool_injects_shared_context_and_drops_ca_certs():
    import certifi
    pool = tr._ScopedHTTPSPool("example.com", transport=object(),
                               ca_certs=certifi.where())
    # urllib3 把 ssl_context 存在连接池 conn_kw 中
    assert pool.conn_kw.get("ssl_context") is tr.shared_ssl_context()
    assert pool.ca_certs is None


def test_scoped_pool_preserves_explicit_context_and_custom_ca():
    ctx = ssl.create_default_context()
    pool = tr._ScopedHTTPSPool(
        "example.com", transport=object(), ssl_context=ctx,
        ca_certs="C:/fake/ca.pem", ca_cert_dir="C:/fake/capath",
        ca_cert_data="PEM")
    assert pool.conn_kw.get("ssl_context") is ctx
    assert pool.ca_certs == "C:/fake/ca.pem"
    assert pool.ca_cert_dir == "C:/fake/capath"
    # 自定义 CA 且无显式上下文：不注入共享上下文，保留原语义
    pool2 = tr._ScopedHTTPSPool("example.com", transport=object(),
                                ca_certs="C:/fake/ca.pem")
    assert "ssl_context" not in pool2.conn_kw
    assert pool2.ca_certs == "C:/fake/ca.pem"


def test_scoped_adapter_cert_verify_true_clears_ca_certs():
    adapter = tr._ScopedAdapter(transport=object())
    conn = SimpleNamespace(cert_reqs=None, ca_certs="x", ca_cert_dir="y",
                           ssl_context=tr.shared_ssl_context())
    adapter.cert_verify(conn, "https://example.com", True, None)
    assert conn.cert_reqs == "CERT_REQUIRED"
    assert conn.ca_certs is None and conn.ca_cert_dir is None
    assert conn.ssl_context is tr.shared_ssl_context()


def test_scoped_adapter_cert_verify_false_detaches_shared_context():
    adapter = tr._ScopedAdapter(transport=object())
    conn = SimpleNamespace(
        cert_reqs=None, ca_certs=None, ca_cert_dir=None,
        ssl_context=tr.shared_ssl_context(),
        conn_kw={"ssl_context": tr.shared_ssl_context()})
    adapter.cert_verify(conn, "https://example.com", False, None)
    assert conn.cert_reqs == "CERT_NONE"
    assert conn.ssl_context is None
    assert "ssl_context" not in conn.conn_kw


# --------------------------------------------------------------------------- #
# 验证缓存 / 退避 / 单飞
# --------------------------------------------------------------------------- #
def test_verify_cache_hit_within_success_ttl():
    clock = _Clock()
    verifier, made = _verifier(clock)
    first = verifier.verify(_eth())
    second = verifier.verify(_eth())
    assert first.allows_recovery and second.allows_recovery
    assert len(made) == 1 and verifier.cache_hits == 1
    clock.now += 11.0                      # 成功 TTL 10 秒已过
    verifier.verify(_eth())
    assert len(made) == 2


def test_verify_cache_key_includes_generation_and_ip():
    clock = _Clock()
    verifier, made = _verifier(clock)
    verifier.verify(_eth(network_generation=1))
    verifier.verify(_eth(network_generation=2))     # 代次变化不命中
    verifier.verify(_eth(network_generation=2,
                         source_ip="10.0.0.6"))     # 源 IP 变化不命中
    assert len(made) == 3 and verifier.cache_hits == 0


def test_verify_failure_backoff_doubles_and_caps():
    clock = _Clock()
    verifier, made = _verifier(clock, healthy=False)
    verifier.verify(_eth())                # 失败 1：TTL 20
    verifier.verify(_eth())
    assert len(made) == 1
    clock.now += 21.0
    verifier.verify(_eth())                # 失败 2：TTL 40
    assert len(made) == 2
    clock.now += 21.0
    verifier.verify(_eth())                # 仍在 40 秒退避内
    assert len(made) == 2
    clock.now += 20.0
    verifier.verify(_eth())                # 失败 3：TTL 80
    assert len(made) == 3
    clock.now += 81.0
    verifier.verify(_eth())                # 失败 4：TTL 封顶 120
    assert len(made) == 4
    clock.now += 119.0
    verifier.verify(_eth())
    assert len(made) == 4
    clock.now += 2.0
    verifier.verify(_eth())
    assert len(made) == 5


def test_verify_unreliable_result_is_not_cached():
    clock = _Clock()
    made = []

    def factory():
        made.append(1)
        return _healthy_session()

    verifier = cr.PathVerifier(
        FakePathEngine(interface_bound=False), session_factory=factory,
        cache_enabled=True, clock=clock)
    first = verifier.verify(_eth())
    second = verifier.verify(_eth())
    assert first.reliability == cr.PATH_PROBE_UNRELIABLE
    assert second.reliability == cr.PATH_PROBE_UNRELIABLE
    assert verifier.cache_hits == 0 and verifier.probes_run == 2


def test_verify_single_flight_concurrent_same_key():
    clock = _Clock()
    made = []
    gate = threading.Event()
    entered = threading.Event()

    def factory():
        made.append(1)
        entered.set()
        gate.wait(5.0)
        return _healthy_session()

    verifier = cr.PathVerifier(
        FakePathEngine(), session_factory=factory,
        cache_enabled=True, clock=clock)
    results = []
    threads = [threading.Thread(
        target=lambda: results.append(verifier.verify(_eth())))
        for _ in range(4)]
    for thread in threads:
        thread.start()
    assert entered.wait(5.0)
    gate.set()
    for thread in threads:
        thread.join(5.0)
    assert len(results) == 4
    assert all(r.allows_recovery for r in results)
    assert len(made) == 1                  # 只真正探测一次


def test_verify_gate_bypasses_cache():
    clock = _Clock()
    verifier, made = _verifier(clock)
    verifier.verify(_eth())
    assert len(made) == 1
    result = verifier.verify_gate(_eth())  # 轻量复核必须实测
    assert result.allows_recovery
    assert len(made) == 2


def test_verify_cache_disabled_by_default():
    made = []

    def factory():
        made.append(1)
        return _healthy_session()

    verifier = cr.PathVerifier(FakePathEngine(), session_factory=factory)
    verifier.verify(_eth())
    verifier.verify(_eth())
    assert len(made) == 2


# --------------------------------------------------------------------------- #
# 自适应采集间隔
# --------------------------------------------------------------------------- #
def test_snapshot_source_adaptive_gap_after_slow_collect():
    clock = _Clock()
    calls = []

    def collect():
        calls.append(clock.now)
        clock.now += 25.0                  # 模拟单轮采集耗时 25 秒
        return SimpleNamespace()

    source = TraySnapshotSource(
        collect=collect, clock=clock, min_interval=3.0,
        spawn=lambda fn: fn())
    assert source.request(clock.now) is True
    assert calls == [1000.0]
    # 采集在 1025 完成，慢采集 gap = min(30, 25) = 25 秒
    clock.now = 1030.0
    assert source.request(clock.now) is False
    clock.now = 1049.0
    assert source.request(clock.now) is False
    clock.now = 1050.0
    assert source.request(clock.now) is True


def test_snapshot_source_fast_collect_keeps_min_interval():
    clock = _Clock()

    def collect():
        clock.now += 1.0
        return SimpleNamespace()

    source = TraySnapshotSource(
        collect=collect, clock=clock, min_interval=3.0,
        spawn=lambda fn: fn())
    assert source.request(clock.now) is True   # 1000 发起，1001 完成
    clock.now = 1002.0
    assert source.request(clock.now) is False  # min_interval 3 秒未满
    clock.now = 1004.0
    assert source.request(clock.now) is True


# --------------------------------------------------------------------------- #
# 日志降噪
# --------------------------------------------------------------------------- #
def test_log_repeated_suppresses_same_message_within_window(caplog):
    import campus_reconnect_tray as tray
    app = tray.TrayApp(logging.getLogger("campus"),
                       config=dict(tray.DEFAULT_CONFIG))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="campus"):
        assert app._log_repeated("k", logging.WARNING, "同因失败") is True
        assert app._log_repeated("k", logging.WARNING, "同因失败") is False
        assert app._log_repeated("k", logging.WARNING, "同因失败") is False
        assert app._log_repeated("k", logging.WARNING, "新原因") is True
    messages = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert messages[0] == "同因失败"
    assert "此前同因重复 2 次已省略" in messages[1]
