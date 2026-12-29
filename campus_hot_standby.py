"""Bound, non-disruptive SNNU standby checks behind a working wired uplink."""
from contextlib import contextmanager
from types import SimpleNamespace
import ipaddress
import json
import math
import threading
import time
from urllib.parse import parse_qsl

import campus_reconnect as engine
from campus_core import KNOWN_PORTS, PortalStatus, format_login_account, normalize_account
from campus_install import atomic_json, data_directory
from campus_network import WindowsProbeEngine
from campus_resilience import StandbyWifiGuard, read_device_limit
from campus_session_reset import (
    RESET_INTERVAL,
    _identity_matches,
    finish_interrupted_login,
    has_confirmed_internet_failure,
    reset_wireless_session,
)

_ipv6_by_if = {}
_ipv6_lock = threading.Lock()


def _addr_variants(value):
    raw = str(value or "").split("%", 1)[0].strip()
    if not raw:
        return ()
    variants = {raw.casefold()}
    try:
        variants.add(ipaddress.ip_address(raw).compressed.casefold())
    except ValueError:
        pass
    return tuple(variants)


def _wifi_ipv6_addresses(report, if_index):
    if report is None or if_index is None:
        return ()
    addrs = []
    for row in getattr(report, "ip_addresses", ()) or ():
        if row.get("if_index") == if_index and row.get("address_family") == "IPv6":
            raw = str(row.get("ip_address") or "").split("%", 1)[0].strip()
            state = str(row.get("address_state") or "").lower()
            if raw and state in ("", "4", "preferred"):
                addrs.append(raw)
    return tuple(addrs)


def _reset_interval(cfg):
    try:
        value = cfg.get("standby_session_reset_cooldown", 300)
        if isinstance(value, bool):
            return 300
        # v0.13.28 存量冷却迁移：3600/21600 自动降至 ≤300。
        return max(60, min(300, int(value)))
    except (TypeError, ValueError):
        return 300


def _auth_retry_cooldown(cfg):
    try:
        value = cfg.get("auth_retry_cooldown", 300)
        if isinstance(value, bool):
            return 300
        return max(300, int(value))
    except (TypeError, ValueError):
        return 300


def _is_captcha_post(request):
    body = getattr(request, "body", None)
    if body is None:
        return False
    if isinstance(body, bytes):
        body = body.decode("utf-8", errors="ignore")
    elif not isinstance(body, str):
        return False
    from campus_captcha import _CAPTCHA_FIELD
    return any(_CAPTCHA_FIELD.search(k) and bool(v)
               for k, v in parse_qsl(body, keep_blank_values=False))


def _check_safe_remote(app, wifi_ip, wifi_ipv6=()):
    return safe_remote(app, wifi_ip, wifi_ipv6) if wifi_ipv6 else safe_remote(app, wifi_ip)


def safe_remote(app, wifi_ip, wifi_ipv6=()):
    """A local UU channel on WLAN is significant even when the default route is wired."""
    from campus_route_safety import quiet_probe
    from campus_uu_watch import evidence
    try:
        if not app.get_config().get("remote_guard"):
            return False
        probe = app.remote.ops.probe()
        local_addrs = set(_addr_variants(wifi_ip))
        local_addrs.update(_addr_variants("::ffff:" + str(wifi_ip)))
        for addr in wifi_ipv6 or ():
            local_addrs.update(_addr_variants(addr))
        if probe.error or any(row.get("state") == "Established" and
                              bool(set(_addr_variants(row.get("local_address"))) & local_addrs)
                              for row in probe.ports):
            return False
        return quiet_probe(probe, evidence())
    except Exception:
        return False


def bound(session, path):
    transport = getattr(session.get_adapter("http://202.117.144.205/"), "transport", None)
    return (not session.trust_env and not session.proxies
            and getattr(transport, "interface_bound", False)
            and transport.if_index == path.interface_index and transport.source_ip == path.source_ip)


