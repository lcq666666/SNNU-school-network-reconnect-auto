# -*- coding: utf-8 -*-
"""Fail-closed Windows interface-scoped transport for P7.5-2."""
from __future__ import annotations

import inspect
import ipaddress
import random
import socket
import ssl
import struct
import threading
from types import SimpleNamespace
from typing import Iterable, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.poolmanager import PoolManager

IP_UNICAST_IF = 31

#: Clash/Mihomo TUN fake-ip 段：解析结果落入此段说明 DNS 被 hijack，
#: 该地址是代理黑洞，绝不能当真实目标连接（失败关闭）。
FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def is_fake_ip(value) -> bool:
    try:
        return ipaddress.IPv4Address(str(value)) in FAKE_IP_NETWORK
    except (ValueError, TypeError):
        return False


class FakeIpResolutionError(OSError):
    """DNS 只回 198.18.0.0/15 fake-ip（TUN dns-hijack）：解析不可信，
    不是目标站点不可达。调用方须把它判为探测不可信而非公网失败，
    否则代理正常时也会误判假死并触发重认证（2026-12-28 12:04）。"""

_shared_ssl_context = None
_shared_ssl_lock = threading.Lock()


def shared_ssl_context() -> ssl.SSLContext:
    """进程级共享 TLS 上下文：certifi 根证书只加载一次。

    2026-12-25 本机实测（已安装版 OpenSSL 3.0.16；同为 3.0 系的
    OpenSSL 3.0.18 环境复现）：``load_verify_locations(certifi)``
    单次约 3.2 CPU 秒；requests/urllib3 默认每条新 HTTPS 连接都
    重新加载，
    接口验证每轮多站 HTTPS 因此烧掉十余 CPU 秒（verify(ethernet)
    实测 13.5 CPU 秒，共享上下文后 0.03~0.06 CPU 秒）。信任根仍为
    certifi，与 requests 默认 ``verify=True`` 一致，不改变证书校验
    语义；首次调用的一次性加载成本由调用方预热线程承担。
    """
    global _shared_ssl_context
    ctx = _shared_ssl_context
    if ctx is not None:
        return ctx
    with _shared_ssl_lock:
        if _shared_ssl_context is None:
            try:
                import certifi
            except ImportError:  # certifi 是 requests 的硬依赖，正常不会缺
                _shared_ssl_context = ssl.create_default_context()
            else:
                _shared_ssl_context = ssl.create_default_context(
                    cafile=certifi.where())
        return _shared_ssl_context


def apply_shared_ssl_context(kwargs: dict) -> dict:
    """为连接池参数注入共享 SSL 上下文（原地修改并返回 kwargs）。

    仅处理默认信任根路径：调用方显式传入 ssl_context、自定义 CA
    文件/目录/数据时原样保留其语义，不注入共享上下文、不丢弃
    ca_* 参数。默认路径（无 CA 参数，或 ca_certs 恰为 certifi
    默认包）才注入共享上下文并移除 ca_*，避免 urllib3 每条连接
    重复 load_verify_locations。
    """
    if kwargs.get("ssl_context"):
        return kwargs
    if kwargs.get("ca_cert_dir") or kwargs.get("ca_cert_data"):
        return kwargs
    ca_certs = kwargs.get("ca_certs")
    if ca_certs:
        try:
            import certifi
        except ImportError:
            return kwargs

        def _norm(path) -> str:
            return str(path).replace("\\", "/").rstrip("/").lower()

        if _norm(ca_certs) != _norm(certifi.where()):
            return kwargs
    kwargs["ssl_context"] = shared_ssl_context()
    kwargs.pop("ca_certs", None)
    kwargs.pop("ca_cert_dir", None)
    kwargs.pop("ca_cert_data", None)
    return kwargs


def _qname(name: str) -> bytes:
    labels = str(name).rstrip(".").split(".")
    if not labels or any(not label or len(label) > 63 for label in labels):
        raise ValueError("invalid DNS name")
    return b"".join(bytes([len(label)]) + label.encode("idna") for label in labels) + b"\0"


class _ScopedHTTPConnection(HTTPConnection):
    def __init__(self, *args, **kwargs):
        self.transport = kwargs.pop("transport", None)
        for key in ("cert_reqs", "ca_certs", "ca_cert_dir", "ca_cert_data",
                    "ssl_context", "server_hostname"):
            kwargs.pop(key, None)
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        from urllib3.exceptions import NewConnectionError
        transport = self.transport
        if transport is None:
            raise NewConnectionError(
                self, "interface-scoped connection without transport (fail-closed)")
        try:
            return transport._connect_socket(self.host, self.port, timeout=self.timeout)
        except OSError as exc:
            raise NewConnectionError(self, str(exc)) from exc


