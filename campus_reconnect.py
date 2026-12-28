# -*- coding: utf-8 -*-
"""SNNU 校园网自动重连助手 (Windows / Python 3.10+)

2026-10-13 对线上 Portal 的实测结论:
  GET  http://202.117.144.205/                          -> JS 跳转到 :8601 登录页
  GET  http://202.117.144.205:8601/snnuportal/login.jsp -> 302 userstatus.jsp, 下发 JSESSIONID
  POST http://202.117.144.205:8601/snnuportal/login     -> 302 userstatus.jsp
  GET  http://202.117.144.205:8601/snnuportal/userstatus.jsp -> 在线状态页 (GB2312)
  登录字段: sourceurl=null, account, password, yys=mobile|unicom|telecom, issave=
  根页面会在 8601/8602/8603/8605/8609 等端口间轮询跳转, 脚本动态解析该端口;
  登录页当前无验证码; 失败的登录不会影响已有在线会话;
  成功的判定 = userstatus.jsp 出现"当前登录账号"且账号字段与本次提交**完整一致**,
  且直连公网探测通过(严格匹配响应结构, 不再用任意正文子串)。

命令:
  configure   交互式保存账号密码到 Windows 凭据管理器
  status      诊断: Wi-Fi / Portal / 公网探测 / 系统代理绕过列表
  once        执行一次重连 (--dry-run 预检; --force 在线强制, 会提交真实凭据)
  watch       常驻监测, 掉线自动重连 (单实例保护, 重复启动自动退出)
  netcheck    V0.3 P1 只读三轴网络健康检查(有线/无线/系统), 只给决策不切换
  failover    V0.3 P3 只读故障切换监测(运行 11 态状态机, 不执行任何动作)
  snnu        V0.3 P4 SNNU 备用链路与接口绑定认证(默认只读识别; --auth 受控认证)
  route       V0.3 P5 受控路由切换与路由卫士(默认只读快照; --recover/--apply/--auto 受控)
  fix-bypass  把 Portal 地址写入系统代理绕过列表(注册表), Edge 无需关代理即可打开登录页

安全边界: 不执行注销(logoff), 不修改 Clash Verge 配置, 不明文保存密码, 日志不含密码。
"""
from __future__ import annotations

import argparse
import getpass
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

try:
    import keyring
    import requests
except ImportError:
    print("缺少依赖，请先运行: py -m pip install requests keyring")
    raise SystemExit(2)

from campus_core import (E_AUTH_CAPTCHA, E_AUTH_DEVICE_LIMIT, E_AUTH_REJECTED, E_PORTAL_STRUCTURE_UNKNOWN,
                         E_PORTAL_UNREACHABLE, KNOWN_PORTS, MAX_BODY_BYTES, PROBE_EXACT,
                         PROBE_HTML_TITLE, BrowserLaunchResult, PortalResolution,
                         PortalStatus, ProbeResult, ProbeSpec, RepairAdapters,
                         RepairOptions, RepairResult, LoginOutcome,
                         SingleInstanceResult, StatusPageResult, TimerTable, __version__,
                         check_redirect_target, classify_network,
                         extract_error_hint, format_login_account, normalize_account,
                         parse_status_page, probe_matches,
                         repair_service, resolve_url)
from campus_failover import (FailoverMode, FailoverPolicy,
                             NetworkFailoverManager, format_tick)
from campus_network import (DEFAULT_HTTP_TARGETS, DEFAULT_TCP_TARGETS,
                            PORTAL_HINTS, NetworkObserver, WindowsProbeEngine,
                            evaluate, format_snapshot, resolve_roles)
from campus_route_guard import (CompositeExecutor, MetricExecutor, RouteGuard,
                                RouteJournal, build_windows_route_ops,
                                format_route_change, format_route_snapshot)
from campus_snnu import (InterfaceBinding, SnnuBackupExecutor, SnnuBackupLink,
                         SnnuOps, format_backup_result)
from campus_windows import (CredentialStore, SingleInstanceGuard, WifiInterface,
                            parse_ipconfig_ipv4, parse_netsh_interfaces,
                            tcp_probe, tcp_probe_bound, wifi_state_from_text)

if os.name == "nt":
    import winreg

if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(sys.executable).resolve().parent   # PyInstaller 单文件: 用 exe 所在目录
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR / "logs"

SERVICE = "SNNU-Campus-Reconnect"
PORTAL_IP = "202.117.144.205"
PORTAL_ROOT = "http://%s/" % PORTAL_IP
LOGIN_JSP = "/snnuportal/login.jsp"
USERSTATUS_JSP = "/snnuportal/userstatus.jsp"
LOGIN_ACTION = "/snnuportal/login"
BYPASS_HOSTS = (PORTAL_IP, "net.snnu.edu.cn")
#: Portal 认证端口解析的总预算（秒）；各阶段检查剩余时间，超预算即失败（F16）。
PORTAL_BUDGET = 20.0

#: 连通性探测点：严格匹配响应结构，不再「任意 200 含 Success 即通过」（F08/T18）。
#:
#: P8/K-4（2026-10-15 真机取证）：原先首选的 ``www.msftconnecttest.com`` 在本校园网
#: **3/3 不可达**（DNS/连接失败），``captive.apple.com`` 又偶发首次失配；两点同时失败
#: 即产生「假掉线」。改为 3 个**实测可达**且互相独立的目标：任一严格匹配即判在线，
#: 单点抖动不再导致整轮误判（真实的 Portal 劫持返回 HTML，不会误匹配）。
DEFAULT_PROBES = (
    ProbeSpec("http://detectportal.firefox.com/success.txt",
              "success", PROBE_EXACT),
    ProbeSpec("http://www.msftncsi.com/ncsi.txt",
              "Microsoft NCSI", PROBE_EXACT),
    ProbeSpec("http://captive.apple.com/hotspot-detect.html",
              "Success", PROBE_HTML_TITLE),
)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36")

#: 免 DNS 的 IP 级证据（F75-13②，2026-10-15 真机取证）。
#:
#: 本机**公网 IPv6 是黑洞**（全局 IPv6 只在 WLAN、IPv6 默认路由仅 WLAN；
#: ``ping -6`` 100% 丢包、``curl -6`` 10s 超时，而 ``curl -4`` 200），
#: 而三个 HTTP 探测点**全为域名**且 ``detectportal.firefox.com`` 会返回 AAAA：
#: 任一次 DNS 抖动都会让三点同时失败 ⇒ 误判"掉线"并触发修复/认证路径，
#: 而 IPv4 的 IP 级连通性可能完好。故补一条**不依赖 DNS** 的 TCP 证据
#: （目标沿用 K-6 实机验证可达的 ``DEFAULT_TCP_TARGETS``）。
IP_PROBE_TIMEOUT = 1.0
#: IP 级探测实现（默认 :func:`campus_windows.tcp_probe`；测试注入假件以保证零真实网络）。
IP_TCP_PROBE: Callable[[str, int, float], bool] = tcp_probe
#: **接口级** IP 级探测（绑定指定源地址，F75-14）：供 SNNU 绑定上下文使用，
#: 避免未绑定探针经默认路由成功而把「该接口实际不通」误判为在线。
IP_TCP_PROBE_BOUND: Callable[[str, int, float, Optional[str]], bool] = tcp_probe_bound


def _create_ipv4_connection(address, timeout=None, source_address=None,
                            socket_options=None):
    host, port = address
    if isinstance(host, str) and host.startswith("["):
        host = host.strip("[]")
    from urllib3.exceptions import LocationParseError
    from urllib3.util.timeout import _DEFAULT_TIMEOUT
    try:
        host.encode("idna")
    except UnicodeError:
        raise LocationParseError("'%s', label empty or too long" % host) from None
    err = None
    for af, socktype, proto, _canonname, sa in socket.getaddrinfo(
            host, port, socket.AF_INET, socket.SOCK_STREAM):
        # TUN fake-ip（198.18.0.0/15）是代理黑洞地址：系统解析被 dns-hijack
        # 时绝不能连过去冒充直连，跳过后无真实地址即失败关闭。
        if sa and str(sa[0]).startswith(("198.18.", "198.19.")):
            err = OSError("fake-ip address rejected: %s" % sa[0])
            continue
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            for opt in (socket_options or ()):
                sock.setsockopt(*opt)
            if timeout is not _DEFAULT_TIMEOUT and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sa)
            return sock
        except OSError as exc:
            err = exc
            if sock is not None:
                sock.close()
    if err is not None:
        raise err
    raise OSError("getaddrinfo returns an empty list")


