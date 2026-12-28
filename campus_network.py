# -*- coding: utf-8 -*-
"""V0.3 P1 网络观察层与独立健康检测（campus_network）。

本模块只回答三个互不混淆的问题（方案 §3.2）：

- :attr:`HealthAxis.ETHERNET_HEALTH`：有线网络是否真正可用；
- :attr:`HealthAxis.WIFI_HEALTH`：SNNU 无线网络是否真正可用；
- :attr:`HealthAxis.SYSTEM_HEALTH`：Windows 当前默认网络是否可用。

职责边界（V0.3 专项规则 2）：
- 本模块**只读**：不切换路由、不发认证、不写系统，输出"如果允许切换，
  将选择哪条路径"的**决策建议**（:class:`Recommendation`），执行留给 P3；
- 复用 V0.2 既有能力：``tools/netdiag`` 只读取证管道（P0）、
  ``campus_core.probe_matches`` 严格内容匹配（F08/T18）、
  ``campus_reconnect.internet_ok`` 全局探测语义（由调用方注入）；
- 指定接口探测使用 IP_UNICAST_IF 回读确认 + 源地址绑定；系统最佳路由仅描述
  当前系统出口，不冒充备用接口的传输证据。约束失败则 PROBE_UNRELIABLE。
- 多站点聚合：任何单一探测点失败都不构成"全网断"结论；
- 危险动作黑名单同样适用：本模块没有任何写操作入口。
"""
from __future__ import annotations

import ipaddress
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

from campus_core import (PROBE_EXACT, PROBE_HTML_TITLE, PortalStatus, ProbeSpec,
                         probe_matches)
from tools import netdiag

__all__ = [
    "CONTRACT_VERSION", "DEFAULT_TARGET_SSID", "DEFAULT_TCP_TARGETS",
    "DEFAULT_HTTP_TARGETS", "DEFAULT_DNS_TARGETS", "DEFAULT_GATEWAY_PORTS",
    "HealthState", "HealthAxis", "ProbeOutcome", "EgressInfo",
    "InterfaceHealth", "SystemHealth", "Recommendation",
    "NetworkHealthSnapshot", "NetworkObserver", "InterfaceHealthChecker",
    "WindowsProbeEngine", "bind_source_address", "resolve_roles",
    "recommend_path", "evaluate", "format_snapshot", "proxy_tun_signature",
]

CONTRACT_VERSION = "v03-p1-health-1"
DEFAULT_TARGET_SSID = "SNNU"

#: 公网 TCP 探测点（多点；单点失败不判全网断）。
#: P8/K-6（2026-10-15 真机取证）：原 ``1.1.1.1:443`` / ``8.8.8.8:443`` 在本校园网
#: **2/2 超时不可达**（各 4s 超时，实测；``114.114.114.114``/``180.76.76.76``/``119.29.29.29``
#: 的 443 同样超时），导致 TCP 轴恒有失败项、噪声淹没真实信号、每轮多付两次超时。
#: 改为实测可达（各 ~15ms）且分属两家不同供应商的公共 DoH 端点（裸 IP，不依赖 DNS），
#: 仍保留双点聚合；协议同为 TCP:443。
DEFAULT_TCP_TARGETS: Tuple[Tuple[str, int], ...] = (
    ("223.5.5.5", 443),      # AliDNS DoH（阿里）
    ("120.53.53.53", 443))   # DNSPod DoH（腾讯）

#: HTTP/HTTPS 内容探测点（严格匹配，复用 V0.2 ProbeSpec/probe_matches）。
#: P8/K-5（2026-10-15 真机取证）：原先的 ``www.msftconnecttest.com``（http 与 https 两条）
#: 在本校园网 **3/3 不可达**（DNS/连接失败），已换成实测可达的等价目标（各 3/3 通过）。
#: 保留 ``http://`` 与 ``https://`` 双 scheme，并分属三家不同供应商（Mozilla/Apple/Microsoft）。
DEFAULT_HTTP_TARGETS: Tuple[ProbeSpec, ...] = (
    ProbeSpec("https://detectportal.firefox.com/success.txt",
              "success", PROBE_EXACT),
    ProbeSpec("https://captive.apple.com/hotspot-detect.html",
              "Success", PROBE_HTML_TITLE),
    ProbeSpec("http://www.msftncsi.com/ncsi.txt",
              "Microsoft NCSI", PROBE_EXACT),
)

#: DNS 探测名（任一成功即认为解析器工作）。
DEFAULT_DNS_TARGETS: Tuple[str, ...] = ("www.baidu.com", "www.qq.com")