class _ScopedHTTPSConnection(HTTPSConnection):
    def __init__(self, *args, **kwargs):
        self.transport = kwargs.pop("transport", None)
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        from urllib3.exceptions import NewConnectionError
        transport = self.transport
        if transport is None:
            raise NewConnectionError(
                self, "interface-scoped connection without transport (fail-closed)")
        try:
            return transport._connect_socket(self.host, self.port, timeout=self.timeout)
        except OSError as exc:
            raise NewConnectionError(self, str(exc)) from exc
    def connect(self):
        import ssl
        try:
            return super().connect()
        except NotImplementedError as exc:
            raise ssl.SSLError(str(exc)) from exc

class _ScopedPool(HTTPConnectionPool):
    ConnectionCls = _ScopedHTTPConnection

    def __init__(self, host, port=None, transport=None, **kwargs):
        self.transport = transport
        super().__init__(host, port=port, **kwargs)

    def _new_conn(self):
        conn = super()._new_conn()
        conn.transport = self.transport
        return conn


class _ScopedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _ScopedHTTPSConnection

    def __init__(self, host, port=None, transport=None, **kwargs):
        self.transport = transport
        # 默认信任根由共享上下文承载；显式上下文/自定义 CA 原样保留。
        apply_shared_ssl_context(kwargs)
        super().__init__(host, port=port, **kwargs)

    def _new_conn(self):
        conn = super()._new_conn()
        if hasattr(self, "_prepare_conn") and getattr(conn, "cert_reqs", None) is None:
            conn = self._prepare_conn(conn)
        conn.transport = self.transport
        return conn


class _ScopedPoolManager(PoolManager):
    def __init__(self, transport, *args, **kwargs):
        self.transport = transport
        super().__init__(*args, **kwargs)
        # F75-11：urllib3 的 ``PoolManager.__init__`` 把**模块级共享 dict**
        # ``pool_classes_by_scheme`` 直接挂到实例上；就地修改它会污染同进程内
        # 所有普通 ``HTTPAdapter``（它们随后建出的受限 pool 因缺 transport 而抛
        # AttributeError）。这里改为给本实例一份独立副本。
        self.pool_classes_by_scheme = dict(self.pool_classes_by_scheme)
        self.pool_classes_by_scheme["http"] = _ScopedPool
        self.pool_classes_by_scheme["https"] = _ScopedHTTPSPool

    def _new_pool(self, scheme, host, port, request_context=None):
        context = dict(request_context or {})
        context.pop("scheme", None)
        context.pop("host", None)
        context.pop("port", None)
        context.pop("transport", None)
        pool_cls = self.pool_classes_by_scheme[scheme]
        return pool_cls(host, port=port, transport=self.transport, **context)

class _ScopedAdapter(HTTPAdapter):
    def __init__(self, transport):
        self.transport = transport
        super().__init__()

    def cert_verify(self, conn, url, verify, cert):
        # verify=True 时根证书由共享 SSL 上下文承载（见
        # shared_ssl_context），不得再把 certifi 路径写回连接，
        # 否则 urllib3 每条连接都会重复加载根证书。
        if verify is True:
            conn.cert_reqs = "CERT_REQUIRED"
            conn.ca_certs = None
            conn.ca_cert_dir = None
            if cert:
                conn.cert_file = cert[0] if isinstance(cert, tuple) else cert
                conn.key_file = (cert[1] if isinstance(cert, tuple)
                                 and len(cert) > 1 else None)
            return
        # verify=False / 自定义 CA 路径：脱离共享上下文，避免 urllib3
        # 把 CERT_NONE / 自定义根证书写进进程级共享对象。urllib3 把
        # ssl_context 存在连接池的 conn_kw 里，一并清除。
        conn.ssl_context = None
        conn_kw = getattr(conn, "conn_kw", None)
        if isinstance(conn_kw, dict):
            conn_kw.pop("ssl_context", None)
        return super().cert_verify(conn, url, verify, cert)

    def send(self, request, stream=False, timeout=None, verify=True,
             cert=None, proxies=None):
        from requests.exceptions import ProxyError
        if proxies:
            raise ProxyError("interface-scoped transport rejects proxies")
        return super().send(request, stream=stream, timeout=timeout,
                            verify=verify, cert=cert, proxies=proxies)
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self.poolmanager = _ScopedPoolManager(
            self.transport, num_pools=connections, maxsize=maxsize,
            block=block, **pool_kwargs)