def _build_ipv4_adapter():
    from requests.adapters import HTTPAdapter
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    from urllib3.poolmanager import PoolManager
    try:
        from urllib3.exceptions import NameResolutionError
    except ImportError:  # pragma: no cover - urllib3 1.x
        NameResolutionError = None

    class _IPv4NewConnMixin:
        def _new_conn(self):
            dns_host = getattr(self, "_dns_host", self.host)
            try:
                sock = _create_ipv4_connection(
                    (dns_host, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except socket.gaierror as exc:
                if NameResolutionError is not None:
                    raise NameResolutionError(self.host, self, exc) from exc
                raise NewConnectionError(
                    self, "Failed to establish a new connection: %s" % exc) from exc
            except socket.timeout as exc:
                raise ConnectTimeoutError(
                    self,
                    "Connection to %s timed out. (connect timeout=%s)" % (
                        self.host, self.timeout),
                ) from exc
            except OSError as exc:
                raise NewConnectionError(
                    self, "Failed to establish a new connection: %s" % exc) from exc
            sys.audit("http.client.connect", self, self.host, self.port)
            return sock

    class _IPv4HTTPConnection(_IPv4NewConnMixin, HTTPConnection):
        pass

    class _IPv4HTTPSConnection(_IPv4NewConnMixin, HTTPSConnection):
        pass

    class _IPv4HTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = _IPv4HTTPConnection

    class _IPv4HTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = _IPv4HTTPSConnection

        def __init__(self, host, port=None, **kwargs):
            # 与接口受限传输共用同一共享 SSL 上下文，避免每条 HTTPS
            # 连接重复加载 certifi 根证书（OpenSSL 3.0 实测约
            # 3.2 CPU 秒/次）；显式上下文/自定义 CA 原样保留。
            from campus_transport import apply_shared_ssl_context
            apply_shared_ssl_context(kwargs)
            super().__init__(host, port=port, **kwargs)

    class _IPv4PoolManager(PoolManager):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.pool_classes_by_scheme = dict(self.pool_classes_by_scheme)
            self.pool_classes_by_scheme["http"] = _IPv4HTTPConnectionPool
            self.pool_classes_by_scheme["https"] = _IPv4HTTPSConnectionPool

    class _IPv4HTTPAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            self.poolmanager = _IPv4PoolManager(
                num_pools=connections, maxsize=maxsize,
                block=block, **pool_kwargs)

        def cert_verify(self, conn, url, verify, cert):
            # 同 _ScopedAdapter：verify=True 时根证书由共享上下文承载，
            # 不把 certifi 路径写回连接触发重复加载；其余情况脱离
            # 共享上下文，防止污染进程级对象。
            if verify is True:
                conn.cert_reqs = "CERT_REQUIRED"
                conn.ca_certs = None
                conn.ca_cert_dir = None
                if cert:
                    conn.cert_file = cert[0] if isinstance(cert, tuple) else cert
                    conn.key_file = (cert[1] if isinstance(cert, tuple)
                                     and len(cert) > 1 else None)
                return
            conn.ssl_context = None
            conn_kw = getattr(conn, "conn_kw", None)
            if isinstance(conn_kw, dict):
                conn_kw.pop("ssl_context", None)
            return super().cert_verify(conn, url, verify, cert)

    return _IPv4HTTPAdapter()


def _prefer_ipv4(session: Optional[requests.Session] = None) -> None:
    """让指定 campus 会话只解析 IPv4（F75-13①），不修改进程全局 urllib3 状态。

    见上文 ``IP_PROBE_TIMEOUT`` 的真机取证：本机公网 IPv6 为黑洞，DNS 一旦返回 AAAA
    就会先撞黑洞再回退（单点 3.25s；紧循环复现 5.12s 超时）。公网连通性语义本就是 IPv4
    （``DEFAULT_TCP_TARGETS`` 为 IPv4 字面量，Portal 目标亦为 IPv4），故仅在本会话挂载
    IPv4-only 的 HTTPAdapter。
    """
    if session is None:
        return
    try:
        adapter = _build_ipv4_adapter()
    except ImportError:  # pragma: no cover - urllib3 是 requests 的硬依赖
        return
    session.mount("http://", adapter)
    session.mount("https://", adapter)


class RepeatedLogFilter(logging.Filter):
    """重复日志降噪过滤器（v0.13.13）。

    稳态下同一条日志每采集周期都写（状态行、采集发布、接口验证结论等），
    实测 14.6~23.7 行/分钟。按「级别 + 归一化文案（数字折叠为 #）」去重：
    窗口内重复只计数不落盘，窗口到期后重记一条并附省略次数——既证明进程
    活着（周期性汇总），又把稳态日志量降一个数量级。文案变化（状态切换、
    detail 变化）归一化键不同，立即落盘。

    窗口：状态行 300 秒（5 分钟一条汇总）；其余常规行 1800 秒。恢复链关键
    日志（两档触发/断开/重登/退避/门控/需人工/验证码/身份与世代变化）与
    ERROR 及以上永不去重，避免关键证据被吞。
    """

    _EXEMPT = re.compile(
        r"升级|断开|重登|重新登录|退避|需人工处理|验证码|门控|第一档|第二档|"
        r"假死|假在线|注销|logoff|登录成功|登录失败|身份变化|世代 +|"
        r"ACTIVE_PATH_RECOVERED|恢复成功|网络已恢复|守护已拉起|心跳写入失败")
    _DIGITS = re.compile(r"\d+(?:\.\d+)?")

    def __init__(self, state_window: float = 600.0, window: float = 1800.0,
                 clock=None):
        super().__init__()
        self.state_window = state_window
        self.window = window
        self._clock = clock or time.monotonic
        self._seen: dict = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        # R11：状态行先按状态名合并，再谈豁免——detail 里出现
        # “假在线/门控”等豁免词时旧顺序会让每轮状态行全部落盘，
        # 冲掉日志余量。状态切换仍由下方回切逻辑立即放行；
        # 非状态的恢复链关键日志保持永不去重。
        if not message.startswith("状态 ->") and self._EXEMPT.search(message):
            return True
        if message.startswith("状态 ->"):
            # 状态行按状态名合并（v0.13.17）：同一状态下原因文案轮换
            # （公网正常/采集失败/UU 不完整…）此前各占一个键、每 300 秒
            # 各落一条，稳态贴线 ~2 行/分钟。状态名不变则 600 秒一条
            # 汇总；状态切换键不同，立即落盘。
            state = message[len("状态 ->"):].split("（", 1)[0].strip()
            key = (record.levelno, "状态 -> " + state)
            window = self.state_window
        else:
            key = (record.levelno, self._DIGITS.sub("#", message))
            window = self.window
        now = self._clock()
        with self._lock:
            if message.startswith("状态 ->"):
                # 仅合并连续同状态：A->B->A 的回切不得被窗口吞掉。
                last_state = getattr(self, "_last_state_key", None)
                self._last_state_key = key
                if last_state is not None and last_state != key:
                    self._seen.pop(key, None)
            prev = self._seen.get(key)
            if prev is not None and now - prev[0] < window:
                self._seen[key] = (prev[0], prev[1] + 1)
                return False
            suppressed = prev[1] if prev is not None else 0
            self._seen[key] = (now, 0)
            if len(self._seen) > 512:
                self._seen = {k: v for k, v in self._seen.items()
                              if now - v[0] < self.window}
                if len(self._seen) > 512:
                    # 窗口内唯一文案过多时按最旧淘汰，去重表有界，
                    # 不能随运行时间无限增长（R11 余量）。
                    for old_key, _old in sorted(
                            self._seen.items(), key=lambda item: item[1][0]
                    )[:len(self._seen) - 512]:
                        if old_key != key:
                            self._seen.pop(old_key, None)
        if suppressed:
            record.msg = "%s（此前同因重复 %d 次已省略）" % (
                message, suppressed)
            record.args = ()
        return True


def setup_logging(verbose: bool, *, guard: bool = False) -> logging.Logger:
    """配置 ``campus`` logger（幂等）。

    日志目录不可写（只读安装目录等，见 F13/T37）时**降级**为仅控制台输出并给出
    可见告警，绝不在 UI 出现前因日志初始化失败而崩溃。
    """
    logger = logging.getLogger("campus_guard" if guard else "campus")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    # 重复日志降噪（v0.13.13）：幂等安装，重复调用不堆叠。
    for flt in list(logger.filters):
        if isinstance(flt, RepeatedLogFilter):
            logger.removeFilter(flt)
    logger.addFilter(RepeatedLogFilter())
    # 幂等：先移除本函数此前添加的 handler，避免重复调用时堆叠（对应 T36）。
    for handler in list(logger.handlers):
        if getattr(handler, "_campus_handler", False):
            logger.removeHandler(handler)
            handler.close()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    ch._campus_handler = True  # type: ignore[attr-defined]
    logger.addHandler(ch)
    file_error = None
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        name = "campus_guard.log" if guard else "campus_reconnect.log"
        fh = logging.handlers.RotatingFileHandler(
            LOG_DIR / name, maxBytes=1_000_000, backupCount=3,
            encoding="utf-8")
        fh.setFormatter(fmt)
        fh._campus_handler = True  # type: ignore[attr-defined]
        logger.addHandler(fh)
    except OSError as exc:
        file_error = exc
    if file_error is not None:
        logger.warning("日志文件不可写（%s），已降级为仅控制台输出；日志目录：%s",
                       type(file_error).__name__, LOG_DIR)
    return logger


class PortalPostGuardBlocked(requests.RequestException):
    """POST 在发出前被安全复核挡回：凭据/登录请求**未发出**。

    与网络失败严格区分——上层据此不得消耗 journal 冷却、不得把
    第一档记为已执行（2026-12-28 12:04）。``guard_reason`` 带子原因。
    """

    def __init__(self, reason=""):
        self.guard_reason = str(reason or "")
        super().__init__("无线热备安全复核未通过（POST 未发出）%s"
                         % (("：%s" % self.guard_reason) if self.guard_reason else ""))


class DeadlineSession(requests.Session):
    portal_post_guard = None
    #: 可选：返回最近一次 guard 拦截子原因的 callable 或字符串。
    portal_post_guard_reason = None

    def send(self, request, **kwargs):
        if (request.method == "POST" and self.portal_post_guard is not None
                and not self.portal_post_guard(request)):
            reason = self.portal_post_guard_reason
            try:
                reason = reason() if callable(reason) else reason
            except Exception:  # noqa: BLE001 - 原因读取失败不掩盖拦截
                reason = ""
            raise PortalPostGuardBlocked(reason or "")
        from urllib3.util import Timeout
        from campus_recovery_deadline import operation_timeout, seconds_left

        remaining = seconds_left()
        if remaining is not None:
            total = operation_timeout(remaining)
            timeout = kwargs.get("timeout")
            if isinstance(timeout, (tuple, int, float)):
                connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
                kwargs["timeout"] = Timeout(total=total, connect=min(connect, total),
                                            read=min(read, total))
            elif isinstance(timeout, Timeout):
                kwargs["timeout"] = Timeout(total=min(timeout.total or total, total),
                                            connect=min(timeout.connect_timeout or total, total))
            else:
                kwargs["timeout"] = Timeout(total=total)
        return super().send(request, **kwargs)


def direct_session() -> requests.Session:
    session = DeadlineSession()
    session.trust_env = False
    session.headers.update({"User-Agent": UA, "Cache-Control": "no-cache"})
    _prefer_ipv4(session)
    return session


def _read_bounded_bytes(resp: requests.Response, limit: int) -> bytes:
    iter_content = getattr(resp, "iter_content", None)
    if callable(iter_content) and not getattr(iter_content, "_mock_name", None):
        chunks: List[bytes] = []
        total = 0
        chunk_size = min(8192, limit) if limit else 8192
        for chunk in iter_content(chunk_size=chunk_size):
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode(getattr(resp, "encoding", None) or "utf-8",
                                     errors="replace")
            if limit:
                need = limit - total
                chunks.append(chunk[:need])
                total += min(len(chunk), need)
                if total >= limit:
                    break
            else:
                chunks.append(chunk)
        return b"".join(chunks)
    raw_stream = getattr(resp, "raw", None)
    read = getattr(raw_stream, "read", None) if raw_stream is not None else None
    if callable(read) and not getattr(read, "_mock_name", None):
        data = read(limit) if limit else read()
        raw = bytes(data or b"")
        return raw[:limit] if limit else raw
    raw = resp.content
    return raw[:limit] if limit and len(raw) > limit else raw


def decode_body(resp: requests.Response, limit: int = MAX_BODY_BYTES,
                strict: bool = False) -> Optional[str]:
    """解码响应正文；``limit`` 限制读取字节数（F16）；``strict=True`` 时无法
    解码返回 ``None``（供「解码失败 ⇒ 结构未知」路径使用，F06）。"""
    raw = _read_bounded_bytes(resp, limit)
    for enc in ("utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    if strict:
        return None
    return raw.decode("utf-8", errors="replace")


def probe_online(session: requests.Session, probes=None) -> List[ProbeResult]:
    """逐个探测并返回每个探测点的结构化结果（**不含响应正文**，F08）。"""
    specs = DEFAULT_PROBES if probes is None else probes
    results: List[ProbeResult] = []
    for spec in specs:
        start = time.monotonic()
        try:
            resp = session.get(spec.url, timeout=(2.5, 4), allow_redirects=False,
                               stream=True)
        except requests.exceptions.Timeout:
            results.append(ProbeResult(False, spec.url, error="timeout",
                                       elapsed=time.monotonic() - start))
            continue
        except requests.RequestException as exc:
            results.append(ProbeResult(False, spec.url, error=_error_kind(exc),
                                       elapsed=time.monotonic() - start))
            continue
        try:
            body = decode_body(resp) or ""
            status_code = resp.status_code
        finally:
            _close_quietly(resp)
        redirected = status_code in (301, 302, 303, 307, 308)
        ok = probe_matches(spec, status_code, body, redirected=redirected)
        results.append(ProbeResult(ok, spec.url, status_code=status_code,
                                   elapsed=time.monotonic() - start,
                                   redirected=redirected))
    return results


def _error_kind(exc: Exception) -> str:
    """把请求异常归类为 dns / timeout / connection（供探测分类）。"""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "fake-ip" in text or "fakeip" in name or "198.18." in text or "198.19." in text:
        # TUN dns-hijack 只回 198.18.0.0/15 黑洞地址：探测不可信，
        # 不是站点不可达，绝不能计入公网失败证据。
        return "fake-ip"
    if "name" in name or "dns" in text or "getaddrinfo" in text or "name resolution" in text:
        return "dns"
    if "timeout" in name:
        return "timeout"
    return "connection"


def _probe_detail(result: ProbeResult) -> str:
    """探测点的可读明细 ``主机(ok/错误类型/状态码)``（F75-13③、V0.4-1）。"""
    try:
        host = urlsplit(result.source).hostname or result.source
    except ValueError:  # pragma: no cover - source 恒为探测点 URL
        host = result.source
    if result.ok:
        return "%s(ok)" % host
    return "%s(%s)" % (host, result.error or result.status_code)


def internet_ok(session: requests.Session,
                probes=DEFAULT_PROBES, *,
                tcp_probe: Optional[Callable[[str, int, float], bool]] = None
                ) -> Tuple[bool, str]:
    """直连(不走系统代理)判定公网可达，返回 ``(是否在线, 证据或失败明细)``。

    判据（F75-13②）：**任一** HTTP 探测点严格结构匹配，**或任一** 免 DNS 的 IP 级
    TCP 点（``DEFAULT_TCP_TARGETS``）可达 ⇒ 在线。前者防 Portal 劫持误判，后者防
    DNS 抖动导致三点同时失败而误判掉线（有线正常时误判掉线会触发修复/认证）。

    在线时第二项为通过的证据（探测点 URL 或 ``tcp://host:port``）；离线时为失败明细
    （各失败探测点 + 错误类型，``；`` 分隔），供 :func:`watch` 记入日志（F75-13③）。

    ``tcp_probe``（F75-14）：可选的**接口级** IP 级探针 ``(host, port, timeout) -> bool``。
    **绑定上下文必须传入**受接口约束的探针（见 :func:`_snnu_ops` 内的 ``_bound_tcp_probe``）：
    默认的模块级 :data:`IP_TCP_PROBE` 不绑定源地址，会经**默认路由**成功握手，从而为
    「该接口实际不通」背书 ⇒ ``snnu --auth`` 预检恒判在线、永不重认证（F75-14）。
    """
    probe = tcp_probe or IP_TCP_PROBE
    details: List[str] = []
    for result in probe_online(session, probes):
        if result.ok:
            return True, result.source
        details.append(_probe_detail(result))
    for host, port in DEFAULT_TCP_TARGETS:
        try:
            reachable = bool(probe(host, port, IP_PROBE_TIMEOUT))
        except Exception as exc:  # 探测自身异常只算"不可达"，不得中断监测循环
            details.append("tcp://%s:%d(%s)" % (host, port, type(exc).__name__))
            continue
        if reachable:
            return True, "tcp://%s:%d" % (host, port)
        details.append("tcp://%s:%d(unreachable)" % (host, port))
    return False, "；".join(details)


#: V0.4-1 连接后**真实上网校验**的**闸门**探测点（2026-10-16 真机取证）：
#: ``www.baidu.com`` 裸 URL 返回 3xx → 跟随重定向后 200，``<title>`` 为实测标题。
VERIFY_GATE = ProbeSpec("http://www.baidu.com/", "百度一下，你就知道",
                        PROBE_HTML_TITLE)
#: Reuse the independently validated Mozilla/Apple/Microsoft endpoints from
#: the interface health checker. Content-gated pages such as QQ/163/Sohu can
#: return policy/anti-bot 403 or 501 responses while general Internet works.
VERIFY_CROSS = DEFAULT_HTTP_TARGETS
#: 交叉命中数下限（方案 §6 Q2 默认档「闸门 + 交叉 ≥2」）。
VERIFY_MIN_CROSS = 2
#: 校验超时（连接, 读取）：真实页面比 ``success.txt`` 类探针慢，但仍须有界。
VERIFY_TIMEOUT = (3.0, 8.0)


def verify_site(session: requests.Session, spec: ProbeSpec,
                timeout: Tuple[float, float] = VERIFY_TIMEOUT) -> ProbeResult:
    """抓取**单个站点**并按响应结构严格匹配（V0.4-1，跟随重定向）。

    真机取证（2026-10-16）：``baidu.com`` / ``qq.com`` / ``sohu.com`` 裸 URL 均返回
    3xx 跳转，故必须 ``allow_redirects=True``；跟随后的最终响应为 200 且 ``<title>``
    命中期望值，因此按 ``redirected=False`` 交给 :func:`probe_matches` 判定。

    任何一个站点的异常都**只算该站失败**（返回失败 :class:`ProbeResult`），
    绝不向上抛出——校验挂在监测循环里，不允许把循环炸掉。
    """
    start = time.monotonic()
    try:
        resp = session.get(spec.url, timeout=timeout, allow_redirects=True, stream=True)
    except requests.exceptions.Timeout:
        return ProbeResult(False, spec.url, error="timeout",
                           elapsed=time.monotonic() - start)
    except requests.RequestException as exc:
        return ProbeResult(False, spec.url, error=_error_kind(exc),
                           elapsed=time.monotonic() - start)
    except Exception as exc:  # 非 requests 异常（含假件实现缺陷）：只算该站失败
        kind = _error_kind(exc)
        return ProbeResult(False, spec.url,
                           error=kind if kind == "fake-ip" else type(exc).__name__,
                           elapsed=time.monotonic() - start)
    try:
        body = decode_body(resp) or ""
        status_code = resp.status_code
    finally:
        _close_quietly(resp)
    ok = probe_matches(spec, status_code, body, redirected=False)
    return ProbeResult(ok, spec.url, status_code=status_code,
                       elapsed=time.monotonic() - start)


def verify_internet(session: requests.Session, *,
                    gate: ProbeSpec = VERIFY_GATE,
                    cross: Tuple[ProbeSpec, ...] = VERIFY_CROSS,
                    min_cross: int = VERIFY_MIN_CROSS,
                    timeout: Tuple[float, float] = VERIFY_TIMEOUT,
                    stop_on_failed_gate: bool = False,
                    ) -> Tuple[bool, str]:
    """V0.4-1 连接后**真实上网校验**：抓真实页面并按 ``<title>`` 结构严格匹配。

    用户需求（2026-10-16）：连上（有线或无线 SNNU）之后做一次真实上网校验，防止
    「连着 Wi-Fi 却打不开网页」的**假死**——原 ``internet_ok`` 只看连通性探针，
    假死时探针可能仍「通过」而浏览器实际不可用。

    判据：**闸门通过 且 交叉命中 ≥ ``min_cross``**。闸门不过 ⇒ 直接失败（避免
    「只有闸门通、别的站全打不开」的假死漏判）。返回 ``(是否通过, 明细)``，明细
    逐站给出 ``主机(ok/错误类型/状态码)``，供日志/托盘提示。

    **本函数不抛异常**（异常一律转成该站失败），可安全嵌入 ``watch`` 与托盘循环；
    失败**只记日志**，不触发重认证、不触发路由切换（V0.4 不改动 V0.3 的判据与计时器）。
    """
    lines: List[str] = []
    gate_result = verify_site(session, gate, timeout)
    lines.append("闸门 %s" % _probe_detail(gate_result))
    if stop_on_failed_gate and not gate_result.ok:
        return False, lines[0]
    hits = 0
    _cross_results_cache = []
    for spec in cross:
        result = verify_site(session, spec, timeout)
        _cross_results_cache.append(result)
        if result.ok:
            hits += 1
        lines.append("交叉 %s" % _probe_detail(result))
    ok = bool(gate_result.ok and hits >= min_cross)
    if not ok and gate_result.ok:
        lines.append("交叉命中 %d/%d（需 ≥%d）" % (hits, len(cross), min_cross))
    if not ok and any(getattr(r, "error", "") == "fake-ip"
                      for r in (gate_result,) + tuple(
                          r for r in _cross_results_cache)):
        lines.append("fake-ip（198.18.0.0/15）DNS 劫持：探测不可信，不判公网失败")
    return ok, "；".join(lines)


# --------------------------------------------------------------------------- #
# V0.7.1 阶段 D：IP + 域名双通道校验分类（DNS_DEGRADED）
# --------------------------------------------------------------------------- #
#: 连接后校验的三态结论（阶段 D，2026-11-12 用户确认：只改分类与告警，
#: 不改变任何门禁 / 状态机 / UU 重启行为）。
VERIFY_OK = "OK"
#: 域名探测失败但免 DNS 的 IP 级通道可达：整网没断，只是本机域名解析失败。
VERIFY_DNS_DEGRADED = "DNS_DEGRADED"
#: 域名通道与 IP 通道都失败：整网离线（旧「疑似假死」失败分支的定性）。
VERIFY_OFFLINE = "OFFLINE"

VERIFY_VERDICTS: Tuple[str, ...] = (VERIFY_OK, VERIFY_DNS_DEGRADED,
                                    VERIFY_OFFLINE)


def ip_channel_ok(*, tcp_probe: Optional[Callable[[str, int, float], bool]] = None,
                  targets: Optional[Sequence[Tuple[str, int]]] = None,
                  timeout: Optional[float] = None) -> bool:
    """免 DNS 的 IP 级通道是否可用（任一目标 TCP 握手成功即视为可用）。

    探测点**复用** :data:`campus_network.DEFAULT_TCP_TARGETS`
    （``223.5.5.5:443`` / ``120.53.53.53:443``，IPv4 字面量、K-6 实机验证
    可达）——与 :func:`internet_ok` 的 IP 级通道完全同源，不新增任何探测
    目标。探测异常只算该点不可达，绝不向上抛。
    """
    probe = tcp_probe or IP_TCP_PROBE
    points = DEFAULT_TCP_TARGETS if targets is None else tuple(targets)
    seconds = IP_PROBE_TIMEOUT if timeout is None else float(timeout)
    for host, port in points:
        try:
            if bool(probe(host, port, seconds)):
                return True
        except Exception:              # 探测自身异常只算"该点不可达"
            continue
    return False


def verify_internet_classified(session: requests.Session, *,
                               tcp_probe: Optional[
                                   Callable[[str, int, float], bool]] = None,
                               ) -> Tuple[bool, str, str]:
    """三态版连接后校验：域名通道（:func:`verify_internet`）+ IP 通道联合定性。

    - 域名通道通过 → ``(True, OK, 域名明细)``；
    - 域名通道失败但 IP 通道可达 → ``(False, DNS_DEGRADED, 明细 + IP 证据)``：
      整网没有断，只是本机域名解析失败（DNS 降级）——代理软件的**远端解析**
      仍可用（2026-11-12 16:30「直连不通但代理通：结论矛盾」的真实成因），
      而浏览器等依赖本机 DNS 的应用不可用；
    - 两路都失败 → ``(False, OFFLINE, 域名明细)``：整网离线，与旧「疑似假死」
      失败分支语义一致。

    :func:`verify_internet` 的 ``(ok, detail)`` 契约**逐字不变**；本函数是
    其只读包装，**不改变任何门禁语义**（结果仅供分类、日志与告警展示，
    2026-11-12 用户确认）。
    """
    ok, detail = verify_internet(session)
    if ok:
        return True, VERIFY_OK, detail
    if ip_channel_ok(tcp_probe=tcp_probe):
        return (False, VERIFY_DNS_DEGRADED,
                "%s；IP 通道可达（免 DNS，非整网离线）" % detail)
    return False, VERIFY_OFFLINE, detail


def _verify_after_connect(session: requests.Session, log: logging.Logger) -> bool:
    """在**确认在线**后执行一次校验并记日志（V0.4-1 触发点；失败不触发重认证）。"""
    ok, detail = verify_internet(session)
    if ok:
        log.info("连接后上网校验通过：%s", detail)
    else:
        log.warning("连接后上网校验未通过，疑似「假死」（浏览器可能无法上网）：%s", detail)
    return ok


# --------------------------------------------------------------------------- #
# V0.5-1：接口受限（path-scoped）真实上网验证
# --------------------------------------------------------------------------- #
#: 接口角色（主语义，与 ``campus_network.resolve_roles`` 的键一致）。
PATH_ROLE_ETHERNET = "ethernet"
PATH_ROLE_WIFI = "wifi"
#: ``PathVerificationResult.reliability`` 取值：探测可信 / 不可信（fail-closed）。
PATH_OK = "ok"
PATH_PROBE_UNRELIABLE = "PROBE_UNRELIABLE"
#: 单站判定结果可附加的「校园网门户劫持」定性。
PATH_CAPTIVE_PORTAL = "CAPTIVE_PORTAL"


@dataclass(frozen=True)
class PathVerificationRequest:
    """一次**接口受限**验证的输入描述（V0.5-1，方案 §3）。

    语义：在 ``interface_index`` 指向的物理接口上、以 ``source_ip`` 为源地址、
    用该接口自己的 ``dns_servers`` 解析，去访问公网站点。**不是**「用系统最佳出口」。

    ``network_generation`` 是该接口的「代」计数：接口重连/换 IP 时由调用方递增，
    用于让**旧 transport 作废**（见 :class:`PathVerifier`）。
    """

    role: str
    interface_index: int
    source_ip: str
    interface_alias: str = ""
    gateway: str = ""
    ssid: Optional[str] = None
    network_generation: int = 0
    dns_servers: Tuple[str, ...] = ()

    def to_dict(self) -> dict:
        """脱敏后的可日志快照（不含任何凭据；IP/SSID 可入日志）。"""
        return {"role": self.role, "interface_index": self.interface_index,
                "interface_alias": self.interface_alias,
                "source_ip": self.source_ip, "gateway": self.gateway,
                "ssid": self.ssid,
                "network_generation": self.network_generation,
                "dns_servers": list(self.dns_servers)}


@dataclass(frozen=True)
class PathVerificationResult:
    """一次接口受限验证的结构化结果（V0.5-1，方案 §25）。

    ``verified`` 只表示「该接口**确实**能直连访问公网」；``reliability`` 表示这次
    探测本身是否**可信**（接口约束/绕过代理失败时 = ``PROBE_UNRELIABLE``）。
    下游（恢复协调器 / 故障切换）**只允许**消费 :attr:`allows_recovery`，
    避免把「探测不可信」当成「网络可用」或「网络不可用」。
    """

    verified: bool
    role: str = ""
    interface_index: Optional[int] = None
    source_ip: str = ""
    gate_result: Optional[ProbeResult] = None
    cross_results: Tuple[ProbeResult, ...] = ()
    successful_sites: Tuple[str, ...] = ()
    failed_sites: Tuple[str, ...] = ()
    elapsed: float = 0.0
    reason: str = ""
    reliability: str = PATH_OK
    captive_portal: bool = False
    detail: str = ""

    @property
    def allows_recovery(self) -> bool:
        """是否允许据此触发**破坏性动作**（路由切换 / UU 重启）。

        只有「探测可信 **且** 该接口真的能上公网」才为真；``PROBE_UNRELIABLE``
        一律为假（fail-closed，方案 §26 T12）。
        """
        return bool(self.verified and self.reliability == PATH_OK)

    def to_dict(self) -> dict:
        return {"verified": self.verified, "role": self.role,
                "interface_index": self.interface_index,
                "source_ip": self.source_ip, "reason": self.reason,
                "reliability": self.reliability,
                "captive_portal": self.captive_portal,
                "successful_sites": list(self.successful_sites),
                "failed_sites": list(self.failed_sites),
                "elapsed": self.elapsed,
                "allows_recovery": self.allows_recovery}


def _site_host(source: str) -> str:
    try:
        return urlsplit(source).hostname or source
    except ValueError:  # pragma: no cover - source 恒为探测点 URL
        return source


def _valid_source_ipv4(address: Optional[str]) -> bool:
    """严格验证可作为绑定源地址的 IPv4（排除 APIPA/回环/未指定/组播）。"""
    try:
        ip = ipaddress.IPv4Address(address)
    except (ValueError, TypeError, ipaddress.AddressValueError):
        return False
    return not (ip.is_link_local or ip.is_loopback or ip.is_unspecified
                or ip.is_multicast)


def _path_problem(path: PathVerificationRequest) -> Optional[str]:
    """校验路径描述本身是否可用于**受限探测**；不可用则返回原因（fail-closed）。"""
    if path.role not in (PATH_ROLE_ETHERNET, PATH_ROLE_WIFI):
        return "未知接口角色 %r" % (path.role,)
    if type(path.interface_index) is not int or not 0 < path.interface_index < 2 ** 24:
        return "接口索引无效（%r）" % (path.interface_index,)
    if not _valid_source_ipv4(path.source_ip):
        return "源地址无效（%r）" % (path.source_ip,)
    if not path.dns_servers:
        return "缺少该接口的 DNS 配置（不回退系统全局解析器）"
    if all(str(v).startswith(("198.18.", "198.19.")) for v in path.dns_servers):
        # 接口 DNS 全是 TUN fake-ip 服务器：域名探测必然只回黑洞地址，
        # 判探测不可信而非公网失败（Portal 字面 IP 不受此限）。
        return "接口 DNS 全为 fake-ip（198.18.0.0/15），域名探测不可信"
    return None


def _close_quietly(session: Any) -> None:
    closer = getattr(session, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:                                   # noqa: BLE001 - 关闭失败不影响结论
            pass


def _captive_portal_hit(final_url: str, body: str) -> bool:
    """Portal 劫持判定（V0.5-1）：最终 URL 或正文命中校园网门户特征。

    此处已跟随重定向，诊断使用最终地址和正文。
    """
    text = "%s %s" % (final_url or "", body or "")
    return any(hint in text for hint in PORTAL_HINTS)


def _scoped_site_probe(session: Any, spec: ProbeSpec,
                       timeout: Tuple[float, float]
                       ) -> Tuple[ProbeResult, bool]:
    """在**已绑定接口**的会话上抓单个站点（V0.5-1）。

    与 :func:`verify_site` 同样跟随重定向并做严格结构匹配；额外返回是否命中
    校园网门户劫持特征。任何异常都**只算该站失败**，绝不向上抛出。
    """
    start = time.monotonic()
    try:
        resp = session.get(spec.url, timeout=timeout, allow_redirects=True, stream=True)
    except requests.exceptions.Timeout:
        return ProbeResult(False, spec.url, error="timeout",
                           elapsed=time.monotonic() - start), False
    except requests.RequestException as exc:
        return ProbeResult(False, spec.url, error=_error_kind(exc),
                           elapsed=time.monotonic() - start), False
    except Exception as exc:  # 非 requests 异常（含假件实现缺陷）：只算该站失败
        kind = _error_kind(exc)
        return ProbeResult(False, spec.url,
                           error=kind if kind == "fake-ip" else type(exc).__name__,
                           elapsed=time.monotonic() - start), False
    try:
        body = decode_body(resp) or ""
        final_url = str(getattr(resp, "url", "") or "")
        status_code = resp.status_code
    finally:
        _close_quietly(resp)
    ok = probe_matches(spec, status_code, body, redirected=False)
    portal = bool(not ok and _captive_portal_hit(final_url, body))
    return ProbeResult(ok, spec.url, status_code=status_code,
                       elapsed=time.monotonic() - start), portal


class PathVerifier:
    """把「接口受限直连验证」做成可复用对象（V0.5-1）。

    **复用** ``InterfaceTransport``（经 ``engine.for_interface`` 构造），不重新实现
    socket / 绑定；本类只负责三件事：

    1. **接口约束**：只接受 :class:`PathVerificationRequest` 指定的 ifIndex / 源地址；
       构造失败或 ``interface_bound`` 未被证实 ⇒ ``PROBE_UNRELIABLE``；
    2. **绕开环境代理**：绑定后的会话必须 ``trust_env is False``，否则**一个请求都不发**；
    3. **transport 作废**：``(if_index, source_ip, dns)`` 任一变化即丢弃旧 transport
       （方案 §26 T4），避免「换了 IP 还在用旧绑定」。
    """

    def __init__(self, engine: Any = None, *, session_factory: Any = None,
                 gate: ProbeSpec = VERIFY_GATE,
                 cross: Tuple[ProbeSpec, ...] = VERIFY_CROSS,
                 min_cross: int = VERIFY_MIN_CROSS,
                 timeout: Tuple[float, float] = VERIFY_TIMEOUT,
                 parallel: bool = False,
                 cache_enabled: bool = False,
                 success_ttl: float = 10.0,
                 failure_base_ttl: float = 20.0,
                 failure_max_ttl: float = 120.0,
                 clock: Optional[Callable[[], float]] = None) -> None:
        self.parallel = parallel
        self._scope_lock = threading.Lock()
        self.engine = engine
        self.session_factory = session_factory
        self.gate = gate
        self.cross = tuple(cross)
        self.min_cross = int(min_cross)
        self.timeout = timeout
        self._scoped: Any = None
        self._key: Optional[Any] = None
        # ---- 验证结果共享缓存 + 单飞 + 失败退避（V0.13.10，默认关）---- #
        # 采集器 / 双链路 / 三层恢复 / 无线热备在同一周期内重复验证同一
        # 接口；开启后同键（角色+ifIndex+源 IP+DNS+代次）结果在 TTL 内
        # 复用，并发同键请求只真正探测一次。成功结果 TTL 很短（仅合并
        # 近同时的重复调用，不得让过期成功为路由切换/UU 重启背书；
        # 清退前的轻量复核 verify_gate 始终绕过缓存实测）；失败结果
        # 按连续失败次数指数退避（fail-closed 方向，复用只会推迟
        # 恢复检出，不会误报可用）；PROBE_UNRELIABLE 不缓存。
        self.cache_enabled = bool(cache_enabled)
        self.success_ttl = float(max(0.0, success_ttl))
        self.failure_base_ttl = float(max(0.0, failure_base_ttl))
        self.failure_max_ttl = float(max(self.failure_base_ttl,
                                         failure_max_ttl))
        self._clock = clock or time.monotonic
        self._cache_lock = threading.Lock()
        self._cache: dict = {}
        self._inflight: dict = {}
        self.cache_hits = 0
        self.probes_run = 0

    # ---- transport 复用与作废 ----
    def _scoped_for(self, path: PathVerificationRequest) -> Any:
        key = (path.interface_index, path.source_ip, tuple(path.dns_servers))
        if self._scoped is None or key != self._key:
            self._scoped = self._build_scoped(path)   # 旧 transport（如有）在此作废
            self._key = key
        return self._scoped

    def _build_scoped(self, path: PathVerificationRequest) -> Any:
        engine = self.engine
        if engine is None:
            engine = self.engine = WindowsProbeEngine()
        factory = getattr(engine, "for_interface", None)
        if not callable(factory):
            raise OSError("探测引擎不提供接口受限工厂")
        return factory(path.interface_index, path.source_ip,
                       tuple(path.dns_servers))

    def _new_session(self) -> Any:
        if self.session_factory is None:
            return direct_session()
        return self.session_factory()

    # ---- 主流程 ----
    def _open_scoped(self, path: PathVerificationRequest, started: float
                     ) -> Tuple[Any, Optional[PathVerificationResult]]:
        """校验路径描述 + 建**已绑定接口**的会话；失败返回「不可信」结果（fail-closed）。

        返回 ``(session, None)`` 表示可以发请求；``(None, result)`` 表示一个请求都
        不允许发（路径非法 / 接口约束失败 / 未证明已绕开环境代理）。
        """
        problem = _path_problem(path)
        if problem is not None:
            return None, self._unreliable(path, problem, started)

        try:
            # Tray and lifeline workers share this verifier. Publish key and
            # transport atomically so one interface cannot inherit another.
            with self._scope_lock:
                scoped = self._scoped_for(path)
        except Exception as exc:                             # noqa: BLE001 - 能力不可信
            return None, self._unreliable(
                path, "接口约束失败：%s" % type(exc).__name__, started)
        if getattr(scoped, "interface_bound", None) is not True:
            return None, self._unreliable(
                path, "接口约束未证实（IP_UNICAST_IF 未回读确认）", started)

        session = self._new_session()
        binder = getattr(scoped, "bind_session", None)
        try:
            bound = bool(binder(session)) if callable(binder) else False
        except Exception:                                    # noqa: BLE001 - 能力不可信
            bound = False
        if not bound or getattr(session, "trust_env", None) is not False:
            # fail-closed：未证明接口约束或可能经环境代理 ⇒ 一个请求都不发
            _close_quietly(session)
            return None, self._unreliable(
                path, "会话未绑定到指定接口或可能经环境代理（未发请求）", started)
        return session, None

    def verify(self, path: PathVerificationRequest,
               fresh: bool = False) -> PathVerificationResult:
        """完整验证：闸门（百度）+ 交叉站点（≥2）**全部经指定接口**发出。

        ``cache_enabled`` 时同键结果在 TTL 内复用、并发同键单飞；
        键含代次，接口/IP/DNS/代次任一变化即不命中。``verify_gate``
        轻量复核不走此缓存。
        """
        if fresh or not self.cache_enabled:
            # Confirmation rounds before a disruptive recovery action
            # must be independent measurements, never a cached failure
            # counted twice.
            return self._verify_uncached(path)
        key = (path.role, path.interface_index, path.source_ip,
               tuple(path.dns_servers), path.network_generation)
        while True:
            now = self._clock()
            with self._cache_lock:
                entry = self._cache.get(key)
                if entry is not None and now < entry[0]:
                    self.cache_hits += 1
                    return entry[1]
                event = self._inflight.get(key)
                if event is None:
                    event = threading.Event()
                    self._inflight[key] = event
                    break
            # 已有同键验证在途：等待其结果后复用；超时则自行实测，
            # 避免领导者卡死时所有调用方一起卡死。
            if not event.wait(60.0):
                return self._verify_uncached(path)
        try:
            result = self._verify_uncached(path)
            with self._cache_lock:
                self.probes_run += 1
                prev = self._cache.get(key)
                failures = prev[2] if prev is not None else 0
                if result.allows_recovery:
                    ttl, failures = self.success_ttl, 0
                elif result.reliability != PATH_OK:
                    ttl = 0.0          # 探测不可信：不缓存，下轮实测
                elif result.captive_portal:
                    # 门户劫持是可行动状态，退避封顶 30 秒以免延迟认证。
                    failures += 1
                    ttl = min(30.0, self.failure_base_ttl)
                else:
                    failures += 1
                    ttl = min(self.failure_max_ttl,
                              self.failure_base_ttl * (2 ** (failures - 1)))
                if ttl > 0:
                    self._cache[key] = (self._clock() + ttl, result, failures)
                else:
                    self._cache.pop(key, None)
            return result
        finally:
            with self._cache_lock:
                self._inflight.pop(key, None)
            event.set()

    def _verify_uncached(self, path: PathVerificationRequest
                         ) -> PathVerificationResult:
        started = time.monotonic()

        if self.parallel:
            def probe(spec):
                session, failure = self._open_scoped(path, started)
                if failure is not None:
                    return None, False, failure
                try:
                    result, portal = _scoped_site_probe(session, spec, self.timeout)
                    return result, portal, None
                finally:
                    _close_quietly(session)

            # Each target gets its own bound requests.Session and cookie jar.
            from contextvars import copy_context

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = [pool.submit(copy_context().run, probe, spec)
                           for spec in (self.gate,) + self.cross]
                results = [future.result() for future in futures]
            for _, _, failure in results:
                if failure is not None:
                    return failure
            return self._build_result(path, results[0][0], [r[0] for r in results[1:]],
                                      any(r[1] for r in results), started)

        session, failure = self._open_scoped(path, started)
        if failure is not None:
            return failure

        portal = False
        try:
            gate_result, portal = _scoped_site_probe(session, self.gate, self.timeout)
            cross_results = []
            for spec in self.cross:
                result, hit = _scoped_site_probe(session, spec, self.timeout)
                cross_results.append(result)
                portal = portal or hit
        finally:
            _close_quietly(session)

        return self._build_result(path, gate_result, cross_results, portal, started)

    def verify_gate(self, path: PathVerificationRequest) -> PathVerificationResult:
        """**轻量**闸门确认（V0.5-4）：只跑闸门一站，用于「清退 UU 前最后再确认」。

        与 :meth:`verify` 的边界：

        - 同样的接口约束与 ``trust_env=False`` 前置（未证实 ⇒ 一个请求都不发）；
        - **不跑**交叉站点，因此**不能**用来判定「Internet 可用」（判据仍是
          闸门 + 交叉 ≥2）；它只回答"这条接口此刻还能不能经接口受限通道完成
          一次真实公网请求"（方案 §5.4 步骤 5 的"轻量再确认"）;
        - 结果**不进入**任何验证台账/缓存（调用方只把它当作一次性的即时确认）。
        """
        started = time.monotonic()

        session, failure = self._open_scoped(path, started)
        if failure is not None:
            return failure

        try:
            gate_result, portal = _scoped_site_probe(session, self.gate, self.timeout)
        finally:
            _close_quietly(session)

        ok = bool(gate_result.ok)
        if not ok and getattr(gate_result, "error", "") == "fake-ip":
            return self._unreliable(
                path, "闸门解析落入 fake-ip（198.18.0.0/15）DNS 劫持，"
                      "未解析到真实 IP，不判公网失败", started)
        if ok:
            reason = "接口受限轻量确认通过（闸门 PASS；未跑交叉站点）"
        elif portal:
            reason = "%s：疑似校园网门户劫持（闸门未通过）" % PATH_CAPTIVE_PORTAL
        else:
            reason = "闸门未通过（%s）" % _probe_detail(gate_result)
        host = _site_host(gate_result.source)
        return PathVerificationResult(
            verified=ok, role=path.role, interface_index=path.interface_index,
            source_ip=path.source_ip, gate_result=gate_result, cross_results=(),
            successful_sites=(host,) if ok else (),
            failed_sites=() if ok else (host,),
            elapsed=time.monotonic() - started, reason=reason, reliability=PATH_OK,
            captive_portal=bool(portal), detail=reason)

    # ---- 结果构造 ----
    def _build_result(self, path, gate_result, cross_results, portal, started):
        hits = sum(1 for result in cross_results if result.ok)
        verified = bool(gate_result.ok and hits >= self.min_cross)
        if not verified:
            fake_cross = sum(1 for r in cross_results
                             if getattr(r, "error", "") == "fake-ip")
            gate_fake = getattr(gate_result, "error", "") == "fake-ip"
            # fake-ip 站点是「没测成」不是「测失败」：只要它可能改变
            # 结论（闸门 fake，或补上 fake 交叉即可达标），整轮不可信，
            # 不得作为假死/重认证证据。其余真实失败足够时照常判失败。
            if gate_fake or (gate_result.ok
                             and hits + fake_cross >= self.min_cross
                             and fake_cross):
                return self._unreliable(
                    path, "解析落入 fake-ip（198.18.0.0/15）DNS 劫持，"
                          "未解析到真实 IP，不判公网失败（闸门 %s）"
                          % _probe_detail(gate_result), started)
        results = (gate_result,) + tuple(cross_results)
        successful = tuple(_site_host(r.source) for r in results if r.ok)
        failed = tuple(_site_host(r.source) for r in results if not r.ok)
        lines = ["闸门 %s" % _probe_detail(gate_result)]
        lines += ["交叉 %s" % _probe_detail(r) for r in cross_results]
        detail = "；".join(lines)
        if verified:
            reason = "界面受限验证通过（闸门 + 交叉 %d/%d）" % (
                hits, len(cross_results))
        elif portal:
            reason = "%s：疑似校园网门户劫持（闸门未通过）" % PATH_CAPTIVE_PORTAL
        elif not gate_result.ok:
            reason = "闸门未通过（%s）" % _probe_detail(gate_result)
            lines.append("交叉命中 %d/%d（需 ≥%d）" % (hits, len(cross_results),
                                                    self.min_cross))
            detail = "；".join(lines)
        else:
            reason = "交叉命中不足（%d/%d，需 ≥%d）" % (
                hits, len(cross_results), self.min_cross)
        return PathVerificationResult(
            verified=verified, role=path.role, interface_index=path.interface_index,
            source_ip=path.source_ip, gate_result=gate_result,
            cross_results=tuple(cross_results), successful_sites=successful,
            failed_sites=failed, elapsed=time.monotonic() - started,
            reason=reason, reliability=PATH_OK, captive_portal=bool(portal),
            detail=detail)

    def _unreliable(self, path, reason, started) -> PathVerificationResult:
        return PathVerificationResult(
            verified=False, role=getattr(path, "role", ""),
            interface_index=getattr(path, "interface_index", None),
            source_ip=getattr(path, "source_ip", ""), elapsed=time.monotonic() - started,
            reason="%s：%s" % (PATH_PROBE_UNRELIABLE, reason),
            reliability=PATH_PROBE_UNRELIABLE, detail=reason)


def verify_interface_internet(path: PathVerificationRequest, **kwargs: Any
                              ) -> PathVerificationResult:
    """**接口受限**的一次性真实上网验证（V0.5-1 便捷入口）。

    ``verify(Ethernet) → Ethernet socket``，``verify(WiFi) → WiFi socket``；
    绝不允许「验证 Wi-Fi 时实际走了 Ethernet 默认出口」（方案 §4）。

    仅返回结果、**不产生任何副作用**（不切路由、不认证、不重启 UU）；调用方必须
    先看 :attr:`PathVerificationResult.allows_recovery` 再决定是否动作。
    """
    return PathVerifier(**kwargs).verify(path)


def portal_base(port: int) -> str:
    return "http://%s:%d" % (PORTAL_IP, port)


def _port_from_text(text: str) -> Optional[int]:
    """从 Location 或 JS 片段中提取 ``:端口/snnuportal/login.jsp`` 的端口。"""
    m = re.search(r":(\d{2,5})/snnuportal/login\.jsp", text or "")
    if not m:
        return None
    port = int(m.group(1))
    # 门控③：根页面动态端口也限白名单，凭据不提交到白名单外端口。
    return port if port in KNOWN_PORTS else None


def _is_portal_url(url: str) -> bool:
    """URL 的 host 是否为学校 Portal（不接受任意主机）。"""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    return host in (PORTAL_IP, "net.snnu.edu.cn")


def _advertised_port(response: Any) -> Tuple[Optional[int], str]:
    if 300 <= response.status_code < 400:
        location = response.headers.get("Location", "")
        port = _port_from_text(location)
        if port is not None and _is_portal_url(resolve_url(PORTAL_ROOT, location) or ""):
            return port, "根页面 Location"
    port = _port_from_text(decode_body(response) or "")
    return port, "根页面 JS 跳转" if port is not None else ""


def resolve_portal(session: requests.Session, requested: Optional[int] = None,
                   budget: float = PORTAL_BUDGET) -> PortalResolution:
    """解析 Portal 认证端口并返回结构化结果（F16）。

    优先级：用户指定 > 根页面 Location/JS 动态识别 > 已知端口试探。
    **全失败返回失败**（``port=None``），不假装已选端口；不复用同一无效请求。
    """
    deadline = time.monotonic() + max(0.0, budget)

    def remaining() -> float:
        return deadline - time.monotonic()

    if requested is not None:
        if not 1 <= requested <= 65535:
            return PortalResolution(error=E_PORTAL_UNREACHABLE,
                                    evidence="指定的端口 %s 越界" % requested)
        if remaining() <= 0:
            return PortalResolution(error=E_PORTAL_UNREACHABLE, evidence="端口解析预算耗尽")
        if portal_reachable(session, requested):
            return PortalResolution(port=requested, source="用户手动指定",
                                    evidence="手动端口可达")
        return PortalResolution(error=E_PORTAL_UNREACHABLE,
                                evidence="用户指定端口 %d 不可达" % requested)

    # 1) 根页面：Location 或 JS 跳转
    try:
        resp = session.get(PORTAL_ROOT, timeout=(3, 6), allow_redirects=False)
    except requests.RequestException as exc:
        root_error = "根页面请求失败（%s）" % type(exc).__name__
        resp = None
    else:
        root_error = ""
    if resp is not None:
        port, source = _advertised_port(resp)
        if port is not None:
            return PortalResolution(port=port, source=source,
                                    evidence="%s 指向 :%d/snnuportal/login.jsp" % (source, port))

    # 2) 已知端口试探（受总预算约束）
    for port in KNOWN_PORTS:
        if remaining() <= 0:
            break
        if portal_reachable(session, port):
            return PortalResolution(port=port, source="试探已知端口",
                                    evidence="已知端口 %d 可用" % port)

    evidence = root_error or "根页面未发现可识别跳转，已知端口均不可达"
    return PortalResolution(error=E_PORTAL_UNREACHABLE, evidence=evidence)


def resolve_port(session: requests.Session,
                 requested: Optional[int]) -> Tuple[Optional[int], str]:
    """兼容层：返回 ``(端口|None, 来源/失败原因)``；失败时端口为 ``None``。"""
    resolution = resolve_portal(session, requested)
    if resolution.port is not None:
        return resolution.port, resolution.source
    return None, resolution.evidence or (resolution.error or "端口解析失败")


def portal_reachable(session: requests.Session, port: int) -> bool:
    """检查实际认证端口的登录页；只访问根地址不能证明该端口可用。"""
    try:
        resp = session.get(portal_base(port) + LOGIN_JSP,
                           timeout=(2.5, 4), allow_redirects=False)
        return 200 <= resp.status_code < 400
    except requests.RequestException:
        return False


def _decode_console(data: bytes) -> str:
    """解码 netsh/ipconfig 控制台输出（UTF-8 → GBK → 本地代码页兜底）。"""
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    try:
        import locale
        return data.decode(locale.getpreferredencoding(False), errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def _run_console(args, timeout: float = 5.0) -> Tuple[Optional[int], str]:
    """运行控制台命令；返回 ``(returncode|None, 文本)``（``None`` 表示启动/超时失败）。

    ``CREATE_NO_WINDOW`` 避免 GUI 进程拉起 netsh/ipconfig 时闪现黑色控制台窗口；
    该常量仅 Windows 存在，非 Windows 下回退为 0，行为不变。
    """
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    from campus_recovery_deadline import operation_timeout

    try:
        done = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              timeout=operation_timeout(timeout), check=False, creationflags=creationflags)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return done.returncode, _decode_console(done.stdout)


def wifi_interfaces() -> List[WifiInterface]:
    """读取并解析全部无线接口（F17）；无接口 / 命令失败返回空列表。"""
    if os.name != "nt":
        return []
    code, text = _run_console(["netsh", "wlan", "show", "interfaces"])
    if code != 0:
        return []
    return parse_netsh_interfaces(text)


def wifi_state(interface: Optional[str] = None) -> Tuple[Optional[str], str]:
    """返回 ``(当前 SSID|None, 状态)``（F17）。

    - 按接口块解析，SSID 与 BSSID 分开；**检查 netsh 返回码**；
    - 无无线接口 → ``(None, "no-wireless")``：明确“不支持自动认证”，不误报已连接；
    - 多网卡 / 有线场景不会凭公网可达推断校园链路。
    """
    if os.name != "nt":
        return None, "non-windows"
    code, text = _run_console(["netsh", "wlan", "show", "interfaces"])
    if code is None or code != 0:
        return None, "error"
    return wifi_state_from_text(text, interface=interface)


def _ipv4_ready(interface: Optional[str] = None) -> bool:
    """本机是否已获得可用 IPv4 地址（连接后等待就绪，F17）。"""
    code, text = _run_console(["ipconfig"])
    if code is None:
        return False
    return parse_ipconfig_ipv4(text, interface)


def wifi_renew(interface: Optional[str], log: logging.Logger,
               wait: Optional[Callable[[], bool]] = None,
               timeout: float = 20.0) -> bool:
    """Renew an associated adapter's DHCP lease without tearing down Wi-Fi.

    A connected SSID with no usable IPv4 is a DHCP/address problem, not a
    reason to issue ``netsh wlan connect`` immediately.  The bounded renew is
    deliberately separate from :func:`wifi_reconnect` so callers can preserve
    the radio association and any existing Portal session.
    """
    name = (interface or "").strip()
    if not name:
        log.warning("DHCP 续租未指定接口名，已拒绝执行全局续租。")
        return False
    args = ["ipconfig", "/renew", name]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    from campus_recovery_deadline import operation_timeout

    try:
        done = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=operation_timeout(10), check=False, creationflags=creationflags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("DHCP 续租异常: %s", type(exc).__name__)
        return False
    if done.returncode != 0:
        log.info("DHCP 续租未完成（返回码 %s）", done.returncode)
        return False
    ready = wait or (lambda: _ipv4_ready(interface))
    from campus_recovery_deadline import expired, bounded_wait

    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline and not expired():
        try:
            if ready():
                log.info("Wi-Fi %s DHCP 续租后已获得可用地址。", name or "接口")
                return True
        except Exception as exc:
            log.warning("等待 DHCP 地址异常: %s", type(exc).__name__)
        bounded_wait(time.sleep, 2.0)
    log.warning("Wi-Fi %s DHCP 续租后仍无可用 IPv4。", name or "接口")
    return False


def wifi_reconnect(ssid: str, log: logging.Logger, profile: Optional[str] = None,
                   interface: Optional[str] = None,
                   wait: Optional[Callable[[], bool]] = None,
                   timeout: float = 30.0) -> bool:
    """用 netsh 连接目标网络，并等待 IP 就绪（F17）。

    - ``profile`` 给定时按 **profile 名**连接（``netsh wlan connect name=`` 实际按
      profile 操作，未必等于 SSID）；否则用 SSID 作为 profile 名；
    - 连接后轮询 ``wait``（默认本机 IPv4 就绪）直到 ``timeout``，避免刚发起就断言成功；
    - 命令失败 / 超时 / 未就绪均返回 ``False``，由上层如实报告。
    """
    name = (profile or ssid or "").strip()
    if not name:
        log.warning("Wi-Fi 重连失败：未提供 SSID/profile 名")
        return False
    args = ["netsh", "wlan", "connect", "name=%s" % name]
    if interface:
        args.append("interface=%s" % interface)
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    from campus_recovery_deadline import operation_timeout

    try:
        done = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=operation_timeout(10), check=False, creationflags=creationflags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("netsh 重连 Wi-Fi 异常: %s", type(exc).__name__)
        return False
    if done.returncode != 0:
        log.info("netsh 重连 Wi-Fi %s: 失败（返回码 %s）", name, done.returncode)
        return False
    log.info("netsh 已发起连接 Wi-Fi %s，等待 IP 就绪…", name)
    ready = wait or (lambda: _ipv4_ready(interface))
    from campus_recovery_deadline import expired, bounded_wait

    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline and not expired():
        try:
            if ready():
                log.info("Wi-Fi %s 已获得可用地址。", name)
                return True
        except Exception as exc:
            log.warning("等待 IP 就绪异常: %s", type(exc).__name__)
        bounded_wait(time.sleep, 2.0)
    log.warning("Wi-Fi %s 连接后 %d 秒内未获得可用 IP/路由。", name, int(timeout))
    return False


def reconnect_associated_wifi(ssid, interface, profile, log):
    """Reconnect only the confirmed SNNU interface and wait for the target SSID."""
    from campus_recovery_deadline import operation_timeout

    if not interface or wifi_state(interface)[0] != ssid:
        return False
    operation_timeout(1, reserve=10)
    status, _ = _run_console(["netsh", "wlan", "disconnect", "interface=%s" % interface])
    if status != 0:
        return False
    return wifi_reconnect(
        ssid, log, profile=profile, interface=interface,
        wait=lambda: wifi_state(interface)[0] == ssid and _ipv4_ready(interface),
        timeout=10)


def get_credentials() -> Optional[Tuple[str, str]]:
    """读取凭据；未配置或后端不可用均返回 ``None``。

    需要区分「未配置」与「凭据库不可用」时请改用
    :meth:`campus_windows.CredentialStore.load`（F11）。
    """
    loaded = CredentialStore(keyring).load()
    if not loaded.ok:
        return None
    return (loaded.username, loaded.password.reveal())


def read_proxy_settings() -> dict:
    if os.name != "nt":
        return {}
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            def query(name):
                try:
                    return winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    return None
            return {"enable": query("ProxyEnable"),
                    "server": query("ProxyServer"),
                    "bypass": query("ProxyOverride")}
    except OSError:
        return {}


def _bypass_entry_matches(entry: str, host: str) -> bool:
    e = entry.strip().lower()
    h = host.strip().lower()
    return e == h or e == h + ":*"


def fix_bypass(log: logging.Logger) -> bool:
    """把 Portal 地址追加到系统代理绕过列表(立即生效)。

    注意: Clash Verge 在切换"系统代理"开关时会用自身设置重写该列表,
    因此这只是即时生效的补丁; 永久生效请在 Verge 界面里配置(见 README)。
    """
    settings = read_proxy_settings()
    current = settings.get("bypass") or ""
    entries = [e.strip() for e in current.split(";") if e.strip()]
    missing = [h for h in BYPASS_HOSTS if not any(
        _bypass_entry_matches(e, h) for e in entries)]
    if not missing:
        log.info("系统代理绕过列表已包含 %s，无需修改", ", ".join(BYPASS_HOSTS))
        return True
    new_value = ";".join(entries + missing)
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, new_value)
        log.info("已写入系统代理绕过列表，新增: %s", ", ".join(missing))
        try:
            from campus_windows import default_refresh
            refreshed = bool(default_refresh())
        except Exception as exc:
            refreshed = False
            log.warning("刷新系统代理设置异常: %s", type(exc).__name__)
        if not refreshed:
            log.warning("系统代理绕过列表已写入注册表，但通知系统刷新未成功")
        log.warning("提示: Clash Verge 切换系统代理开关时可能重写此列表; "
                    "永久生效请在 Verge 设置中同样添加这些地址(见 README 第 1 步)")
        return True
    except OSError as exc:
        log.error("写入注册表失败: %s", type(exc).__name__)
        return False


def configure() -> None:
    print("首次设置：账号密码仅存入当前 Windows 用户的凭据管理器，不写入任何文件。")
    username = input("校园网账号：").strip()
    if not username:
        raise SystemExit("账号不能为空")
    password = getpass.getpass("校园网密码（输入时不显示）：")
    if not password:
        raise SystemExit("密码不能为空")
    result = CredentialStore(keyring).save(username, password)
    if not result.ok:
        raise SystemExit("凭据保存失败：%s" % result.detail)
    print("凭据保存完毕（未尝试登录）。")
    print("运营商由 watch/once 的 --yys 参数指定，默认 mobile（移动）。")


def read_status_page(session: requests.Session, port: int,
                     log: Optional[logging.Logger] = None, *,
                     timeout: Tuple[float, float] = (3, 6),
                     explicit_login: bool = False,
                     ) -> Optional[object]:
    """只读获取状态页并解析（不发凭据，F06/F08）。

    不可达/无法解析返回 ``None``。

    F75-10：未认证的 SNNU 链路上 ``userstatus.jsp`` 会 **302 跳转到 ``login.jsp``**
    （真机实测），这本身就是「需要认证」的确凿信号；旧实现只接受 2xx，把它当作
    「无法解析」返回 ``None``，导致只读模式在网络确实需要认证时恒报「未识别」，
    也让 ``classify_network`` 无法判为需认证。这里对**同源且落在 Portal 流程内**
    （``login.jsp`` / ``userstatus.jsp``）的 301/302/303 直接判为 ``AUTH_REQUIRED``，
    **不跟随跳转、不发送任何凭据**；非同源 / 流程外的跳转仍按不可解析处理
    （fail-closed，不臆断「需要认证」）。
    """
    base = portal_base(port)
    try:
        resp = session.get(base + USERSTATUS_JSP, timeout=timeout,
                           allow_redirects=False)
    except requests.RequestException:
        return None
    if resp.status_code in (301, 302, 303):
        ok, _target, reason = check_redirect_target(
            resp.headers.get("Location", ""), base,
            allowed_paths=(LOGIN_JSP,) if explicit_login else (USERSTATUS_JSP, LOGIN_JSP))
        if ok:
            return StatusPageResult(PortalStatus.AUTH_REQUIRED, marker_found=False,
                                    detail="状态页跳转到登录页，判定需要认证")
        if log is not None:
            log.info("状态页重定向未被信任，按不可解析处理：%s", reason)
        return None
    if not 200 <= resp.status_code < 300:
        return None
    body = decode_body(resp, strict=True)
    if body is None:
        return None
    parsed = parse_status_page(body)
    if explicit_login and parsed.status is PortalStatus.AUTH_REQUIRED:
        # 状态页空白、错误页或未知 HTML 不足以授权自动登录。
        html = body.lower()
        login_form = ("<form" in html and "/snnuportal/login" in html
                      and all(re.search(r"<input\b[^>]*\bname\s*=\s*[\"']?" + field + r"\b", html)
                              for field in ("account", "password")))
        return parsed if login_form else None
    return parsed


def probe_snnu_portal(scoped: Any, interface: str, ssid: str,
                      configured_port: Optional[int] = None) -> Optional[PortalStatus]:
    """在已验证绑定的 SNNU Wi-Fi 上读取 Portal 状态，不访问凭据库。"""
    if not interface or getattr(scoped, "interface_bound", False) is not True:
        return None
    if wifi_state(interface)[0] != ssid:
        return None
    timeout = (0.7, 1.3)
    try:
        with direct_session() as session:
            if not scoped.bind_session(session) or session.trust_env:
                return None
            port = configured_port
            if port is None:
                with session.get(PORTAL_ROOT, timeout=timeout, allow_redirects=False) as response:
                    port, _source = _advertised_port(response)
            if port is None:
                return None
            result = read_status_page(session, port, timeout=timeout, explicit_login=True)
            return result.status if result is not None else None
    except (OSError, ValueError, requests.RequestException):
        return None


def _interpret_auth_response(session: requests.Session, base: str, resp,
                             log: logging.Logger) -> Tuple[Optional[str], Optional[str]]:
    """把认证 POST 响应解释为最终状态页正文（F07）。

    返回 ``(body, error)``：``body`` 为状态页正文（成功路径），``error`` 为
    拒绝原因。规则：
    - 307/308：默认拒绝（避免凭据被重放）；
    - 302/303（含 301）：校验 Location 同源且在 Portal 流程内，**不带凭据** GET；
    - 200：直接作为状态页；
    - 其余：未确认成功。
    """
    code = resp.status_code
    if code in (307, 308):
        return None, "Portal 要求 %d 重放请求，已拒绝（避免凭据外发）" % code
    if code in (301, 302, 303):
        location = resp.headers.get("Location", "")
        ok, target, err = check_redirect_target(
            location, base, allowed_paths=(USERSTATUS_JSP, LOGIN_JSP))
        if not ok:
            return None, "重定向目标不被允许：%s" % err
        try:
            follow = session.get(target, timeout=(3, 6), allow_redirects=False)
        except requests.RequestException as exc:
            return None, "获取状态页失败（%s）" % type(exc).__name__
        if 300 <= follow.status_code < 400:
            return None, "状态页再次跳转，判定为循环/非预期重定向"
        if not 200 <= follow.status_code < 300:
            return None, "状态页返回 HTTP %d" % follow.status_code
        body = decode_body(follow, strict=True)
        if body is None:
            return None, "状态页解码失败，判定为结构未知"
        return body, None
    if code == 200:
        body = decode_body(resp, strict=True)
        if body is None:
            return None, "登录响应解码失败，判定为结构未知"
        return body, None
    return None, "登录响应 HTTP %d（未确认成功）" % code


def portal_login(session: requests.Session, account: str, password: str,
                 yys: str, port: int, log: logging.Logger, *,
                 captcha_max_attempts: int = 3):
    """按浏览器真实流程登录（F06/F07）。

    返回 :class:`LoginOutcome`（可解包为 ``(ok, detail)``）。判定要求：
    允许的状态码 + 可信目标 + 状态页账号字段**完整比较**；区分「已有会话」
    与本次认证成功；验证码页 ⇒ 需人工处理。
    """
    return portal_login_detailed(session, account, password, yys, port, log,
                                 captcha_max_attempts=captcha_max_attempts)


def portal_login_detailed(session: requests.Session, account: str, password: str,
                          yys: str, port: int, log: logging.Logger, *,
                          force_login: bool = False,
                          captcha_max_attempts: int = 3) -> LoginOutcome:
    base = portal_base(port)
    # 1) 打开登录页建立会话
    try:
        login_page = session.get(base + LOGIN_JSP, timeout=(3, 6), allow_redirects=False)
    except requests.RequestException as exc:
        return LoginOutcome(False, "无法打开登录页: %s" % type(exc).__name__,
                            status=PortalStatus.AUTH_REQUIRED,
                            error_code=E_PORTAL_UNREACHABLE, no_login_sent=True)

    # A same-origin canonical redirect can appear during startup. Follow it as
    # a credential-free GET so the CAPTCHA form can be inspected safely.
    if login_page.status_code in (301, 302, 303):
        ok, target, reason = check_redirect_target(
            login_page.headers.get("Location", ""), base + "/snnuportal/",
            allowed_paths=(LOGIN_JSP, USERSTATUS_JSP))
        if not ok:
            return LoginOutcome(False, "登录页重定向未被信任: %s" % reason,
                                status=PortalStatus.NEEDS_USER,
                                error_code=E_PORTAL_STRUCTURE_UNKNOWN,
                                no_login_sent=True, diagnostic="PORTAL_REDIRECT_UNTRUSTED")
        try:
            login_page = session.get(target, timeout=(3, 6), allow_redirects=False)
        except requests.RequestException as exc:
            return LoginOutcome(False, "无法获取登录页重定向目标: %s" % type(exc).__name__,
                                status=PortalStatus.AUTH_REQUIRED,
                                error_code=E_PORTAL_UNREACHABLE, no_login_sent=True)
        if login_page.status_code in (301, 302, 303):
            return LoginOutcome(False, "登录页重定向循环，无法确认表单结构",
                                status=PortalStatus.NEEDS_USER,
                                error_code=E_PORTAL_STRUCTURE_UNKNOWN,
                                no_login_sent=True, diagnostic="PORTAL_REDIRECT_LOOP")
    if not 200 <= login_page.status_code < 300:
        return LoginOutcome(False, "登录页返回 HTTP %d（无法确认表单结构）" % login_page.status_code,
                            status=PortalStatus.AUTH_REQUIRED,
                            error_code=E_PORTAL_UNREACHABLE, no_login_sent=True)

    # 2) 只读预检：已有会话且就是本账号 → 不 POST、不声称验证了新密码
    #    （F75-12：状态页显示 `学号@运营商`、提交为纯学号，须按规范化账号比较）
    pre = read_status_page(session, port, log)
    if not force_login and pre is not None:
        pre_status = getattr(pre, "status", None)
        if (pre_status is PortalStatus.ONLINE
                and normalize_account(getattr(pre, "account", None))
                and normalize_account(getattr(pre, "account", None))
                == normalize_account(account)):
            return LoginOutcome(True, "Portal 显示该账号已在线（复用已有会话，未验证新凭据）",
                                status=PortalStatus.ONLINE, already_authenticated=True)
        if pre_status is PortalStatus.NEEDS_USER:
            return LoginOutcome(
                False,
                getattr(pre, "detail", "") or "Portal 状态页需要人工处理",
                status=PortalStatus.NEEDS_USER,
                error_code=getattr(pre, "error_code", None) or E_PORTAL_STRUCTURE_UNKNOWN,
                no_login_sent=True,
            )

    # 3) 提交认证（禁止自动重定向）
    payload = {"sourceurl": "null", "account": account, "password": password,
               "yys": yys, "issave": ""}
    headers = {"Referer": base + LOGIN_JSP, "Origin": base,
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
               "Accept-Language": "zh-CN,zh;q=0.9"}
    from campus_captcha import login_with_captcha
    initial_body = decode_body(login_page) if login_page.status_code == 200 else ""
    try:
        captcha_attempts = max(1, min(3, int(captcha_max_attempts)))
    except (TypeError, ValueError):
        captcha_attempts = 3
    captcha = login_with_captcha(
        session, initial_body or "", base + LOGIN_JSP, payload, headers,
        lambda response: _interpret_auth_response(session, base, response, log),
        decode=decode_body, max_attempts=captcha_attempts)
    if captcha is not None:
        return captcha
    try:
        resp = session.post(base + LOGIN_ACTION, data=payload, headers=headers,
                            timeout=(3, 8), allow_redirects=False)
    except PortalPostGuardBlocked as exc:
        return LoginOutcome(False, "安全复核未通过，登录 POST 未发出：%s"
                            % (exc.guard_reason or "原因未记录"),
                            status=PortalStatus.AUTH_REQUIRED,
                            error_code="E_POST_GUARD_BLOCKED",
                            no_login_sent=True,
                            diagnostic="POST_GUARD_BLOCKED")
    except requests.RequestException as exc:
        return LoginOutcome(False, "登录请求失败: %s" % type(exc).__name__,
                            status=PortalStatus.AUTH_REQUIRED,
                            error_code=E_PORTAL_UNREACHABLE)

    # 4) 解释响应（重定向控制 + 状态码校验）
    body, error = _interpret_auth_response(session, base, resp, log)
    if body is None:
        status = PortalStatus.NEEDS_USER if "重定向" in error or "重放" in error \
            else PortalStatus.AUTH_REQUIRED
        return LoginOutcome(False, error, status=status,
                            error_code=E_PORTAL_STRUCTURE_UNKNOWN,
                            diagnostic="PORTAL_RESPONSE_UNKNOWN")

    limited = portal_device_limit(body)
    if limited is not None:
        return limited

    # A stale "online" session may reveal its CAPTCHA only after the first POST.
    if not re.search(r"密码.{0,4}(错误|有误|不正确)|账号不存在|账户不存在", body):
        challenge = login_with_captcha(
            session, body, base + LOGIN_JSP, payload, headers,
            lambda response: _interpret_auth_response(session, base, response, log),
            decode=decode_body, max_attempts=captcha_attempts)
        if challenge is not None:
            return challenge

    # 5) 状态页结构化校验（完整账号比较）
    outcome = parse_status_page(body, account)
    if outcome.status is PortalStatus.ONLINE:
        return LoginOutcome(True, "Portal 确认已在线（状态页账号完整匹配）",
                            status=PortalStatus.ONLINE)
    if outcome.status is PortalStatus.NEEDS_USER:
        diagnostic = ("CAPTCHA_FORM_INVALID" if outcome.error_code == E_AUTH_CAPTCHA
                      else "PORTAL_RESPONSE_UNKNOWN")
        return LoginOutcome(False, outcome.detail, status=PortalStatus.NEEDS_USER,
                            error_code=outcome.error_code or E_PORTAL_STRUCTURE_UNKNOWN,
                            diagnostic=diagnostic)
    hint = extract_error_hint(body)
    if hint:
        return LoginOutcome(False, "Portal 返回失败信息: " + hint,
                            status=PortalStatus.NEEDS_USER, error_code=E_AUTH_REJECTED)
    return LoginOutcome(False, "登录响应未能确认成功（状态页无有效登录账号）",
                        status=PortalStatus.AUTH_REQUIRED,
                        error_code=E_PORTAL_STRUCTURE_UNKNOWN,
                        diagnostic="PORTAL_RESPONSE_UNKNOWN")


def portal_device_limit(body: str) -> Optional[LoginOutcome]:
    if re.search(r"(在线设备数|同时在线数|在线终端数).{0,18}(已达到?|超过).{0,8}上限|"
                 r"(在线设备数|同时在线数|在线终端数).{0,8}超限|"
                 r"(已达|超过).{0,8}(最大|允许).{0,8}(设备|终端)数", body):
        return LoginOutcome(False, "Portal 报告在线设备数已达上限",
                            status=PortalStatus.NEEDS_USER, error_code=E_AUTH_DEVICE_LIMIT)
    return None


def edge_fallback(log: logging.Logger, force: bool = False) -> BrowserLaunchResult:
    """打开不走系统代理的 Edge 登录页供人工处理（F19）。

    返回 :class:`BrowserLaunchResult`，**如实**反馈是否真的启动成功，
    不得在找不到/启动失败时谎报「已打开 Edge」。
    """
    exe = shutil.which("msedge")
    if not exe:
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES"),
                     os.environ.get("LOCALAPPDATA")):
            if not base:
                continue
            candidate = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if candidate.is_file():
                exe = str(candidate)
                break
    if not exe:
        log.warning("未找到 Edge，请手动访问 %s", PORTAL_ROOT)
        return BrowserLaunchResult(launched=False, error="not_found",
                                   reason="未找到 Edge 可执行文件")
    profile = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "CampusReconnectEdge"
    try:
        subprocess.Popen([exe, "--user-data-dir=%s" % profile,
                          "--no-proxy-server", PORTAL_ROOT],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        log.warning("Edge 启动失败: %s", type(exc).__name__)
        return BrowserLaunchResult(launched=False, executable=exe, error=type(exc).__name__,
                                   reason="Edge 启动失败")
    log.info("已打开 Edge（不走系统代理）的 Portal 登录页，供人工处理。")
    return BrowserLaunchResult(launched=True, executable=exe, reason="已打开 Edge 登录页")


def _cli_adapters() -> RepairAdapters:
    """CLI 侧的适配器集合（全部指向本模块函数，便于测试替换）。"""
    return RepairAdapters(
        wifi_state=wifi_state,
        wifi_reconnect=lambda ssid: wifi_reconnect(ssid, logging.getLogger("campus")),
        resolve_port=resolve_port,
        portal_reachable=portal_reachable,
        probe_online=internet_ok,
        login=portal_login,
    )


def attempt_repair(session: requests.Session, args: argparse.Namespace,
                   log: logging.Logger) -> RepairResult:
    """执行一次重连（CLI）：调用共享服务并按结果决定是否开 Edge 兜底（F14/F19）。"""
    options = RepairOptions.from_namespace(args)
    result = repair_service(session, options, time.monotonic, _cli_adapters(),
                            get_credentials, log=log)
    log.info("重连结果: %s（%s）", "成功" if result.ok else "未成功", result.detail)
    if not result.ok and options.browser_fallback \
            and result.status is PortalStatus.NEEDS_USER:
        edge_fallback(log)
    return result


def diagnose_network(session: requests.Session, target_ssid: str = "",
                     port: Optional[int] = None):
    """综合连通性探测与只读状态页，给出网络/认证状态分类（F08）。

    返回 ``(状态, 各探测结果, 状态页解析|None)``；**不发送任何凭据**。
    """
    results = probe_online(session)
    try:
        ssid, _state = wifi_state()
    except Exception:
        ssid = None
    portal = None
    if port is not None:
        try:
            if portal_reachable(session, port):
                portal = read_status_page(session, port)
        except Exception:
            portal = None
    status = classify_network(ssid, target_ssid, results, portal)
    return status, results, portal


def netcheck(session: requests.Session, args: argparse.Namespace,
             log: logging.Logger) -> int:
    """V0.3 P1 只读三轴健康检查（netcheck）：不切换、不认证、不写系统。

    复用 P0 ``netdiag`` 只读管道（PowerShellRunner 逐命令 ``assert_read_only``
    fail-closed）获取网卡/路由观察，再用 ``campus_network`` 的三轴健康检测给出
    ETHERNET_HEALTH / WIFI_HEALTH / SYSTEM_HEALTH 结论与"如果允许切换，将选择
    哪条路径"的**只读决策**（方案 §3.2/§3.3）。本命令无任何写入口。
    """
    from tools import netdiag

    runner = netdiag.PowerShellRunner()
    observer = NetworkObserver(runner)
    report = observer.observe(target_ssid=args.ssid)
    engine = WindowsProbeEngine()
    snapshot = evaluate(
        report, engine=engine,
        system_probe=lambda: internet_ok(session),
        route_lookup=observer.route_lookup,
    )
    print(format_snapshot(snapshot))
    if args.json:
        print(json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2))
    log.info("netcheck 完成（只读）：建议=%s，是否切换=%s",
             snapshot.recommendation.preferred if snapshot.recommendation
             else None,
             snapshot.recommendation.would_switch if snapshot.recommendation
             else None)
    return 0


def failover(session: requests.Session, args: argparse.Namespace,
             log: logging.Logger) -> int:
    """V0.3 P3 只读故障切换监测（failover）：运行状态机，不执行任何动作。

    复用 P0 ``netdiag`` 只读管道 + P1 三轴健康评估，把每帧观测喂给
    :class:`campus_failover.NetworkFailoverManager`（**MONITOR 只读监测模式**），
    输出 11 态状态机的当前状态、优先出口、滞回计数与本轮计划。

    本命令**没有执行器**，且 MONITOR 模式不允许执行任何动作：不切换路由、
    不发 Portal 认证、不写 Metric、不触碰 Clash、不重连 Wi-Fi。
    """
    from tools import netdiag

    runner = netdiag.PowerShellRunner()
    observer = NetworkObserver(runner)
    engine = WindowsProbeEngine()
    policy = FailoverPolicy(
        detection_interval=float(max(1, args.interval)),
        failure_threshold=int(max(1, args.threshold)),
        auth_cooldown=float(max(0, args.auth_cooldown)),
        switch_min_interval=float(max(0, args.switch_min_interval)),
    )
    for issue in policy.validate():
        log.warning("策略参数告警：%s", issue)
    manager = NetworkFailoverManager(policy=policy, mode=FailoverMode.MONITOR,
                                     log=lambda message: log.info("%s", message))
    frames = max(1, int(args.frames))
    results: List[dict] = []
    now = time.monotonic()
    for index in range(frames):
        report = observer.observe(target_ssid=args.ssid)
        snapshot = evaluate(report, engine=engine,
                            system_probe=lambda: internet_ok(session),
                            route_lookup=observer.route_lookup)
        result = manager.tick(now, snapshot)
        results.append(result.to_dict())
        print(format_tick(result, title="帧 %d/%d" % (index + 1, frames)))
        if index + 1 < frames and args.interval > 0:
            time.sleep(args.interval)
            now += args.interval
    if args.json:
        print(json.dumps(results if frames > 1 else results[0],
                         ensure_ascii=False, indent=2))
    log.info("failover 完成（只读监测）：状态=%s，计划=%d 项，已执行=%d 项",
             manager.state.value, len(results[-1]["plan"]),
             len(results[-1]["executed"]))
    return 0


def _snnu_ops(session: requests.Session, observer: Any, log: logging.Logger,
              interface: Optional[str], *, require_web: bool = False,
              force_login: bool = False, cancelled=lambda: False,
              captcha_max_attempts: int = 3,
              sleep=time.sleep) -> SnnuOps:
    """P4 CLI 侧的注入式能力集合（指向本模块真实函数，便于测试替换）。

    ``repair`` 封装调用 ``campus_core.repair_service``（**不重写认证引擎**，
    AGENTS §3.1），并把已绑定源地址的会话传入，使 Portal 解析/状态/认证/验证
    四步全部经 SNNU 接口（方案 §6.2）。

    F75-14：预检的**免 DNS IP 级证据也必须受接口约束** —— 模块级 ``IP_TCP_PROBE``
    不绑定源地址，会经默认路由（以太网）成功握手，使 ``snnu --auth`` 恒短路返回
    「公网已连通，无需认证」。故 ``repair`` 为 ``probe_online`` 注入绑定 SNNU 源地址
    的接口级探针（取不到源地址时不产生 IP 级证据）。
    """

    def _bound_tcp_probe(source_ip: Optional[str]):
        """接口级 IP 探测：绑定 SNNU 源地址后再连接（F75-14）。

        源地址不可得时**fail-closed**：返回恒不可达的探针而**不**回退到未绑定的
        :data:`IP_TCP_PROBE` —— 否则默认路由（以太网）的成功握手会再次掩盖
        「无线实际不通」，使预检恒判在线而永不重认证。
        """
        if not source_ip:
            return lambda host, port, timeout: False
        return lambda host, port, timeout: IP_TCP_PROBE_BOUND(
            host, port, timeout, source_ip)

    def _repair(bound_session: Any, options: RepairOptions) -> RepairResult:
        if require_web:
            # Portal 或过滤网关可能允许 TCP 握手；认证前后都按网页内容确认公网。
            verify_web = partial(verify_internet, stop_on_failed_gate=True)
            adapters = replace(
                _cli_adapters(), probe_online=verify_web, wifi_state=lambda: wifi_state(interface),
                login=lambda sess, account, password, yys, port, logger: portal_login_detailed(
                    sess, account, password, yys, port, logger, force_login=force_login,
                    captcha_max_attempts=captcha_max_attempts))
            return repair_service(bound_session, options, time.monotonic,
                                  adapters, get_credentials, log=log,
                                  cancelled=cancelled, sleep=sleep)
        try:
            source_ip = _refresh_binding().source_ip
        except Exception as exc:  # 取不到源地址 ⇒ 不做 IP 级证据（见 _bound_tcp_probe）
            log.warning("读取 SNNU 源地址失败，本次不做接口级 IP 级证据：%s",
                        type(exc).__name__)
            source_ip = None
        probe = _bound_tcp_probe(source_ip)
        adapters = replace(_cli_adapters(),
                           wifi_state=lambda: wifi_state(interface),
                           probe_online=lambda sess: internet_ok(sess, tcp_probe=probe))
        return repair_service(bound_session, options, time.monotonic,
                              adapters, get_credentials, log=log)

    binding_report = None

    def _binding_report():
        collect_binding = getattr(observer, "observe_wifi_binding", None)
        if require_web and callable(collect_binding):
            return collect_binding()
        collect_health = getattr(observer, "observe_health", None)
        return collect_health() if callable(collect_health) else observer.observe(target_ssid="SNNU")

    def _refresh_binding():
        nonlocal binding_report
        binding_report = _binding_report()
        adapter = next((item for item in binding_report.adapters
                        if getattr(item, "name", "") == interface), None)
        if (adapter is None or getattr(adapter, "virtual", None) is True
                or getattr(adapter, "media", "wifi") != "wifi"):
            raise RuntimeError("未找到 SNNU 对应的物理无线接口")
        source = _wifi_source_ip(binding_report, adapter.if_index)
        return InterfaceBinding(interface=interface or "",
                                if_index=adapter.if_index, source_ip=source)
    def _bind_interface(bound_session, binding):
        nonlocal binding_report
        from campus_network import _interface_dns
        # The same read supplies the source address and its DNS configuration.
        report, binding_report = binding_report, None
        if report is None:
            report = _binding_report()
        transport = WindowsProbeEngine().for_interface(
            binding.if_index, binding.source_ip,
            _interface_dns(report, binding.if_index))
        return bool(transport.interface_bound and transport.bind_session(bound_session))
    return SnnuOps(
        wifi_state=lambda: wifi_state(interface),
        wifi_reconnect=lambda ssid: wifi_reconnect(ssid, log,
                                                   interface=interface),
        ip_ready=lambda: _ipv4_ready(interface),
        route_lookup=observer.route_lookup,
        resolve_port=resolve_port,
        portal_reachable=portal_reachable,
        read_status=lambda sess, port: read_status_page(sess, port, log),
        repair=_repair,
        bind_interface=_bind_interface,
        refresh_binding=_refresh_binding,
    )

def snnu(session: requests.Session, args: argparse.Namespace,
         log: logging.Logger) -> int:
    """V0.3 P4 SNNU 备用链路与接口绑定认证（受控）。

    - 默认**只读识别**：关联检查/重连、等待 IP 就绪、**出口证明**、Portal 端口
      解析/可达/状态识别；全程不提交凭据；
    - ``--auth`` 才在**出口已确认为 SNNU 接口**后经绑定会话提交一次受控认证
      （须用户显式授权；复用单实例互斥体，避免并发认证）。

    无法证明出口经 SNNU 接口时，返回"无线认证路径未确认"且**不发送真实凭据**
    （AGENTS §3.6 / 方案 §6.2）。
    """
    from tools import netdiag

    # 受控认证前先取进程级互斥体（fail-closed）：拒绝并发认证（F18）。
    if args.auth and not ensure_single_instance(log):
        log.error("已有实例在运行：拒绝并发受控认证。")
        return 1
    if args.auth:
        log.warning("--auth：将经 SNNU 接口提交一次真实认证（受控、前台上人）。")

    runner = netdiag.PowerShellRunner()
    observer = NetworkObserver(runner)
    report = observer.observe(target_ssid=args.ssid)
    probe_engine = WindowsProbeEngine()
    snapshot = evaluate(report, engine=probe_engine,
                        system_probe=lambda: internet_ok(session),
                        route_lookup=observer.route_lookup)
    wifi = snapshot.wifi
    interface = wifi.interface if wifi is not None else None
    if_index = wifi.if_index if wifi is not None else None
    source_ip = wifi.source_ip if wifi is not None else None

    ops = _snnu_ops(session, observer, log, interface)
    link = SnnuBackupLink(
        ops=ops, session=session, target_ssid=args.ssid,
        interface=interface or "", if_index=if_index, source_ip=source_ip,
        allow_auth=bool(args.auth), reconnect_wifi=not args.no_reconnect,
        port=args.port, operator=args.yys, account_format=args.account_format,
        log=lambda message: log.info("%s", message))
    result = link.run()
    print(format_backup_result(result))
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    log.info("snnu 完成：ok=%s，stage=%s，提交凭据=%s",
             result.ok, result.stage.value, result.credentials_sent)
    return 0 if result.ok else 1


def _load_adapters_config() -> Optional[dict]:
    """读取 ``adapters.json``（P0 产物）；缺失/损坏时返回 ``None``（不臆断角色）。"""
    try:
        with open(SCRIPT_DIR / "adapters.json", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _route_roles(observer: Any, ssid: str) -> Tuple[Any, Any, Any]:
    """解析以太网/Wi-Fi 角色与只读诊断报告（配置优先，其次物理分类）。"""
    report = observer.observe(target_ssid=ssid)
    roles = resolve_roles(report, _load_adapters_config())
    return report, roles.get("ethernet"), roles.get("wifi")


def _build_route_guard(observer: Any, runner: Any, eth: Any, wifi: Any,
                       args: argparse.Namespace, log: logging.Logger, *,
                       timers: Optional[TimerTable] = None) -> RouteGuard:
    """构造路由卫士（journal 落盘到 ``logs/route_journal.json``，崩溃恢复用）。"""
    policy = FailoverPolicy(
        detection_interval=float(max(1, getattr(args, "interval", 15))),
        failure_threshold=int(max(1, getattr(args, "threshold", 3))),
        auth_cooldown=float(max(0, getattr(args, "auth_cooldown", 180))),
        switch_min_interval=float(max(0, getattr(args, "switch_min_interval", 300))))
    return RouteGuard(
        ops=build_windows_route_ops(
            observer, runner, writer=getattr(args, "metric_writer", None),
            allowed_if_indices=[value for value in (
                getattr(eth, "if_index", None), getattr(wifi, "if_index", None))
                if value is not None]),
        ethernet_if=eth.if_index if eth is not None else None,
        wifi_if=wifi.if_index if wifi is not None else None,
        policy=policy,
        journal=RouteJournal(LOG_DIR / "route_journal.json"),
        timers=timers,
        authorized=bool(getattr(args, "yes", False)),
        log=lambda message: log.info("%s", message))


def _wifi_source_ip(report: Any, if_index: Optional[int]) -> Optional[str]:
    """从只读诊断报告取无线接口的 IPv4 源地址（供 SNNU 会话绑定使用）。"""
    from campus_network import _pick_ipv4
    return _pick_ipv4(report, if_index)


def _build_composite_executor(observer: Any, report: Any, wifi: Any,
                              args: argparse.Namespace, log: logging.Logger,
                              guard: RouteGuard) -> CompositeExecutor:
    """组合 P4（SNNU）与 P5（路由）执行器为单一副作用门背后的唯一执行器。

    角色对象来自 ``resolve_roles``（``netdiag.AdapterRecord``）：接口名取 ``name``，
    无线 IPv4 源地址从只读报告的 IP 表取得（仅用于会话绑定，不做出口假定）。
    """
    interface = (getattr(wifi, "interface", None)
                 or getattr(wifi, "name", None)) if wifi is not None else None
    wifi_if = getattr(wifi, "if_index", None) if wifi is not None else None
    source_ip = _wifi_source_ip(report, wifi_if)
    def _portal_action() -> Any:
        # SNNU 认证会把 HTTP 会话限定在无线接口。单独创建会话以免影响系统轴检测。
        with direct_session() as session:
            link = SnnuBackupLink(
                ops=_snnu_ops(session, observer, log, interface, require_web=True), session=session,
                target_ssid=args.ssid, interface=interface or "", if_index=wifi_if,
                source_ip=source_ip, allow_auth=True, reconnect_wifi=False, port=args.port,
                operator=args.yys, account_format=args.account_format,
                log=lambda message: log.info("%s", message))
            return link.run()

    def _wifi_action() -> bool:
        return wifi_reconnect(args.ssid, log, interface=interface)

    snnu = SnnuBackupExecutor(portal_action=_portal_action,
                              wifi_action=_wifi_action,
                              log=lambda message: log.info("%s", message))
    return CompositeExecutor(snnu=snnu, route=MetricExecutor(guard),
                             log=lambda message: log.info("%s", message))


def _build_remote_guard(log: logging.Logger, *, defer_failback: bool = True,
                        probe_interval: float = 30.0):
    """构造 P7 远程保障守卫（读经 P0 ``netdiag`` 只读管道，零写命令）。"""
    from campus_remote import RemoteSafetyGuard, build_windows_remote_ops
    from tools import netdiag

    ops = build_windows_remote_ops(netdiag.PowerShellRunner(timeout=20))
    return RemoteSafetyGuard(ops=ops, probe_interval=probe_interval,
                             defer_failback=defer_failback,
                             log=lambda message: log.info("%s", message))


def _route_journal_pending() -> Optional[dict]:
    """读取路由变更日志中的未完成事务（只读；无日志/无待恢复项返回 ``None``）。"""
    from campus_route_guard import RouteJournal

    try:
        return RouteJournal(LOG_DIR / "route_journal.json").pending()
    except Exception:
        return None


def remote(session: requests.Session, args: argparse.Namespace,
           log: logging.Logger) -> int:
    """V0.3 P7 远程保障（默认**只读**）。

    复用 P0 ``netdiag`` 只读管道（已含 ``remote_control``：进程/端口/UDP/睡眠/
    自动登录/自启项）完成三件事：

    1. **远控探测与敏感期判定**（方案 §7.3）——是否存在已建立的远控会话；
    2. **无人值守就绪自检**（方案 §7.3）——睡眠/休眠、自动登录、远控与托盘自启、
       凭据在位、远控自动重连（人工项）；
    3. **崩溃恢复可见性**（方案 §7.2）——报告路由变更日志中是否有未完成事务
       （处置仍由 ``route --recover`` 或托盘启动时自动执行）。

    本命令**不切换路由、不认证、不触碰远控进程**，默认也不写任何文件
    （``--log`` 才追加关联事件日志）。
    """
    from campus_remote import (MonitorWatchdog, RemoteEventLog, RemoteProbe,
                               format_remote_status)
    from tools import netdiag

    runner = netdiag.PowerShellRunner()
    observer = NetworkObserver(runner)
    report = observer.observe(target_ssid=args.ssid)
    probe = RemoteProbe.from_report(report)
    guard = _build_remote_guard(log,
                                probe_interval=float(max(5, args.probe_interval)))
    now = time.monotonic()
    status = guard.observe(probe, now)
    readiness = guard.readiness(probe)
    watchdog = MonitorWatchdog()
    decision = watchdog.check(now, alive=True)

    events = None
    if args.log:
        events = RemoteEventLog(LOG_DIR / "remote_guard.jsonl")
        correlation = events.new_correlation_id()
        events.record("remote", "远控探测：%s" % status.reason,
                      correlation_id=correlation)
        for warning in readiness.warnings:
            events.record("system", "无人值守缺口：%s" % warning,
                          correlation_id=correlation)
    print(format_remote_status(status, readiness=readiness, events=events,
                               watchdog=decision))
    pending = _route_journal_pending()
    if pending:
        print("崩溃恢复：检测到未完成的路由变更事务 %s（目标=%s）—— 请执行 "
              "route --recover（托盘启动时也会自动恢复）。"
              % (pending.get("operation_id"), pending.get("target")))
    else:
        print("崩溃恢复：未发现未完成的路由变更事务。")
    if args.json:
        print(json.dumps({"status": status.to_dict(),
                          "readiness": readiness.to_dict(),
                          "watchdog": decision.to_dict(),
                          "pending_transaction": pending},
                         ensure_ascii=False, indent=2))
    log.info("remote 完成（只读）：远控=%s，敏感期=%s，就绪缺口=%d 项",
             status.activity, status.sensitive, len(readiness.warnings))
    return 0


def remote_app(args: argparse.Namespace, log: logging.Logger) -> int:
    """V0.4-2/3 UU 远程（网易 GameViewer）后台处理。

    需求（2026-10-16 用户）：UU 远程在「断网 → 重连」后会卡在「正在重新连接」
    而连不上本机；希望确认网络真连上后把 UU 远程后台清退重启。

    - 默认（无参数）：**只读发现**——不切换路由、不认证、不清退/重启任何进程；
    - ``--restart``：**有副作用**——清退用户态 ``GameViewer`` /
      ``GameViewerLauncher`` 并按自启项重启；``GameViewerService`` 与
      ``Server``/``Healthd`` 一律不动（方案 §3.2）。仅在**显式**指定时执行。
    """
    from campus_remote_app import (RestartGuard, build_windows_remote_app_ops,
                                   discover, format_status, restart_user_app)

    ops = build_windows_remote_app_ops()
    status = discover(ops)
    print(format_status(status))
    if not args.restart:
        log.info("remote-app 只读发现：进程 %d 个（清退范围 %d 个），服务=%s，错误=%s",
                 len(status.processes), len(status.user_processes),
                 status.service_state.get("status") or "未知", status.error or "无")
        return 0

    log.warning("--restart：将清退并重启用户态 UU 远程进程（GameViewer / "
                "GameViewerLauncher）；不动 GameViewerService。")
    result = restart_user_app(ops, status=status,
                              guard=RestartGuard(cooldown=float(args.cooldown)))
    print("[清退重启] %s（%s）：%s" % (result.action, "成功" if result.ok else "未完成",
                                  result.detail))
    if result.killed:
        print("  已清退 PID：%s" % ", ".join(str(pid) for pid in result.killed))
    if result.launched:
        print("  已按自启项重启：%s" % result.launched)
    log.info("remote-app 清退重启结果：action=%s ok=%s", result.action, result.ok)
    return 0 if result.ok else 1


def route(session: requests.Session, args: argparse.Namespace,
          log: logging.Logger) -> int:
    """V0.3 P5 受控路由切换与路由卫士（快照 / 崩溃恢复 / 受控切换 / 受控 AUTO）。

    - **默认只读**：输出路由快照（接口 Metric、默认路由、当前出口）与未完成事务，
      零写入、零路由变更；
    - ``--recover``：读取变更日志，处置未完成事务（已生效则提交，否则按快照回滚）；
    - ``--apply {ethernet,wifi}``：受控执行**一次**事务式切换（快照 → 最小变更 →
      出口验证 IPv4+IPv6 → 失败回滚）；须 ``--yes`` 显式授权，且取单实例互斥体；
    - ``--auto``：受控运行 11 态状态机（``FailoverMode.AUTO``）并接入真实组合执行器；
      须 ``--yes`` 显式授权，且取单实例互斥体。

    危险操作黑名单（AGENTS §3.12）在本命令无任何入口：只允许受限的
    ``Set-NetIPInterface -InterfaceMetric``（:func:`campus_route_guard.assert_write_allowed`）。
    """
    from tools import netdiag

    if (args.apply or args.auto) and not args.yes:
        log.error("受控路由变更需显式授权：请加 --yes（前台上人、单人值守）。")
        return 2
    if args.apply or args.auto:
        if not ensure_single_instance(log):
            log.error("已有实例在运行：拒绝并发路由变更。")
            return 1
        log.warning("--yes：允许真实路由/Metric 变更（受控、前台上人、单人值守）。")

    runner = netdiag.PowerShellRunner()
    observer = NetworkObserver(runner)
    report, eth, wifi = _route_roles(observer, args.ssid)
    log.info("角色解析：以太网 ifIndex=%s，Wi-Fi ifIndex=%s",
             eth.if_index if eth is not None else None,
             wifi.if_index if wifi is not None else None)

    # --recover 用无冷却、无授权的卫士（恢复是安全动作，不受授权门禁约束），但仍须单实例互斥。
    if args.recover:
        if not ensure_single_instance(log):
            log.error("已有实例在运行：拒绝并发路由恢复。")
            return 1
        guard = _build_route_guard(observer, runner, eth, wifi, args, log)
        recovered = guard.recover()
        if recovered is None:
            print("崩溃恢复：未发现未完成的路由变更事务（无需恢复）。")
            if args.json:
                print(json.dumps({"recovered": None}, ensure_ascii=False,
                                 indent=2))
            log.info("route --recover 完成：无未完成事务。")
            return 0
        print(format_route_change(recovered))
        if args.json:
            print(json.dumps(recovered.to_dict(), ensure_ascii=False, indent=2))
        log.info("route --recover 完成：状态=%s，已回滚=%s",
                 recovered.status.value, recovered.rolled_back)
        return 0

    if args.apply:
        guard = _build_route_guard(observer, runner, eth, wifi, args, log,
                                   timers=TimerTable())
        record = guard.apply(args.apply, "命令行受控切换（--apply）")
        print(format_route_change(record))
        if args.json:
            print(json.dumps(record.to_dict(), ensure_ascii=False, indent=2))
        log.info("route --apply 完成：target=%s，状态=%s，ok=%s",
                 args.apply, record.status.value, record.ok)
        return 0 if record.ok else 1

    if args.auto:
        guard = _build_route_guard(observer, runner, eth, wifi, args, log)
        recovered = guard.recover()     # AUTO 启动前先做崩溃恢复
        if recovered is not None:
            print(format_route_change(recovered))
        executor = _build_composite_executor(observer, report, wifi,
                                             args, log, guard)
        # V0.3 P7：远程会话敏感期推迟自动切回（方案 §4.3）。受控 CLI 入口要求
        # **显式**加 --defer-failback 才接入门禁（默认不接入，行为与 P5 一致）；
        # 托盘侧默认开启（见 campus_tray_failover / 托盘配置 remote_defer_failback）。
        defer_failback = bool(getattr(args, "defer_failback", False))
        remote = (_build_remote_guard(log) if defer_failback else None)
        manager = NetworkFailoverManager(
            policy=guard.policy, mode=FailoverMode.AUTO, executor=executor,
            failback_gate=(remote.failback_gate if remote is not None else None),
            log=lambda message: log.info("%s", message))
        frames = max(1, int(args.frames))
        now = time.monotonic()
        for index in range(frames):
            if remote is not None:
                remote.poll(now)    # 每轮刷新远控状态（按 probe_interval 节流）
            report = observer.observe(target_ssid=args.ssid)
            snapshot = evaluate(report, engine=WindowsProbeEngine(),
                                system_probe=lambda: internet_ok(session),
                                route_lookup=observer.route_lookup)
            result = manager.tick(now, snapshot)
            print(format_tick(result, title="AUTO 帧 %d/%d" % (index + 1, frames)))
            if args.json:
                print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
            if index + 1 < frames and args.interval > 0:
                time.sleep(args.interval)
                now += args.interval
        log.info("route --auto 完成：状态=%s，执行动作=%d 项",
                 manager.state.value, len(result.executed))
        return 0

    # 默认：只读快照（零写入）。
    guard = _build_route_guard(observer, runner, eth, wifi, args, log)
    snapshot = guard.snapshot()
    print(format_route_snapshot(snapshot, journal=guard.journal))
    if args.json:
        print(json.dumps({"snapshot": snapshot.to_dict(),
                          "pending": guard.journal.pending()},
                         ensure_ascii=False, indent=2))
    log.info("route 快照完成（只读）：以太网 ifIndex=%s，Wi-Fi ifIndex=%s，"
             "当前出口 ifIndex=%s", guard.ethernet_if, guard.wifi_if,
             snapshot.primary_egress_if_index)
    return 0


def status(session: requests.Session, args: argparse.Namespace) -> None:
    ssid, state = wifi_state()
    print("无线网卡状态 : %s（SSID: %s）" % (state, ssid or "未连接"))
    port, port_source = resolve_port(session, args.port)
    if port is None:
        print("Portal 端口  : 未解析出（%s）" % port_source)
        print("Portal 可达  : 否（端口未确定）")
    else:
        print("Portal 端口  : %d（%s）" % (port, port_source))
        print("Portal 可达  : %s" % ("是" if portal_reachable(session, port) else "否"))
    results = probe_online(session)
    for result in results:
        note = "通过" if result.ok else ("失败(%s)" % result.error if result.error else "未通过")
        print("公网探测      : %s -> %s" % (result.source, note))
    portal = read_status_page(session, port) if port is not None else None
    verdict = classify_network(ssid, getattr(args, "ssid", "") or "", results, portal)
    print("综合判定      : %s" % verdict.value)
    print("凭据已保存    : %s" % ("是" if get_credentials() else "否（先执行 configure）"))
    proxy = read_proxy_settings()
    if proxy:
        enabled = proxy.get("enable")
        print("系统代理      : %s（%s）" % ("开启" if enabled else "关闭", proxy.get("server") or "-"))
        bypass = proxy.get("bypass") or ""
        entries = [e.strip() for e in bypass.split(";") if e.strip()]
        missing = [h for h in BYPASS_HOSTS if not any(
            _bypass_entry_matches(e, h) for e in entries)]
        if missing:
            print("代理绕过列表  : 未包含 %s  <-- Edge 将无法直接打开登录页，"
                  "请执行 fix-bypass 或在 Clash Verge 中添加" % ", ".join(missing))
        else:
            print("代理绕过列表  : 已包含 Portal 地址（Edge 可直接登录）")
    print("说明：探测失败不必然代表校园账号掉线，可能是探测地址被限制；"
          "以本页 Portal 可达 + 直连探测综合判断。")


_SINGLE_INSTANCE_GUARD: Optional[SingleInstanceGuard] = None


def claim_single_instance(log: logging.Logger) -> SingleInstanceResult:
    """进程级单实例保护（F18）。

    使用**正确声明 ABI** 的命名互斥体（``CreateMutexW`` 的 ``argtypes``/``restype``
    已声明，``HANDLE`` 按指针宽度处理）；持有可关闭句柄避免 GC 失效。
    创建失败时 **fail-closed**：调用方须拒绝启动后台认证。
    ``once`` 与 ``watch``/托盘共用同一互斥体，避免 ``watch`` 单实例被 ``once`` 绕过。
    """
    global _SINGLE_INSTANCE_GUARD
    if os.name != "nt":
        return SingleInstanceResult(ok=True)
    guard = SingleInstanceGuard(log=log)
    result = guard.acquire()
    if result.already_running:
        log.error("已有一个监控实例在运行，本次退出（互斥体保护）。")
    elif not result.ok:
        log.error("%s（fail-closed，拒绝后台认证）", result.detail)
    else:
        _SINGLE_INSTANCE_GUARD = guard   # 持有句柄引用，进程存活期间保持互斥
    return result


def ensure_single_instance(log: logging.Logger) -> bool:
    return claim_single_instance(log).ok


def _mask_account(account: str) -> str:
    """账号脱敏：仅保留首尾字符（``--dry-run`` 报告用，F20）。"""
    text = str(account or "")
    if len(text) <= 2:
        return "*" * len(text)
    return "%s%s%s" % (text[0], "*" * (len(text) - 2), text[-1])


def dry_run(session: requests.Session, args: argparse.Namespace,
            log: logging.Logger) -> None:
    """预检：除提交认证外的全部步骤，不发送账号密码（账号脱敏，F20）。"""
    ssid, state = wifi_state()
    print("SSID/状态    : %s / %s" % (ssid or "未连接", state))
    port, source = resolve_port(session, args.port)
    if port is None:
        print("认证端口     : 未解析出（%s）" % source)
        print("登录页可达   : 否（端口未确定）")
    else:
        print("认证端口     : %d（%s）" % (port, source))
        print("登录页可达   : %s" % ("是" if portal_reachable(session, port) else "否"))
    creds = get_credentials()
    print("凭据已保存   : %s" % ("是" if creds else "否（先执行 configure）"))
    if creds:
        account, _ = creds
        sent = format_login_account(account, args.account_format, args.yys)
        payload = {"sourceurl": "null", "account": _mask_account(sent),
                   "password": "***已隐藏***", "yys": args.yys, "issave": ""}
        print("将提交的载荷 : %s" % payload)
    print("dry-run 完成：未发送任何认证请求。")


def watch(session: requests.Session, args: argparse.Namespace,
          log: logging.Logger) -> None:
    """常驻监测：三表分离（V0.3 P2）。

    - **网络检测计时器持续运行**：无论是否处于认证冷却，每个 ``interval``
      都探测一次公网（修复 P0-T6 取证缺陷 —— 冷却期探测被整体暂停）；
    - **Portal 认证冷却只限制认证**：由 ``TimerTable.auth_allowed()`` 门控，
      不参与探测节奏；``next_attempt`` 一旦登记，**恢复不抹掉**最短间隔；
    - 需人工处理（凭据/验证码/结构未知）时停止自动频繁重试；
    - 全程使用 ``time.monotonic`` 与 ``time.sleep``（测试用虚拟时钟替换）。
    """
    if not ensure_single_instance(log):
        return
    log.info("开始监测：目标 Wi-Fi=%r，yys=%s，间隔 %d 秒，连续 %d 次失败触发，冷却 %d 秒。",
             args.ssid, args.yys or "(默认校园网)", args.interval,
             args.threshold, args.cooldown)
    failures = 0
    timers = TimerTable()
    needs_user = False
    verified_online = False   # 本段「在线」是否已做连接后上网校验（V0.4-1）
    while True:
        try:
            online, via = internet_ok(session)
            if online:
                if failures:
                    log.info("公网恢复。")
                failures = 0
                needs_user = False
                # V0.4-1：每次「在线」（含刚连上/刚恢复）校验一次真实上网；
                # 失败只记日志，不影响探测节奏，也不触发重认证。
                if not verified_online:
                    verified_online = True
                    _verify_after_connect(session, log)
                # 注意：**不**重置认证冷却 —— 恢复不抹掉最短重连间隔（F09）
            else:
                verified_online = False
                failures += 1
                if failures < args.threshold:
                    log.info("公网探测失败（%d/%d）：%s", failures, args.threshold,
                             via or "无明细")
                elif failures == args.threshold:
                    log.warning("连续 %d 次失败，判定疑似掉线（%s）。", failures,
                                via or "无明细")
                if needs_user:
                    log.warning("需人工处理（凭据/验证码/Portal 结构），暂停自动重连。")
                elif failures >= args.threshold and timers.auth_allowed(time.monotonic()):
                    result = attempt_repair(session, args, log)
                    timers.note_auth(time.monotonic(), args.cooldown)
                    if getattr(result, "needs_user", False):
                        needs_user = True
                    elif getattr(result, "network_ok", None) is True:
                        # 确认窗口内自愈：修复预检（复核探测）已确认公网连通 ⇒
                        # 判定为探测抖动而非真实掉线，清零失败计数，避免阈值之后
                        # 逐轮重复告警与重复修复（P8 K-4）。
                        log.info("确认窗口内公网已连通（修复预检），判定为探测抖动，"
                                 "已抑制本次掉线判定。")
                        failures = 0
            # 网络检测计时器：持续运行 —— 探测节奏恒为 interval，认证冷却（auth）
            # 与切换冷却（switch）都不得推迟它（V0.3 P2 三表分离）。
            timers.schedule_detection(time.monotonic(), args.interval)
            time.sleep(args.interval)
        except KeyboardInterrupt:
            log.info("用户终止。")
            return
        except Exception as exc:
            log.warning("监测异常: %s；下一轮继续。", type(exc).__name__)
            time.sleep(args.interval)


def _port_type(value: str) -> int:
    """CLI 端口参数：接受 1..65535（与动态识别能力一致，F20）。"""
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("端口必须是整数")
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须在 1..65535 之间")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SNNU 校园网自动重连助手（Windows）")
    parser.add_argument("--version", action="version", version="%(prog)s " + __version__,
                        help="显示版本号并退出")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("configure", help="把账号密码存入 Windows 凭据管理器")
    p_status = sub.add_parser("status", help="查看 Wi-Fi、Portal、公网与代理绕过状态")
    p_status.add_argument("--port", type=_port_type, default=None,
                          help="默认动态识别端口；可强制指定 1..65535 的端口")
    sub.add_parser("fix-bypass", help="把 Portal 地址写入系统代理绕过列表")
    sub.add_parser(
        "verify",
        help="V0.4-1 连接后真实上网校验（跟随重定向抓真实页面，只读，失败退出码 1）")
    p_netcheck = sub.add_parser(
        "netcheck",
        help="V0.3 P1 只读三轴网络健康检查（不切换路由、不发认证）")
    p_netcheck.add_argument("--ssid", default="SNNU",
                            help="目标校园 Wi-Fi 名称，默认 SNNU")
    p_netcheck.add_argument("--json", action="store_true",
                            help="额外输出机器可读 JSON（三轴快照契约）")
    p_failover = sub.add_parser(
        "failover",
        help="V0.3 P3 只读故障切换监测（运行 11 态状态机，不执行任何动作）")
    p_failover.add_argument("--ssid", default="SNNU",
                            help="目标校园 Wi-Fi 名称，默认 SNNU")
    p_failover.add_argument("--frames", type=int, default=1,
                            help="监测帧数（默认 1；观察滞回/冷却需多帧，如 --frames 8）")
    p_failover.add_argument("--interval", type=int, default=15,
                            help="检测间隔秒数（同时是多帧之间的等待秒数），默认 15")
    p_failover.add_argument("--threshold", type=int, default=3,
                            help="主链路连续可靠失败阈值，默认 3")
    p_failover.add_argument("--auth-cooldown", type=int, default=180,
                            help="Portal 认证冷却秒数（只限制认证），默认 180")
    p_failover.add_argument("--switch-min-interval", type=int, default=300,
                            help="链路切换最短间隔秒数（只限制路由变更），默认 300")
    p_failover.add_argument("--json", action="store_true",
                            help="额外输出机器可读 JSON（TickResult 契约）")
    p_snnu = sub.add_parser(
        "snnu",
        help="V0.3 P4 SNNU 备用链路与接口绑定认证（默认只读识别，--auth 受控认证）")
    p_snnu.add_argument("--ssid", default="SNNU",
                        help="目标校园 Wi-Fi 名称，默认 SNNU")
    p_snnu.add_argument("--port", type=_port_type, default=None,
                        help="Portal 认证端口；默认动态识别，失效时可强制指定")
    p_snnu.add_argument("--yys", choices=("mobile", "unicom", "telecom", ""),
                        default="mobile",
                        help="运营商: mobile(移动)/unicom(联通)/telecom(电信)/''(默认校园网)")
    p_snnu.add_argument("--account-format", choices=("plain", "isp"),
                        default="plain",
                        help="账号提交格式: plain=学号(默认); isp=学号@运营商")
    p_snnu.add_argument("--no-reconnect", action="store_true",
                        help="不主动重连 Wi-Fi（仅观察关联状态）")
    p_snnu.add_argument("--auth", action="store_true",
                        help="受控提交真实凭据（默认关闭；须经用户授权，前台上人）")
    p_snnu.add_argument("--json", action="store_true",
                        help="额外输出机器可读 JSON（BackupLinkResult 契约）")
    p_route = sub.add_parser(
        "route",
        help="V0.3 P5 受控路由切换与路由卫士（默认只读快照；"
             "--recover 崩溃恢复；--apply/--auto 受控真实变更，需 --yes）")
    p_route.add_argument("--ssid", default="SNNU",
                         help="目标校园 Wi-Fi 名称，默认 SNNU")
    p_route.add_argument("--port", type=_port_type, default=None,
                         help="Portal 认证端口；默认动态识别，失效时可强制指定")
    p_route.add_argument("--yys", choices=("mobile", "unicom", "telecom", ""),
                         default="mobile",
                         help="运营商: mobile(移动)/unicom(联通)/telecom(电信)/''(默认校园网)")
    p_route.add_argument("--account-format", choices=("plain", "isp"),
                         default="plain",
                         help="账号提交格式: plain=学号(默认); isp=学号@运营商")
    p_route.add_argument("--apply", choices=("ethernet", "wifi"), default=None,
                         help="受控执行一次路由切换（快照→最小变更→出口验证→回滚）")
    p_route.add_argument("--auto", action="store_true",
                         help="受控运行 AUTO 状态机（接入真实组合执行器）")
    p_route.add_argument("--recover", action="store_true",
                         help="崩溃恢复：读取变更日志并处置未完成事务")
    p_route.add_argument("--yes", action="store_true",
                         help="显式授权真实路由变更（前台上人、单人值守）")
    p_route.add_argument("--frames", type=int, default=1,
                         help="--auto 的监测帧数（默认 1）")
    p_route.add_argument("--interval", type=int, default=15,
                         help="--auto 的检测间隔秒数，默认 15")
    p_route.add_argument("--threshold", type=int, default=3,
                         help="主链路连续可靠失败阈值，默认 3")
    p_route.add_argument("--auth-cooldown", type=int, default=180,
                         help="Portal 认证冷却秒数（只限制认证），默认 180")
    p_route.add_argument("--switch-min-interval", type=int, default=300,
                         help="链路切换最短间隔秒数（只限制路由变更），默认 300")
    p_route.add_argument("--defer-failback", action="store_true",
                         help="--auto 时接入 P7「远程会话敏感期推迟切回」门禁"
                              "（受控入口默认不接入；托盘侧默认开启）")
    p_route.add_argument("--json", action="store_true",
                         help="额外输出机器可读 JSON（路由快照/变更记录契约）")
    p_remote = sub.add_parser(
        "remote",
        help="V0.3 P7 远程保障（远控探测 / 敏感期 / 无人值守就绪自检，默认只读）")
    p_remote.add_argument("--ssid", default="SNNU",
                          help="目标校园 Wi-Fi 名称，默认 SNNU")
    p_remote.add_argument("--probe-interval", type=int, default=30,
                          help="远控探测最小间隔秒数（节流），默认 30")
    p_remote.add_argument("--log", action="store_true",
                          help="把本次事件追加到 logs/remote_guard.jsonl（默认不写文件）")
    p_remote.add_argument("--json", action="store_true",
                          help="额外输出机器可读 JSON（远程保障契约）")
    p_remote_app = sub.add_parser(
        "remote-app",
        help="V0.4-2/3 UU 远程（网易 GameViewer）后台：默认只读发现，--restart 清退重启")
    p_remote_app.add_argument(
        "--restart", action="store_true",
        help="**有副作用**：清退并重启用户态 UU 远程进程（GameViewer / "
             "GameViewerLauncher），不动 GameViewerService 与 Server/Healthd")
    p_remote_app.add_argument(
        "--cooldown", type=int, default=300,
        help="两次真实清退的最小间隔秒数（默认 300）")
    for command in ("once", "watch"):
        p = sub.add_parser(command, help="单次尝试" if command == "once" else "常驻自动重连")
        p.add_argument("--ssid", default="SNNU", help="目标校园 Wi-Fi 名称，默认 SNNU")
        p.add_argument("--port", type=_port_type, default=None,
                       help="Portal 认证端口；默认动态识别，失效时可强制指定")
        p.add_argument("--yys", choices=("mobile", "unicom", "telecom", ""), default="mobile",
                       help="运营商: mobile(移动)/unicom(联通)/telecom(电信)/''(默认校园网)")
        p.add_argument("--account-format", choices=("plain", "isp"), default="plain",
                       help="账号提交格式: plain=学号(默认, 同浏览器表单); isp=学号@运营商")
        p.add_argument("--browser-fallback", action="store_true",
                       help="失败时打开不走系统代理的 Edge 登录页")
        p.add_argument("--reconnect-wifi", action="store_true",
                       help="Wi-Fi 未连接时先用 netsh 尝试重连")
        if command == "once":
            p.add_argument("--force", action="store_true",
                           help="在线也强制执行一次认证（仅 once，会提交真实凭据）")
            p.add_argument("--dry-run", action="store_true",
                           help="只做端口/可达性/凭据预检，不发送认证请求")
        if command == "watch":
            p.add_argument("--interval", type=int, default=15, help="检测间隔秒数")
            p.add_argument("--threshold", type=int, default=3, help="连续失败次数阈值")
            p.add_argument("--cooldown", type=int, default=180, help="两次尝试最小间隔秒数")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    log = setup_logging(args.verbose)
    log.info("命令: %s", args.command)
    if args.command == "configure":
        configure()
        return
    # watch 参数校验放在建立会话/任何副作用之前（F20：无效参数无网络/系统副作用）
    if args.command == "watch":
        if args.interval < 5 or args.cooldown < 60 or args.threshold < 1:
            log.error("参数不合法: interval>=5, cooldown>=60, threshold>=1")
            raise SystemExit(2)
    session = direct_session()
    if args.command == "status":
        status(session, args)
    elif args.command == "verify":
        ok, detail = verify_internet(session)
        if ok:
            log.info("连接后上网校验通过：%s", detail)
        else:
            log.error("连接后上网校验未通过（疑似「假死」）：%s", detail)
        raise SystemExit(0 if ok else 1)
    elif args.command == "netcheck":
        raise SystemExit(netcheck(session, args, log))
    elif args.command == "failover":
        raise SystemExit(failover(session, args, log))
    elif args.command == "snnu":
        raise SystemExit(snnu(session, args, log))
    elif args.command == "route":
        raise SystemExit(route(session, args, log))
    elif args.command == "remote":
        raise SystemExit(remote(session, args, log))
    elif args.command == "remote-app":
        raise SystemExit(remote_app(args, log))
    elif args.command == "fix-bypass":
        if not fix_bypass(log):
            raise SystemExit(1)
    elif args.command == "once":
        if args.dry_run:
            dry_run(session, args, log)
            return
        # F18：once 认证与 watch/托盘共用同一进程级互斥体（fail-closed）
        if not ensure_single_instance(log):
            raise SystemExit(1)
        online, _ = internet_ok(session)
        if args.force and online:
            log.warning("--force：当前网络正常，仍将提交一次真实认证（仅用于接口验证）。")
        elif online:
            log.info("当前网络正常，无需认证（预检用 --dry-run，强制测试用 --force）。")
            return
        result = attempt_repair(session, args, log)
        if not result.ok:
            raise SystemExit(1)
    elif args.command == "watch":
        watch(session, args, log)


if __name__ == "__main__":
    main()