#: 网关端口仅用于诊断；不响应不能单独判定网关不可达。
DEFAULT_GATEWAY_PORTS: Sequence[int] = (443, 80)

#: Portal 劫持特征（命中重定向目标即判 CAPTIVE_PORTAL）。
PORTAL_HINTS = ("snnuportal/login.jsp", "202.117.144.205",
                "net.snnu.edu.cn")

#: APIPA（DHCP 失败自分配）前缀——有地址但不可用。
APIPA_PREFIX = "169.254."

#: 探测超时（秒）。
_DEFAULT_TIMEOUT = 3.0


class HealthState(Enum):
    """接口健康分类（方案 §3.3，九类）。"""

    HEALTHY = "HEALTHY"
    LINK_DOWN = "LINK_DOWN"
    NO_IP = "NO_IP"
    GATEWAY_UNREACHABLE = "GATEWAY_UNREACHABLE"
    DNS_FAILURE = "DNS_FAILURE"
    CAPTIVE_PORTAL = "CAPTIVE_PORTAL"
    INTERNET_UNREACHABLE = "INTERNET_UNREACHABLE"
    PROBE_UNRELIABLE = "PROBE_UNRELIABLE"
    UNKNOWN = "UNKNOWN"


class HealthAxis(Enum):
    """三个互不混淆的检测轴（方案 §3.2）。"""

    ETHERNET_HEALTH = "ETHERNET_HEALTH"
    WIFI_HEALTH = "WIFI_HEALTH"
    SYSTEM_HEALTH = "SYSTEM_HEALTH"


@dataclass(frozen=True)
class ProbeOutcome:
    """一层探测的结果记录（可追溯证据）。"""

    layer: str            # link/ip/gateway/route/tcp/http/dns/remote
    target: str
    ok: bool
    detail: str = ""
    kind: str = ""        # dns/timeout/connection/http_status/...

    def to_dict(self) -> Dict[str, Any]:
        return {"layer": self.layer, "target": self.target, "ok": self.ok,
                "detail": self.detail, "kind": self.kind}


@dataclass
class EgressInfo:
    """一次出口识别的结果（Find-NetRoute）。"""

    target: str = ""
    source_ip: Optional[str] = None
    if_index: Optional[int] = None
    interface_alias: Optional[str] = None
    interface_metric: Optional[int] = None
    error: Optional[str] = None

    @classmethod
    def from_netdiag(cls, data: Dict[str, Any]) -> "EgressInfo":
        return cls(target=str(data.get("target") or ""),
                   source_ip=data.get("source_ip"),
                   if_index=data.get("if_index"),
                   interface_alias=data.get("interface_alias"),
                   interface_metric=data.get("interface_metric"),
                   error=data.get("error"))


@dataclass
class InterfaceHealth:
    """一张网卡（主轴）的健康结论。"""

    axis: HealthAxis
    interface: str
    if_index: Optional[int]
    state: HealthState
    evidence: List[str] = field(default_factory=list)
    layers: List[ProbeOutcome] = field(default_factory=list)
    egress_confirmed: Optional[bool] = None   # True/False/None(无法证明)
    source_ip: Optional[str] = None
    #: V0.5-4：该接口自己的 IPv4 DNS 配置（**不回退**系统全局解析器）。
    #: 接口受限验证（``campus_reconnect.PathVerificationRequest``）必须带上它，
    #: 否则无法在「只走这张网卡」的前提下解析域名 —— 缺 DNS ⇒ fail-closed。
    dns_servers: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"axis": self.axis.value, "interface": self.interface,
                "if_index": self.if_index, "state": self.state.value,
                "evidence": list(self.evidence),
                "layers": [p.to_dict() for p in self.layers],
                "egress_confirmed": self.egress_confirmed,
                "source_ip": self.source_ip,
                "dns_servers": list(self.dns_servers)}


@dataclass
class SystemHealth:
    """系统轴：Windows 当前默认网络是否可用 + 当前出口。"""

    axis: HealthAxis = HealthAxis.SYSTEM_HEALTH
    online: Optional[bool] = None
    source: str = ""
    egress: Optional[EgressInfo] = None
    evidence: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"axis": self.axis.value, "online": self.online,
                "source": self.source,
                "egress": self.egress.__dict__ if self.egress else None,
                "evidence": list(self.evidence)}


@dataclass
class Recommendation:
    """只读决策：如果允许切换，将选择哪条路径（P1 不执行）。"""

    preferred: Optional[str]        # "ethernet"/"wifi"/None
    reason: str
    would_switch: bool
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"preferred": self.preferred, "reason": self.reason,
                "would_switch": self.would_switch, "warnings": list(self.warnings)}