class InterfaceTransport:
    """Every created socket is constrained to one physical Windows interface."""

    def __init__(self, if_index: int, source_ip: str,
                 dns_servers: Iterable[str], *, timeout: float = 3.0,
                 platform: Optional[str] = None, socket_factory=socket.socket):
        if platform is not None and platform.lower() != "win32":
            raise OSError("interface binding requires Windows")
        if type(if_index) is not int or not 0 < if_index < 2**24:
            raise ValueError("invalid interface index")
        try:
            ip = ipaddress.IPv4Address(source_ip)
        except (ValueError, TypeError):
            raise ValueError("invalid source address")
        if ip.is_unspecified or ip.is_loopback or ip.is_link_local or ip.is_multicast:
            raise ValueError("invalid source address")
        # fake-ip 段的“DNS 服务器”（如 Meta 198.18.0.2）只会回 fake-ip，
        # 剔除；剔除后无真实 DNS 则失败关闭，Portal 字面 IP 不受影响。
        servers = [v for v in dns_servers if not is_fake_ip(v)]
        if any(not self._is_ipv4(value) for value in servers):
            raise ValueError("explicit IPv4 DNS servers required")
        # 无真实 DNS 时仍可建绑卡会话：Portal 走字面 IP 不需要解析，
        # 域名解析返回 [] 失败关闭，绝不因 DNS 缺失死锁恢复。
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.if_index = if_index
        self.source_ip = str(ip)
        self.dns_servers = servers
        self.timeout = float(timeout)
        self.socket_factory = socket_factory
        self.interface_bound = True
        self._resolve_state = threading.local()

    @staticmethod
    def _is_ipv4(value):
        try:
            ipaddress.IPv4Address(value)
            return True
        except (ValueError, TypeError):
            return False

    def _new_socket(self, sock_type=socket.SOCK_STREAM):
        sock = self.socket_factory(socket.AF_INET, sock_type)
        try:
            packed = struct.pack("!I", self.if_index)
            sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, packed)
            if sock.getsockopt(socket.IPPROTO_IP, IP_UNICAST_IF) != self.if_index:
                raise OSError("IP_UNICAST_IF readback mismatch")
            sock.bind((self.source_ip, 0))
            return sock
        except Exception:
            sock.close()
            raise

    def _effective_timeout(self, timeout=None) -> float:
        if timeout is None:
            return self.timeout
        if hasattr(timeout, "connect_timeout"):
            candidates = [
                v for v in (timeout.connect_timeout, getattr(timeout, "total", None))
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
            ]
            if candidates:
                return float(min(candidates))
            return self.timeout
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
            return float(timeout)
        return self.timeout

    def _resolve_with_timeout(self, host, eff_timeout):
        if getattr(self.resolve, "__func__", None) is InterfaceTransport.resolve:
            return self.resolve(host, timeout=eff_timeout)
        try:
            params = inspect.signature(self.resolve).parameters.values()
        except (TypeError, ValueError):
            return self.resolve(host)
        if any(p.kind is inspect.Parameter.VAR_KEYWORD or p.name == "timeout"
               for p in params):
            return self.resolve(host, timeout=eff_timeout)
        return self.resolve(host)

    def _connect_socket(self, host, port, timeout=None):
        eff_timeout = self._effective_timeout(timeout)
        if self._is_ipv4(host):
            if is_fake_ip(host):
                raise FakeIpResolutionError(
                    "fake-ip address rejected: %s" % host)
            addresses = [host]
        elif timeout is None:
            addresses = self.resolve(host)
        else:
            addresses = self._resolve_with_timeout(host, eff_timeout)
        if not addresses and getattr(self._resolve_state, "fake_ip", False):
            raise FakeIpResolutionError(
                "fake-ip DNS answer for %s (198.18.0.0/15 hijack); "
                "no real address resolved" % host)
        last = None
        for address in addresses:
            sock = self._new_socket()
            try:
                sock.settimeout(eff_timeout)
                sock.connect((address, port))
                return sock
            except Exception as exc:
                last = exc
                sock.close()
        raise OSError("scoped connection failed") from last

    def tcp_connect(self, host, port, timeout=None):
        try:
            sock = self._connect_socket(host, port, timeout=timeout)
            sock.close()
            return True
        except OSError:
            return False

    def _dns_query(self, name, server, timeout=None):
        query_id = random.randrange(1, 65535)
        qname = _qname(name)
        query = (struct.pack("!HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
                 + qname + struct.pack("!HH", 1, 1))
        sock = self._new_socket(socket.SOCK_DGRAM)
        try:
            sock.settimeout(self._effective_timeout(timeout))
            sock.connect((server, 53))
            sock.send(query)
            data = sock.recv(4096)
            if len(data) < 12 or data[:2] != struct.pack("!H", query_id):
                return []
            flags, questions, answers = struct.unpack("!HHH", data[2:8])
            if (not flags & 0x8000 or flags & 0x0200
                    or flags & 0x000F != 0 or questions != 1):
                return []
            if data[12:12 + len(qname)] != qname:
                return []
            offset = 12 + len(qname) + 4
            result = []
            for _ in range(answers):
                if offset + 12 > len(data):
                    return []
                if data[offset] & 0xC0 == 0xC0:
                    pointer = struct.unpack("!H", data[offset:offset + 2])[0] & 0x3FFF
                    if pointer < 12 or pointer >= len(data):
                        return []
                    offset += 2
                else:
                    while offset < len(data) and data[offset]:
                        step = data[offset]
                        if step > 63 or offset + step >= len(data):
                            return []
                        offset += step + 1
                    offset += 1
                if offset + 10 > len(data):
                    return []
                rtype, rclass, _, rdlength = struct.unpack(
                    "!HHIH", data[offset:offset + 10])
                offset += 10
                if offset + rdlength > len(data):
                    return []
                if rtype == 1 and rclass == 1 and rdlength == 4:
                    result.append(socket.inet_ntoa(data[offset:offset + 4]))
                offset += rdlength
            return result
        finally:
            sock.close()

    def resolve(self, name, timeout=None):
        # 线程局部标记：并行探测共用同一 transport 时互不污染。
        # 无真实 DNS（全为 fake-ip 服务器被剔除）同样是 hijack 证据。
        self._resolve_state.fake_ip = not self.dns_servers
        for server in self.dns_servers:
            try:
                if timeout is None:
                    result = self._dns_query(name, server)
                else:
                    result = self._dns_query(name, server, timeout=timeout)
                real = [addr for addr in result if not is_fake_ip(addr)]
                if real:
                    self._resolve_state.fake_ip = False
                    return real
                if result:
                    # 全 fake-ip：该 DNS 已被 hijack，换下一台继续找真实 IP；
                    # 全军覆没返回 [] 并保留标记，供 _connect_socket 分类。
                    self._resolve_state.fake_ip = True
            except OSError:
                continue
        return []

    def dns_resolve(self, name):
        return bool(self.resolve(name))

    def bind_session(self, session: requests.Session) -> bool:
        session.trust_env = False
        adapter = _ScopedAdapter(self)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return True

    @staticmethod
    def _read_bounded(response, limit: int) -> bytes:
        iter_content = getattr(response, "iter_content", None)
        if callable(iter_content):
            chunks = []
            total = 0
            for chunk in iter_content(chunk_size=min(4096, limit)):
                if not chunk:
                    continue
                need = limit - total
                chunks.append(chunk[:need])
                total += min(len(chunk), need)
                if total >= limit:
                    break
            return b"".join(chunks)
        raw_stream = getattr(response, "raw", None)
        if raw_stream is not None and callable(getattr(raw_stream, "read", None)):
            return bytes(raw_stream.read(limit) or b"")[:limit]
        raw = getattr(response, "content", None)
        return b"" if raw is None else bytes(raw)[:limit]

    def http_probe(self, url, timeout=None):
        session = requests.Session()
        response = None
        try:
            self.bind_session(session)
            response = session.get(url, allow_redirects=False, stream=True,
                                   timeout=timeout or self.timeout,
                                   headers={"User-Agent": "CampusReconnect-netdiag/1.0"})
            raw = self._read_bounded(response, 512)
            body = raw[:512].decode(response.encoding or "utf-8", errors="replace")
            return SimpleNamespace(status_code=response.status_code,
                                   redirected=bool(300 <= response.status_code < 400),
                                   redirect_url=response.headers.get("Location", "")
                                   if 300 <= response.status_code < 400 else "",
                                   final_url=response.url or "", body=body, error="")
        except requests.RequestException as exc:
            return SimpleNamespace(status_code=0, redirected=False,
                                   redirect_url="", final_url="", body="", error=type(exc).__name__)
        finally:
            if response is not None:
                response.close()
            session.close()
