"""Bound, non-disruptive SNNU standby checks behind a working wired uplink."""
from contextlib import contextmanager
from types import SimpleNamespace
import json
import time

import campus_reconnect as engine
from campus_core import PortalStatus, normalize_account
from campus_install import atomic_json, data_directory
from campus_network import WindowsProbeEngine
from campus_resilience import StandbyWifiGuard, read_device_limit
from campus_session_reset import has_confirmed_internet_failure, reset_wireless_session


def safe_remote(app, wifi_ip):
    """A local UU channel on WLAN is significant even when the default route is wired."""
    from campus_route_safety import quiet_probe
    from campus_uu_watch import evidence
    try:
        if not app.get_config().get("remote_guard"):
            return False
        probe = app.remote.ops.probe()
        if probe.error or any(row.get("state") == "Established" and
                              row.get("local_address") in (wifi_ip, "::ffff:" + wifi_ip)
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
        return None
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
            with campus_deadline(self.clock() + 40, self.clock):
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
            if port not in (8601, 8602):
                return self.note("无线未就绪 · Portal 不可达")
            info = status(session, port)
            if not info or info.status not in (PortalStatus.ONLINE, PortalStatus.AUTH_REQUIRED):
                return self.note("无线未就绪 · 认证状态未知")
            online = info.status == PortalStatus.ONLINE
            detail = "疑似假在线 · 公网未通" if online else "无线待认证"
            if self.detail != detail and not self.hold:
                app.notify("无线备用未就绪", detail + "，保持有线和远控")
            self.hold = True
            if (cfg.get("standby_reauth_enabled") is not True
                    or app._lifeline.last_uu is not True
                    or (online and not cfg.get("standby_session_reset_enabled"))
                    or not safe_remote(app, link.source_ip)):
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
            eth = status(wire, wire_port) if wire_port in (8601, 8602) else None
            if (not eth or eth.status != PortalStatus.ONLINE or not normalize_account(eth.account)
                    or account == normalize_account(eth.account)):
                return self.note("有线账号未区分 · 保留会话")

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
            return same_links() and safe_remote(app, link.source_ip) and allowed()

        def login():
            creds = engine.get_credentials()
            if not creds or creds[0] != username or not allowed() or not hasattr(session, "portal_post_guard"):
                return None
            operator = cfg.get("yys", "mobile")
            name = username + "@" + operator if cfg.get("account_format") == "isp" and operator else username
            used = False

            def before_post(request):
                nonlocal used
                if used or request.url != engine.portal_base(port) + engine.LOGIN_ACTION or not allowed():
                    return False
                used = True
                check = status(session, port)
                if (not check or check.status != original.status
                        or online and normalize_account(check.account) != account):
                    return False
                return (allowed() and same_links()
                        and safe_remote(app, link.source_ip) and allowed())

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
                log=app.log.info, expected_port=port, operator=cfg.get("yys"))
        else:
            path = data_directory() / "standby-auth.json"
            now = time.time()
            if journal.exists() and json.loads(journal.read_text(encoding="utf8"))["stage"] != "finished":
                return self.note("无线有待确认事务 · 暂停认证")
            if path.exists():
                last = json.loads(path.read_text(encoding="utf8"))["last_attempt"]
                if not (now - last >= max(300, int(cfg.get("auth_retry_cooldown", 300)))):
                    return self.note("无线认证冷却中")
            if not confirm():
                return self.note("备用条件变化 · 保留会话")
            atomic_json(path, {"last_attempt": now})
            result = login()
        if not result or not result.ok:
            return self.note("无线未就绪 · 重认证未确认")
        if not allowed() or not app._build_path_verifier().verify(self.wifi).allows_recovery:
            return self.note("认证已通过 · 无线公网仍失败")
        return self.note("无线公网已通过")