@dataclass
class NetworkHealthSnapshot:
    """一次三轴健康快照（P1 契约）。"""

    contract_version: str = CONTRACT_VERSION
    generated_at: str = ""
    host: str = ""
    ethernet: Optional[InterfaceHealth] = None
    wifi: Optional[InterfaceHealth] = None
    system: Optional[SystemHealth] = None
    recommendation: Optional[Recommendation] = None
    wifi_only: bool = False
    #: v0.13.25：必填采集失败降级的**部分快照**。partial 恒不可信
    #: （观测门禁拒绝 FULL、不得成为 LKG），仅保留身份/签名新鲜度与
    #: 子原因，避免整轮丢弃导致发布周期拉长、快照必过期。
    partial: bool = False
    partial_reasons: Tuple[str, ...] = ()
    #: v0.13.25：采集时刻的代理/TUN 签名（虚拟适配器 + 出口 + 默认路由
    #: 接口集合；托盘再并入系统代理开关/端点）。第一档 DEGRADED 凭 LKG
    #: 放行时要求实时签名与 LKG 零变化；只读比较，禁止旧值回写。
    proxy_signature: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_version": self.contract_version,
            "generated_at": self.generated_at,
            "host": self.host,
            "ethernet": self.ethernet.to_dict() if self.ethernet else None,
            "wifi": self.wifi.to_dict() if self.wifi else None,
            "wifi_only": self.wifi_only,
            "system": self.system.to_dict() if self.system else None,
            "recommendation": (self.recommendation.to_dict()
                               if self.recommendation else None),
            "partial": self.partial,
            "partial_reasons": list(self.partial_reasons),
            "proxy_signature": list(self.proxy_signature),
        }


# --------------------------------------------------------------------------- #
# 观察层（复用 P0 netdiag 只读管道）
# --------------------------------------------------------------------------- #
class NetworkObserver:
    """只读网络观察：把 ``netdiag`` 诊断报告与按需路由查询包成对象。"""

    def __init__(self, runner: Any) -> None:
        self._runner = runner

    def observe(self, target_ssid: str = DEFAULT_TARGET_SSID
                ) -> "netdiag.DiagReport":
        """一次完整只读观察（P0 契约 v03-p0-diag-1 的报告）。"""
        return netdiag.collect(self._runner, target_ssid=target_ssid)

    def observe_health(self) -> "netdiag.DiagReport":
        return netdiag.collect_health(self._runner)

    def observe_wifi_binding(self) -> "netdiag.DiagReport":
        return netdiag.collect_wifi_binding(self._runner)

    def route_lookup(self, target: str) -> Optional[EgressInfo]:
        """按目标地址查询系统最佳路由（Find-NetRoute，不发包）。

        失败/无输出返回 ``None``（= 无法证明，调用方据此判 UNKNOWN 族）。
        """
        script = netdiag.COMMANDS["route_lookup"].replace("{target}", str(target))
        try:
            rc, out, err = self._runner.run("route_lookup", script)
        except Exception:
            return None
        data = netdiag.parse_egress((int(rc), str(out), str(err)),
                                    target=str(target))
        if data.get("error"):
            return None
        return EgressInfo.from_netdiag(data)


def resolve_roles(report: Any,
                  config: Optional[Dict[str, Any]] = None
                  ) -> Dict[str, Optional[netdiag.AdapterRecord]]:
    """角色解析：``adapters.json`` 配置优先，其次物理分类；多候选不指派。

    - 配置命中（GUID 或 PNPDeviceID 匹配）使用配置指定网卡；
    - 否则物理以太网/Wi-Fi 各**恰有 1 张**时自动指派；
    - 多于 1 张候选时保持 ``None``，由人工确认（不臆断首选）。
    """
    roles: Dict[str, Optional[netdiag.AdapterRecord]] = {"ethernet": None,
                                                         "wifi": None}
    eth = [a for a in report.adapters if a.category == "physical-ethernet"]
    wifi = [a for a in report.adapters if a.category == "physical-wifi"]
    if config:
        for role, pool in (("ethernet", eth), ("wifi", wifi)):
            entry = (config.get("adapters") or {}).get(role)
            if not entry:
                continue
            want_guid = (entry.get("guid") or "").lower()
            want_pnp = (entry.get("pnp_device_id") or "").lower()
            for adapter in pool:
                if ((want_guid and adapter.guid.lower() == want_guid)
                        or (want_pnp
                            and adapter.pnp_device_id.lower() == want_pnp)):
                    roles[role] = adapter
                    break
    if roles["ethernet"] is None and len(eth) == 1:
        roles["ethernet"] = eth[0]
    if roles["wifi"] is None and len(wifi) == 1:
        roles["wifi"] = wifi[0]
    return roles