@contextmanager
def scoped(path):
    with engine.direct_session() as session:
        transport = WindowsProbeEngine(timeout=3).for_interface(
            path.interface_index, path.source_ip, path.dns_servers)
        if not transport.interface_bound or not transport.bind_session(session) or not bound(session, path):
            raise ValueError("unconfirmed binding")
        yield session


def live_links(wired, wifi, cfg):
    from campus_network import NetworkObserver, resolve_roles, _interface_dns
    from campus_physical_route import PhysicalObserver
    from tools import netdiag
    runner = netdiag.PowerShellRunner(timeout=6)
    report = netdiag.collect_health(runner)
    roles = resolve_roles(report, engine._load_adapters_config())
    for path in (wired, wifi):
        card = roles.get(path.role)
        if (card is None or card.virtual is not False or card.if_index != path.interface_index
                or not card.guid or not card.mac
                or set(_interface_dns(report, card.if_index)) != set(path.dns_servers)
                or card.name != path.interface_alias or card.status.lower() != "up"
                or engine._wifi_source_ip(report, card.if_index) != path.source_ip):
            return None
    if engine.wifi_state(wifi.interface_alias)[0] != (cfg.get("ssid") or "SNNU").strip():
        return None
    routes = PhysicalObserver(NetworkObserver(runner), runner)
    routes.physical = {wired.interface_index, wifi.interface_index}
    if getattr(routes.route_lookup("8.8.8.8"), "if_index", None) != wired.interface_index:
        with _ipv6_lock:
            _ipv6_by_if.pop(wifi.interface_index, None)
        return None
    with _ipv6_lock:
        _ipv6_by_if[wifi.interface_index] = _wifi_ipv6_addresses(report, wifi.interface_index)
    return roles["wifi"]


def status(session, port):
    return engine.read_status_page(session, port, explicit_login=True, timeout=(2, 3))