# --------------------------------------------------------------------------- #
# 真实探测引擎（Windows only；离线测试一律注入假件）
# --------------------------------------------------------------------------- #
class _SourceAddressAdapter:
    """按源地址绑定出网连接的 HTTP 适配器（urllib3 source_address）。"""

    def __init__(self, source_address: Tuple[str, int], **kwargs: Any) -> None:
        self._source_address = source_address
        self._kwargs = kwargs

    def mount(self, session: Any) -> None:
        from requests.adapters import HTTPAdapter

        source_address = self._source_address

        class _Bound(HTTPAdapter):
            def init_poolmanager(self, connections, maxsize, block=False,
                                 **pool_kwargs):
                pool_kwargs["source_address"] = source_address
                super().init_poolmanager(connections, maxsize, block=block,
                                         **pool_kwargs)

        session.mount("http://", _Bound(**self._kwargs))
        session.mount("https://", _Bound(**self._kwargs))


def bind_source_address(session: Any, source_ip: Optional[str]) -> bool:
    """把会话出网连接绑定到指定源地址（复用 urllib3 ``source_address``）。

    返回是否成功绑定；``source_ip`` 为空时返回 ``False``。

    **重要**：在 Windows 上"绑定源地址"**不等于**"证明出口" —— 系统仍可能按目标
    地址把连接路由到其他接口。因此调用方必须另行用 ``Find-NetRoute`` 确认实际出口
    （方案 §3.2、AGENTS §3.6）；无法确认时**不得**发送真实凭据。

    V0.3 P4 的 SNNU 接口绑定认证（``campus_snnu``）复用本函数。
    """
    if not source_ip:
        return False
    _SourceAddressAdapter((str(source_ip), 0)).mount(session)
    return True


class WindowsProbeEngine:
    """只提供指定接口的受限探测工厂，不提供全局 DNS 回退。"""

    def __init__(self, timeout: float = _DEFAULT_TIMEOUT) -> None:
        self.timeout = timeout

    def for_interface(self, if_index, source_ip, dns_servers=()):
        from campus_transport import InterfaceTransport
        return InterfaceTransport(if_index, source_ip, dns_servers,
                                  timeout=self.timeout)



# --------------------------------------------------------------------------- #
# 分层健康检测
# --------------------------------------------------------------------------- #
def _attr(value: Any, name: str, default: Any = None) -> Any:
    """对象属性 / 字典键双兼容读取（假件既可能是 SimpleNamespace 也可能是 dict）。"""
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _valid_ipv4(address: Optional[str]) -> bool:
    """严格验证非 APIPA/回环/组播/未指定的 IPv4 源地址。"""
    try:
        ip = ipaddress.IPv4Address(address)
    except (ValueError, TypeError, ipaddress.AddressValueError):
        return False
    return not (ip.is_link_local or ip.is_loopback or ip.is_unspecified or ip.is_multicast)


def _pick_ipv4(report: Any, if_index: Optional[int]) -> Optional[str]:
    if if_index is None:
        return None
    for row in getattr(report, "ip_addresses", []):
        if row.get("if_index") == if_index and row.get("address_family") == "IPv4":
            address = row.get("ip_address")
            state = str(row.get("address_state") or "").lower()
            if _valid_ipv4(address) and state in ("", "4", "preferred"):
                return str(address)
    return None


def _default_route(report: Any, if_index: Optional[int]) -> Optional[Any]:
    if if_index is None:
        return None
    for row in getattr(report, "default_routes", []):
        if (row.get("if_index") == if_index
                and row.get("address_family") == "IPv4"):
            return row
    return None


def _interface_dns(report: Any, if_index: Optional[int]) -> List[str]:
    """仅取该接口的 IPv4 DNS 配置；不回退系统全局解析器。"""
    servers = []
    for row in getattr(report, "dns_servers", []):
        if row.get("if_index") == if_index:
            servers.extend(row.get("server_addresses") or [])
    # TUN fake-ip DNS（198.18.0.0/15）只回黑洞地址，不作为接口 DNS。
    return [s for s in servers
            if not str(s).startswith(("198.18.", "198.19."))]


def is_snnu_login_url(url: str) -> bool:
    """只认学校 Portal 的实际主机和登录页，拒绝主机名或查询参数里的相似字符串。"""
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in ("http", "https")
                and parsed.hostname in ("202.117.144.205", "net.snnu.edu.cn")
                and parsed.username is None
                and parsed.path.rstrip("/").lower() in ("", "/snnuportal", "/snnuportal/login.jsp"))
    except ValueError:
        return False


class InterfaceHealthChecker:
    """按方案 §3.2 的分层模型检测单个接口是否真正可用。

    层级：链路（Status）→ IP（有效 IPv4）→ 网关（路由 + 可达性）→
    出口确认（Find-NetRoute 证明）→ 公网 TCP → HTTP 内容 → DNS → 可选远控。
    """

    def __init__(self, engine: Any = None, *,
                 tcp_targets: Sequence[Tuple[str, int]] = DEFAULT_TCP_TARGETS,
                 http_targets: Sequence[ProbeSpec] = DEFAULT_HTTP_TARGETS,
                 dns_targets: Sequence[str] = DEFAULT_DNS_TARGETS,
                 gateway_ports: Sequence[int] = DEFAULT_GATEWAY_PORTS,
                 remote_targets: Sequence[Tuple[str, int]] = (),
                 portal_probe: Optional[Callable[[str, Any], Optional[PortalStatus]]] = None,
                 parallel_probes: bool = False,
                 timeout: float = _DEFAULT_TIMEOUT) -> None:
        self.engine = engine
        self.tcp_targets = tuple(tcp_targets)
        self.http_targets = tuple(http_targets)
        self.dns_targets = tuple(dns_targets)
        self.gateway_ports = tuple(gateway_ports)
        self.remote_targets = tuple(remote_targets)
        self.portal_probe = portal_probe
        self.parallel_probes = parallel_probes
        self.timeout = timeout

    def check(self, axis: HealthAxis, adapter: Any, report: Any,
              route_lookup: Optional[Callable[[str], Any]] = None
              ) -> InterfaceHealth:
        # route_lookup 只描述系统最佳路由，不作为指定接口传输的证明。
        evidence: List[str] = []
        layers: List[ProbeOutcome] = []
        name = getattr(adapter, "name", "")
        index = getattr(adapter, "if_index", None)
        ipv4 = _pick_ipv4(report, index)
        confirmed = None

        def record(layer, target, ok, detail="", kind=""):
            layers.append(ProbeOutcome(layer, target, ok, detail, kind))
            if not ok:
                evidence.append("%s 层：%s（%s）" % (layer, target, detail))

        def result(state):
            return InterfaceHealth(axis, name, index, state, evidence, layers,
                                   confirmed, ipv4, _interface_dns(report, index))

        status = str(getattr(adapter, "status", "")).lower()
        record("link", name, status == "up", "Status=%s" % status)
        if status != "up":
            return result(HealthState.LINK_DOWN)
        record("ip", str(ipv4 or ""), _valid_ipv4(ipv4))
        if not _valid_ipv4(ipv4):
            return result(HealthState.NO_IP)
        route = _default_route(report, index)
        gateway = str(route.get("next_hop") or "") if route else ""
        if not gateway or gateway == "0.0.0.0":
            record("gateway", "(无默认路由)", False, "接口无有效 IPv4 默认路由")
            return result(HealthState.GATEWAY_UNREACHABLE)

        factory = getattr(self.engine, "for_interface", None)
        try:
            scoped = factory(index, ipv4, _interface_dns(report, index)) if callable(factory) else None
            confirmed = getattr(scoped, "interface_bound", None)
        except Exception as exc:
            scoped = None
            evidence.append("接口约束失败：%s" % type(exc).__name__)
        record("route", "ifIndex=%s" % index, confirmed is True,
               "IP_UNICAST_IF + 源地址绑定（不是系统最佳路由）")
        if confirmed is not True:
            return result(HealthState.PROBE_UNRELIABLE)

        # 网关不一定开放 TCP 端口；仅作为诊断提示，不截断公网验证。
        for port in self.gateway_ports:
            ok = scoped.tcp_connect(gateway, port, timeout=self.timeout)
            record("gateway", "%s:%d" % (gateway, port), bool(ok),
                   "端口不响应不等同网关不可达" if not ok else "")
            if ok:
                break
        tcp_jobs = [partial(scoped.tcp_connect, host, port, timeout=self.timeout)
                    for host, port in self.tcp_targets]
        http_jobs = [partial(scoped.http_probe, spec.url, timeout=self.timeout)
                     for spec in self.http_targets]
        dns_jobs = [partial(scoped.dns_resolve, target) for target in self.dns_targets]
        jobs = tcp_jobs + http_jobs + dns_jobs
        if self.parallel_probes and jobs:
            with ThreadPoolExecutor(max_workers=min(len(jobs), 8)) as pool:
                replies = iter(list(pool.map(lambda job: job(), jobs)))
        else:
            replies = (job() for job in jobs)
        tcp_ok = 0
        for host, port in self.tcp_targets:
            ok = bool(next(replies))
            tcp_ok += int(ok)
            record("tcp", "%s:%d" % (host, port), ok)
        http_ok = portal_hits = 0
        for spec in self.http_targets:
            probe = next(replies)
            status_code = _attr(probe, "status_code", 0) or 0
            redirected = bool(_attr(probe, "redirected", False))
            body = str(_attr(probe, "body", "") or "")
            final_url = str(_attr(probe, "final_url", "") or "")
            ok = probe_matches(spec, status_code, body, redirected=redirected)
            location = str(_attr(probe, "redirect_url", "") or "")
            if location:
                try:
                    final_url = urljoin(spec.url, location)
                except ValueError:
                    final_url = ""
            portal = redirected and is_snnu_login_url(final_url)
            http_ok += int(ok)
            portal_hits += int(portal)
            record("http", spec.url, ok,
                   "Portal 重定向" if portal else str(_attr(probe, "error", "")),
                   "captive" if portal else "")
        dns_ok = 0
        for target in self.dns_targets:
            ok = bool(next(replies))
            dns_ok += int(ok)
            record("dns", target, ok, "" if ok else "本接口 DNS 解析失败", "dns")
        for host, port in self.remote_targets:
            record("remote", "%s:%d" % (host, port),
                   bool(scoped.tcp_connect(host, port, timeout=self.timeout)))

        if (not portal_hits and http_ok < 2 and axis is HealthAxis.WIFI_HEALTH
                and self.portal_probe):
            portal_status = self.portal_probe(name, scoped)
            if portal_status is PortalStatus.AUTH_REQUIRED:
                portal_hits = 1
                record("portal", "SNNU", False, "状态页确认需要登录", "captive")
            elif portal_status is PortalStatus.ONLINE:
                record("portal", "SNNU", False, "Portal 已登录，但公网探测失败")
        if portal_hits:
            state = HealthState.CAPTIVE_PORTAL
        elif dns_ok == 0:
            state = HealthState.DNS_FAILURE if tcp_ok or http_ok else HealthState.INTERNET_UNREACHABLE
        elif http_ok:
            state = HealthState.HEALTHY
            if tcp_ok < len(self.tcp_targets) or http_ok < len(self.http_targets):
                evidence.append("部分探测失败（多站点聚合后仍判健康）")
        else:
            state = HealthState.INTERNET_UNREACHABLE
        return result(state)