class HotStandby:
    def __init__(self, app, clock=time.monotonic):
        self.app = app
        self.clock = clock
        self.guard = StandbyWifiGuard(self.inspect, log=app.log.info)
        self.key = self.last = self.detail = None
        self.hold = False

    def note(self, detail):
        if detail != self.detail and detail:
            self.app.log.info("[无线热备] %s", detail)
        self.detail = self.app._standby_detail = detail
        return SimpleNamespace(detail=detail)

    def clear(self, detail=None):
        self.hold = False
        self.key = self.last = None
        self.guard.failures = 0
        return self.note(detail)

    def tick(self, wired, good_wifi, bad_wifi):
        now = self.clock()
        if not wired or self.app._cancelled():
            return self.clear()
        wifi = good_wifi or bad_wifi
        if not wifi or wifi.interface_index == wired.interface_index:
            return self.clear("无线未就绪 · 等待可靠验证")
        key = (wired.interface_index, wired.source_ip, wifi.interface_index, wifi.source_ip,
               wifi.network_generation, wifi.interface_alias)
        if self.key != key or self.last is None or not 0 <= now - self.last <= 65:
            self.clear()
        self.key, self.last = key, now
        if good_wifi:
            self.guard.failures = 0
            self.hold = False
            return self.note("无线公网已通过")
        self.wired, self.wifi = wired, wifi
        if self.guard.failures < 2:
            self.note("无线公网失败 · 复核中")
        # Only independent, interface-bound failures enter the sampling counter.
        link = SimpleNamespace(if_index=wifi.interface_index, interface=wifi.interface_alias,
                               source_ip=wifi.source_ip)
        return self.guard.confirmed_failure(link, now)

    def inspect(self, link):
        from campus_recovery_deadline import campus_deadline
        try:
            # 65 = the pre-v0.13.26 verification budget (40 - 15 reserve)
            # plus the raised 40 s relogin reserve in
            # reset_wireless_session.  A 40 s window can never satisfy
            # reserve=40, so every online-standby renewal aborted with
            # CampusDeadlineExpired before any POST (2026-12-29 CI).
            with campus_deadline(self.clock() + 65, self.clock):
                return self._inspect(link)
        except Exception as exc:
            self.app.log.warning("[无线热备] 核验中断：%s", type(exc).__name__)
            return self.note("无线未就绪 · 核验未完成")

    def _inspect(self, link):
        app = self.app
        cfg = app.get_config()
        if not cfg.get("lifeline_enabled") or app._cancelled():
            return self.clear()
        observation = app.snapshot_source().observe(self.clock())
        if not observation.trusted:
            return self.clear("备用快照不可信")
        for path in (self.wired, self.wifi):
            current = getattr(observation.snapshot, path.role, None)
            if (not current or current.if_index != path.interface_index or current.source_ip != path.source_ip):
                return self.clear("网卡地址变化 · 等待复核")
        adapter = live_links(self.wired, self.wifi, cfg)
        if not adapter:
            return self.clear("无线未就绪 · 出口或 SSID 未确认")
        with scoped(self.wifi) as session:
            port, _ = engine.resolve_port(session, cfg.get("port"))
            if port not in KNOWN_PORTS:
                return self.note("无线未就绪 · Portal 不可达")
            info = status(session, port)
            if not info or info.status not in (PortalStatus.ONLINE, PortalStatus.AUTH_REQUIRED):
                return self.note("无线未就绪 · 认证状态未知")
            online = info.status == PortalStatus.ONLINE
            detail = "疑似假在线 · 公网未通" if online else "无线待认证"
            if self.detail != detail and not self.hold:
                app.notify("无线备用未就绪", detail + "，保持有线和远控")
            self.hold = True
            with _ipv6_lock:
                cached_ipv6 = _ipv6_by_if.get(link.if_index, ())
            wifi_ipv6 = getattr(adapter, "ipv6_addresses", ()) or cached_ipv6
            if (cfg.get("standby_reauth_enabled") is not True
                    or app._lifeline.last_uu is not True
                    or (online and not cfg.get("standby_session_reset_enabled"))
                    or not _check_safe_remote(app, link.source_ip, wifi_ipv6)):
                return self.note(detail + " · 仅监测")
            return self.authenticate(session, port, link, adapter, cfg, info)

    def authenticate(self, session, port, link, adapter, cfg, original):
        app = self.app
        online = original.status == PortalStatus.ONLINE
        limit = data_directory() / "device-limit.json"
        if not hasattr(app, "_device_limit_retry_at"):
            app._device_limit_retry_at = read_device_limit(limit, monotonic=self.clock)
        if app._device_limit_retry_at > self.clock():
            return self.note("设备数限制 · 等待名额")
        username = engine.keyring.get_password(engine.SERVICE, "username")
        account = normalize_account(username)
        if not account or (online and normalize_account(original.account) != account):
            return self.note("无线账号未确认 · 保留会话")
        with scoped(self.wired) as wire:
            wire_port, _ = engine.resolve_port(wire, cfg.get("port"))
            eth = status(wire, wire_port) if wire_port in KNOWN_PORTS else None
            if (not eth or eth.status != PortalStatus.ONLINE or not normalize_account(eth.account)
                    or account == normalize_account(eth.account)):
                return self.note("有线账号未区分 · 保留会话")

        operator = cfg.get("yys", "mobile")
        reset_interval = _reset_interval(cfg)
        with _ipv6_lock:
            cached_ipv6 = _ipv6_by_if.get(link.if_index, ())
        wifi_ipv6 = getattr(adapter, "ipv6_addresses", ()) or cached_ipv6

        def same_links():
            fresh = live_links(self.wired, self.wifi, cfg)
            return fresh is not None and fresh.guid == adapter.guid and fresh.mac == adapter.mac

        def allowed():
            return (not app._cancelled() and app.get_config() == cfg
                    and getattr(app, "_device_limit_retry_at", 0) <= self.clock()
                    and bound(session, self.wifi))

        def confirm():
            verifier = app._build_path_verifier()
            if (not allowed() or not verifier.verify(self.wired).allows_recovery
                    or not has_confirmed_internet_failure(verifier.verify(self.wifi))):
                return False
            return same_links() and _check_safe_remote(app, link.source_ip, wifi_ipv6) and allowed()

        def login():
            creds = engine.get_credentials()
            if not creds or creds[0] != username or not allowed() or not hasattr(session, "portal_post_guard"):
                return None
            name = format_login_account(username, cfg.get("account_format", "plain"), operator)
            posts_used = 0
            captcha_used = False

            def before_post(request):
                nonlocal posts_used, captcha_used
                if request.url != engine.portal_base(port) + engine.LOGIN_ACTION or not allowed():
                    return False
                is_captcha = _is_captcha_post(request)
                if posts_used == 0:
                    posts_used = 1
                    if is_captcha:
                        captcha_used = True
                elif posts_used == 1 and not captcha_used and is_captcha:
                    posts_used = 2
                    captcha_used = True
                else:
                    return False
                check = status(session, port)
                if (not check or check.status != original.status
                        or online and normalize_account(check.account) != account):
                    return False
                if posts_used == 2 and online and not _identity_matches(
                        session, engine.portal_base(port), link, adapter.mac, username,
                        app.log.info, operator):
                    return False
                return (allowed() and same_links()
                        and _check_safe_remote(app, link.source_ip, wifi_ipv6) and allowed())

            session.portal_post_guard = before_post
            outcome = engine.portal_login_detailed(session, name, creds[1], operator, port,
                                                   app.log, force_login=True, captcha_max_attempts=1)
            if getattr(outcome, "error_code", None) == engine.E_AUTH_DEVICE_LIMIT:
                app._device_limit_retry_at = self.clock() + 900
                atomic_json(limit, {"retry_at": time.time() + 900})
            app.log.info("[无线热备] 登录结果确认=%s，待独立公网复核", bool(outcome.ok))
            return outcome

        journal = data_directory() / "wireless-session-reset.json"
        if online:
            result = reset_wireless_session(
                session=session, wifi=link, mac=adapter.mac, account=username, journal=journal,
                primary_ready=confirm, relogin=login, enabled=True, cancelled=lambda: not allowed(),
                log=app.log.info, expected_port=port, operator=operator,
                reset_interval=reset_interval)
        else:
            path = data_directory() / "standby-auth.json"
            now = time.time()
            pending_reset = False
            if journal.exists():
                try:
                    record = json.loads(journal.read_text(encoding="utf8"))
                    if not isinstance(record, dict):
                        raise ValueError("invalid journal")
                    stage = record.get("stage")
                    last = record.get("last_attempt")
                    # not_sent = POST 未发出、无待确认事务，不暂停认证
                    # （短退避由 reset journal 自身把关）。
                    if stage not in ("finished", "not_sent"):
                        if (stage != "reserved"
                                or type(last) not in (int, float) or not math.isfinite(last)
                                or now - last < reset_interval):
                            return self.note("无线有待确认事务 · 暂停认证")
                        pending_reset = True
                except (OSError, ValueError, KeyError, TypeError):
                    return self.note("无线有待确认事务 · 暂停认证")
            if path.exists():
                try:
                    last = json.loads(path.read_text(encoding="utf8"))["last_attempt"]
                    if type(last) not in (int, float) or not math.isfinite(last):
                        raise ValueError("invalid last_attempt")
                except (OSError, ValueError, KeyError, TypeError):
                    return self.note("无线认证记录异常 · 暂停认证")
                if not (now - last >= _auth_retry_cooldown(cfg)):
                    return self.note("无线认证冷却中")
            if not confirm():
                return self.note("备用条件变化 · 保留会话")
            atomic_json(path, {"last_attempt": now})
            result = login()
            if pending_reset and getattr(result, "ok", False):
                finish_interrupted_login(journal, if_index=link.if_index)
        if not result or not result.ok:
            return self.note("无线未就绪 · 重认证未确认")
        if not allowed() or not app._build_path_verifier().verify(self.wifi).allows_recovery:
            return self.note("认证已通过 · 无线公网仍失败")
        return self.note("无线公网已通过")