def _state_text(state: Optional[HealthState]) -> str:
    return state.value if state is not None else "缺失"


def recommend_path(ethernet: Optional[InterfaceHealth],
                   wifi: Optional[InterfaceHealth]) -> Recommendation:
    """只读决策：如果允许切换，将选择哪条路径（P1 不执行任何动作）。"""
    warnings: List[str] = []
    for name, health in (("以太网", ethernet), ("Wi-Fi", wifi)):
        if health is None:
            warnings.append("%s角色未解析，无法纳入决策" % name)
        elif health.state in (HealthState.UNKNOWN, HealthState.PROBE_UNRELIABLE):
            warnings.append("%s状态不可判定（%s），不纳入切换决策"
                            % (name, health.state.value))
    eth_state = ethernet.state if ethernet is not None else None
    wifi_state = wifi.state if wifi is not None else None
    unreliable = any(h is not None
                     and h.state in (HealthState.UNKNOWN, HealthState.PROBE_UNRELIABLE)
                     for h in (ethernet, wifi))

    if eth_state == HealthState.HEALTHY:
        return Recommendation("ethernet",
                              "以太网健康：保持当前默认出口，不触发任何切换或"
                              "认证动作", False, warnings)
    if unreliable:
        return Recommendation(None,
                              "存在不可判定/不可靠的健康检测（%s），按方案 §3.3 "
                              "不给出切换建议" % "；".join(warnings),
                              False, warnings)
    if wifi_state == HealthState.HEALTHY:
        return Recommendation(
            "wifi",
            "以太网不健康（%s）且 Wi-Fi 健康；若允许切换将选择 Wi-Fi"
            "（P1 仅给出决策，不执行）" % _state_text(eth_state),
            True, warnings)
    if wifi_state == HealthState.CAPTIVE_PORTAL:
        return Recommendation(
            None,
            "以太网不健康（%s），Wi-Fi 已连接但需要 Portal 认证；P1 只读监测"
            "不执行认证（认证属 P4 受控流程）" % _state_text(eth_state),
            False, warnings)
    if eth_state is None or wifi_state is None:
        return Recommendation(
            None,
            "角色缺失（以太网=%s，Wi-Fi=%s），无法给出切换建议"
            % (_state_text(eth_state), _state_text(wifi_state)),
            False, warnings)
    return Recommendation(
        None,
        "两条链路均不可用（以太网=%s，Wi-Fi=%s）；禁止在两张网卡之间来回切换"
        % (_state_text(eth_state), _state_text(wifi_state)),
        False, warnings)


def proxy_tun_signature(report: Any) -> Tuple[str, ...]:
    """报告时刻的代理/TUN 结构签名（纯函数，只读）。

    由虚拟（TUN/代理）适配器集合、系统出口接口、默认路由接口集合组成。
    任一变化（开关 TUN、代理接管/释放、出口漂移）签名即变。第一档
    DEGRADED 凭 LKG 放行前把实时报告签名与 LKG 签名逐项比较，零变化
    才放行；签名只用于比较，**禁止**把 LKG 的旧值写回系统/配置。
    """
    virtual = sorted(
        "tun:%s:%s" % (getattr(a, "if_index", None), getattr(a, "name", ""))
        for a in getattr(report, "adapters", []) or []
        if getattr(a, "virtual", None) is True)
    egress = (getattr(report, "egress", {}) or {}).get("public_ipv4") or {}
    routes = sorted({
        "route:%s" % row.get("if_index")
        for row in getattr(report, "default_routes", []) or []
        if isinstance(row, dict) and row.get("if_index") is not None})
    return tuple(virtual + ["egress:%s" % egress.get("if_index")] + routes)


def evaluate(report: Any, engine: Any = None, *,
             system_probe: Optional[Callable[[], Tuple[bool, str]]] = None,
             roles: Optional[Dict[str, Optional[Any]]] = None,
             config: Optional[Dict[str, Any]] = None,
             route_lookup: Optional[Callable[[str], Any]] = None,
             remote_targets: Sequence[Tuple[str, int]] = (),
             gateway_ports: Sequence[int] = DEFAULT_GATEWAY_PORTS,
             portal_probe: Optional[Callable[[str, Any], Optional[PortalStatus]]] = None,
             parallel_probes: bool = False,
             ) -> NetworkHealthSnapshot:
    """三轴健康评估入口（一次性快照，只读）。

    参数：
    - ``report``：P0 ``netdiag`` 诊断报告（观察层输入）；
    - ``engine``：探测引擎（离线测试注入 :class:`tests.fakes.FakeProbeEngine`，
      实机传 :class:`WindowsProbeEngine`）；
    - ``system_probe``：系统轴全局探测（实机由 CLI 注入
      ``internet_ok(session)``；离线注入假函数）；
    - ``roles``/``config``：角色解析覆盖/`adapters.json` 配置；
    - ``route_lookup``：出口确认函数（实机用 NetworkObserver.route_lookup）。
    """
    if roles is None:
        roles = resolve_roles(report, config)

    # 出口确认函数：显式传入优先；否则用探测引擎自带的 route_lookup
    # （FakeProbeEngine/未来引擎）；实机由 CLI 包 NetworkObserver.route_lookup。
    lookup = route_lookup
    if lookup is None and engine is not None and hasattr(engine, "route_lookup"):
        lookup = engine.route_lookup

    # v0.13.25 探针超时收紧：checker 此前忽略 engine.timeout 恒用 3s，
    # 托盘传的 2s 从未生效。统一取 engine 超时并封顶 2s——假死时每条
    # 探针都跑满超时，封顶直接决定采集墙钟。
    probe_timeout = getattr(engine, "timeout", None)
    try:
        probe_timeout = float(probe_timeout)
    except (TypeError, ValueError):
        probe_timeout = _DEFAULT_TIMEOUT
    checker = InterfaceHealthChecker(
        engine, remote_targets=remote_targets, gateway_ports=gateway_ports,
        portal_probe=portal_probe, parallel_probes=parallel_probes,
        timeout=max(0.2, min(2.0, probe_timeout)))

    # v0.13.25 两轴并行：以太网/Wi-Fi 探测互不依赖，此前串行使假死时
    # 两轴超时叠加（采集 5.2s→26.4s 的组成部分）。并行后墙钟≈较慢一轴。
    axis_jobs = []
    if roles.get("ethernet") is not None:
        axis_jobs.append(("ethernet", HealthAxis.ETHERNET_HEALTH,
                          roles["ethernet"]))
    if roles.get("wifi") is not None:
        axis_jobs.append(("wifi", HealthAxis.WIFI_HEALTH, roles["wifi"]))
    axis_results: Dict[str, Any] = {}
    if len(axis_jobs) > 1:
        with ThreadPoolExecutor(max_workers=len(axis_jobs)) as pool:
            futures = {key: pool.submit(checker.check, axis, adapter,
                                        report, lookup)
                       for key, axis, adapter in axis_jobs}
            for key, future in futures.items():
                axis_results[key] = future.result()
    else:
        for key, axis, adapter in axis_jobs:
            axis_results[key] = checker.check(axis, adapter, report, lookup)
    ethernet = axis_results.get("ethernet")
    wifi = axis_results.get("wifi")

    system = SystemHealth(axis=HealthAxis.SYSTEM_HEALTH, online=None)
    if system_probe is not None:
        try:
            online, source = system_probe()
        except Exception:
            system.online = None
            system.source = "system_probe 抛错"
        else:
            system.online = bool(online)
            system.source = str(source or "")
    else:
        system.evidence.append("未配置系统轴探测（system_probe=None）")
    egress_v4 = (getattr(report, "egress", {}) or {}).get("public_ipv4")
    if egress_v4 and not egress_v4.get("error"):
        system.egress = EgressInfo.from_netdiag(egress_v4)
        if egress_v4.get("if_index") is None:
            system.evidence.append("IPv4 出口未能识别")
    elif egress_v4 and egress_v4.get("error"):
        system.evidence.append("IPv4 出口识别失败：%s" % egress_v4["error"])

    recommendation = recommend_path(ethernet, wifi)
    wifi_only = (wifi is not None and "adapters" in getattr(report, "commands_executed", ())
                 and not any(item.get("command") == "adapters"
                             for item in getattr(report, "errors", ()))
                 and not any(a.category == "physical-ethernet" for a in report.adapters))
    partial_reasons = tuple(
        "%s：%s" % (item.get("command", "?"), item.get("error", ""))
        for item in getattr(report, "errors", []) or []
        if isinstance(item, dict)
        and item.get("command") in ("adapters", "ip_addresses",
                                    "dns_servers", "default_routes"))
    return NetworkHealthSnapshot(
        generated_at=datetime.now(timezone.utc).astimezone().isoformat(
            timespec="seconds"),
        host=getattr(report, "host", "") or "",
        ethernet=ethernet, wifi=wifi, system=system,
        recommendation=recommendation, wifi_only=wifi_only,
        partial=bool(partial_reasons), partial_reasons=partial_reasons,
        proxy_signature=proxy_tun_signature(report))


def format_snapshot(snapshot: NetworkHealthSnapshot) -> str:
    """人类可读的三轴快照（netcheck 输出）。"""
    lines: List[str] = []
    add = lines.append
    add("=" * 72)
    add("V0.3 P1 三轴网络健康快照（只读：不切换、不认证）")
    add("契约: %s    时间: %s    主机: %s"
        % (snapshot.contract_version, snapshot.generated_at,
           snapshot.host or "-"))
    add("=" * 72)

    for label, health in (("ETHERNET_HEALTH", snapshot.ethernet),
                          ("WIFI_HEALTH", snapshot.wifi)):
        add("")
        add("[%s]" % label)
        if health is None:
            add("  角色未解析（未找到对应物理网卡）")
            continue
        add("  接口: %s (ifIndex=%s)" % (health.interface, health.if_index))
        add("  结论: %s" % health.state.value)
        if health.source_ip:
            add("  源地址: %s" % health.source_ip)
        add("  出口确认: %s" % {
            True: "已确认（系统路由经本接口）",
            False: "未确认（系统最佳路由不走本接口，不可假定成功）",
            None: "无法确认（路由查询失败/未提供）"}[health.egress_confirmed])
        for entry in health.evidence:
            add("  - %s" % entry)

    add("")
    add("[SYSTEM_HEALTH]")
    system = snapshot.system
    if system is None:
        add("  未评估")
    else:
        add("  当前默认网络: %s" % ("在线" if system.online else
                                   "离线" if system.online is False else
                                   "未探测"))
        if system.source:
            add("  探测来源: %s" % system.source)
        if system.egress is not None and system.egress.if_index is not None:
            add("  当前出口: ifIndex=%s（%s）源地址=%s"
                % (system.egress.if_index, system.egress.interface_alias,
                   system.egress.source_ip))
        for entry in system.evidence:
            add("  - %s" % entry)

    add("")
    add("[只读决策] 如果允许切换，将选择哪条路径：")
    rec = snapshot.recommendation
    if rec is not None:
        add("  选择: %s" % (rec.preferred or "（不建议切换）"))
        add("  是否切换: %s" % ("是" if rec.would_switch else "否"))
        add("  依据: %s" % rec.reason)
        for warning in rec.warnings:
            add("  警告: %s" % warning)
    add("=" * 72)
    return "\n".join(lines)
