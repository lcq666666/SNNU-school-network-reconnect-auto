"""Explicitly authorized, interface-scoped renewal of a stale SNNU session."""
from __future__ import annotations

import json
import math
import re
import threading
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from campus_core import KNOWN_PORTS
from campus_install import atomic_json

_LOCK = threading.Lock()
RESET_INTERVAL = 6 * 3600


def is_confirmed_degraded_auth(result):
    """Only reset after Portal auth is confirmed while public access still fails."""
    status = getattr(result, "status", None)
    return (getattr(status, "value", status) == "AUTHENTICATED_DEGRADED"
            and getattr(result, "auth_ok", None) is True
            and getattr(result, "network_ok", None) is False)


def has_confirmed_internet_failure(verification):
    """Require a reliable failed gate and at least two failed cross targets."""
    if (getattr(verification, "reliability", None) != "ok"
            or getattr(verification, "allows_recovery", None) is not False):
        return False
    gate = getattr(verification, "gate_result", None)
    cross = tuple(getattr(verification, "cross_results", ()) or ())
    return (getattr(gate, "ok", None) is False and len(cross) >= 2
            and sum(getattr(item, "ok", None) is False for item in cross) >= 2)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.frames = []
        self.owners = []
        self.rows = []
        self.row = None
        self.forms = []
        self.links = []
        self._form = None
        self._link = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "input" and (values.get("name") or values.get("id")) == "vloginid":
            self.owners.append(values.get("value") or "")
        if tag == "iframe":
            self.frames.append(values.get("src", ""))
        if tag == "form":
            self._form = {"action": values.get("action", ""),
                          "method": (values.get("method") or "get").lower(),
                          "inputs": {}, "text": []}
        if tag == "input" and self._form is not None and values.get("name"):
            self._form["inputs"][values["name"]] = values.get("value") or ""
            if values.get("value"):
                self._form["text"].append(values["value"])
        if tag == "a" and values.get("href"):
            self._link = {"href": values["href"], "text": []}
        if tag == "tr":
            self._finish_row()
            self.row = []

    def handle_endtag(self, tag):
        if tag in ("tr", "table", "tbody", "tfoot", "thead"):
            self._finish_row()
        if tag == "form" and self._form is not None:
            self.forms.append(self._form)
            self._form = None
        if tag == "a" and self._link is not None:
            self.links.append(self._link)
            self._link = None

    def _finish_row(self):
        if self.row is not None:
            self.rows.append(" ".join(self.row))
            self.row = None

    def handle_data(self, data):
        self.text.append(data)
        if self.row is not None:
            self.row.append(data)
        if self._form is not None:
            self._form["text"].append(data)
        if self._link is not None:
            self._link["text"].append(data)


_DISCONNECT_HINTS = ("logout", "offline", "disconnect", "logoff",
                     "断开", "注销", "下线", "退出登录")


def find_disconnect_target(body, base, identity_hints=()):
    """Locate the Portal disconnect form/link on the status page.

    The endpoint is discovered from the page the user would click, never
    guessed: only same-host /snnuportal/ targets whose action, href or
    visible text says disconnect/logout qualify.  Returns
    (method, url, data) or None.
    """
    if not body:
        return None
    page = _Page()
    page.feed(body)
    candidates = []
    for form in page.forms:
        candidates.append((form["method"], form["action"],
                           " ".join(form["text"]), form["inputs"]))
    for link in page.links:
        candidates.append(("get", link["href"], " ".join(link["text"]), {}))
    valid = []
    for method, target, text, data in candidates:
        haystack = (target + " " + text).casefold()
        if not any(hint in haystack for hint in _DISCONNECT_HINTS):
            continue
        url = urljoin(base + "/snnuportal/userstatus.jsp", target)
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname != "202.117.144.205"
                or parsed.port not in (None, 80) + KNOWN_PORTS
                or not parsed.path.startswith("/snnuportal/")
                or parsed.username is not None or parsed.password is not None):
            continue
        entry = ((method if method in ("get", "post") else "get"),
                 url, dict(data),
                 (target + " " + text + " " +
                  " ".join(str(v) for v in data.values())).casefold())
        if entry[:3] not in [item[:3] for item in valid]:
            valid.append(entry)
    if len(valid) == 1:
        return valid[0][:3]
    if len(valid) > 1:
        # 多个断开入口（可能逐设备）：只选唯一带本机 IP/MAC 标识的，
        # 无法唯一绑定已核验的本机会话时拒绝，绝不猜第一个误踢他人。
        hints = [str(h).casefold() for h in identity_hints if h]
        matched = [item for item in valid
                   if hints and any(h in item[3] for h in hints)]
        if len(matched) == 1:
            return matched[0][:3]
    return None


def _read(session, url):
    response = session.get(url, timeout=(3, 6), allow_redirects=False)
    try:
        from campus_reconnect import decode_body
        return decode_body(response) if response.status_code == 200 else None
    finally:
        response.close()


def _identity_matches(session, base, wifi, mac, account, log=lambda message: None, operator=None):
    from campus_reconnect import normalize_account, parse_status_page

    body = _read(session, base + "/snnuportal/userstatus.jsp")
    if not body:
        log("无线身份复核：未取得校园状态页")
        return False
    status = parse_status_page(body)
    if not account or not status.account or normalize_account(status.account) != normalize_account(account):
        log("无线身份复核：账号缺失或不一致")
        return False
    page = _Page()
    page.feed(body)
    if operator:
        suffixes = re.findall(r"(?<!\w)" + re.escape(normalize_account(account)) +
                              r"@([a-zA-Z0-9_-]+)", " ".join(page.text))
        if not suffixes or any(x.casefold() != operator.casefold() for x in suffixes):
            log("无线身份复核：运营商不一致")
            return False
    current = re.search(r"当前\s*IP\s*[:：]\s*([0-9.]+)", " ".join(page.text), re.I)
    if current is None or current.group(1) != wifi.source_ip:
        log("无线身份复核：当前 IP 缺失或不一致")
        return False
    expected_mac = re.sub(r"[^0-9a-f]", "", mac.lower())
    if len(expected_mac) != 12 or expected_mac in {"000000000000", "ffffffffffff"}:
        log("无线身份复核：本机硬件地址无效")
        return False
    pages = rows = devices = matching_ips = matches = 0
    for src in page.frames:
        url = urljoin(base + "/snnuportal/userstatus.jsp", src)
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname != "202.117.144.205"
                or parsed.port not in (None, 80)
                or parsed.path != "/zili/auth_my_state.php"
                or parsed.username is not None or parsed.password is not None):
            continue
        backend = _read(session, url)
        if not backend:
            continue
        pages += 1
        details = _Page()
        details.feed(backend)
        details._finish_row()
        expected = normalize_account(account)
        if operator:
            expected += "@" + operator
        if details.owners and (len(details.owners) != 1 or
                               (details.owners[0].casefold() != expected.casefold() if operator
                                else normalize_account(details.owners[0]) != expected)):
            log("无线身份复核：设备页账号不一致")
            return False
        for row in details.rows:
            rows += 1
            ips = re.findall(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])", row)
            macs = re.findall(
                r"(?<![0-9a-f:.-])(?:(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|"
                r"(?:[0-9a-f]{4}[.]){2}[0-9a-f]{4}|[0-9a-f]{12})(?![0-9a-f:.-])",
                row, re.I)
            if ips or macs:
                devices += 1
            if wifi.source_ip in ips:
                matching_ips += 1
                if ips == [wifi.source_ip] and len(macs) == 1 and (
                        re.sub(r"[:.-]", "", macs[0].lower()) == expected_mac):
                    matches += 1
    if pages > 1:
        log("无线身份复核：多份设备详情页，无法确认影响范围，不提交重认证")
        return False
    # 门控②（2026-12-27 三方裁决）：多设备本身不再放弃。L1=本机 IP 与
    # 完整 MAC 在同一行唯一匹配时放行（只动本机会话）；L2（MAC 脱敏/
    # 部分）/L3（仅 IP）先 dry-run 记录候选、不放行，待受控试验确认
    # 单条注销语义后再启用。失配/重复匹配一律不踢、转人工。
    if matches == matching_ips == pages == 1 and devices >= 1:
        if devices > 1:
            log("无线身份复核：多设备（%d 条）中唯一匹配本机 IP+MAC（L1），"
                "仅处理本机会话" % devices)
        return True
    if matching_ips == 1 and devices >= 1:
        log("无线身份复核：本机 IP 唯一但 MAC 未完整匹配（L2/L3 dry-run "
            "候选，设备 %d 条），不自动处理，需人工确认" % devices)
        return False
    if not pages:
        log("无线身份复核：未取得受信任的设备详情页")
    elif not rows:
        log("无线身份复核：设备详情页未解析出表格行")
    elif not matching_ips:
        log(f"无线身份复核：{rows} 行中未找到本机 IP")
    elif matching_ips > 1:
        log(f"无线身份复核：本机 IP 对应多条记录（{matching_ips} 行）")
    else:
        log("无线身份复核：设备行地址不唯一或 MAC 不匹配")
    return False


def reset_wireless_session(*, session, wifi, mac, account, journal, primary_ready,
                           relogin, enabled=False, cancelled=lambda: False,
                           clock=time.time, log=lambda message: None, expected_port=None,
                           operator=None, reset_interval=RESET_INTERVAL,
                           disconnect_first=False):
    """Return the relogin result, or None when renewal cannot be safely attempted.

    The caller owns the single recovery worker. A second thread is refused here.
    Reserve before the login attempt.  By default this never sends a logout
    request; ``disconnect_first`` (second tier, explicitly enabled by the
    user) disconnects the identity-verified stale session first, using the
    disconnect entry discovered on the status page, then relogs in.
    """
    if not enabled or cancelled() or not _LOCK.acquire(blocking=False):
        return None
    try:
        try:
            interval = float(RESET_INTERVAL if reset_interval is None else reset_interval)
            if not math.isfinite(interval):
                interval = float(RESET_INTERVAL)
            interval = max(0.0, interval)
        except (TypeError, ValueError):
            interval = float(RESET_INTERVAL)
        now = clock()
        if journal.exists():
            try:
                last = json.loads(journal.read_text(encoding="utf-8"))["last_attempt"]
                if type(last) not in (int, float) or not math.isfinite(last):
                    return None
            except (OSError, ValueError, KeyError, TypeError):
                log("无线会话恢复记录无法读取，保留现有会话")
                return None
            if now - last < interval:
                remaining = int(max(0, interval - (now - last)))
                log("无线旧会话重建处于冷却（%d 秒），还需 %d 秒" % (int(interval), remaining))
                return None
        adapter = session.get_adapter("http://202.117.144.205/")
        transport = getattr(adapter, "transport", None)
        if (session.trust_env or getattr(session, "proxies", {})
                or not getattr(transport, "interface_bound", False)
                or transport.if_index != wifi.if_index
                or transport.source_ip != wifi.source_ip):
            log("无线会话恢复：Portal 会话未绑定当前 Wi-Fi 接口，保留现有会话")
            return None
        from campus_reconnect import normalize_account, resolve_port, portal_base
        port, _ = resolve_port(session, None)
        if port not in KNOWN_PORTS or (expected_port is not None and port != expected_port):
            log("无线会话恢复：Portal 端口核对未通过，保留现有会话")
            return None
        base = portal_base(port)
        if not _identity_matches(session, base, wifi, mac, account, log, operator):
            log("无线 IP、MAC 或账号未能与校园记录核对，保留现有会话")
            return None
        if cancelled():
            return None
        if not primary_ready():
            log("无线会话恢复：第二轮验证未满足重建条件，保留现有会话")
            return None
        if cancelled():
            return None
        from campus_recovery_deadline import operation_timeout
        operation_timeout(1, reserve=15)
        record = {"last_attempt": now, "stage": "reserved", "if_index": wifi.if_index}
        atomic_json(journal, record)
        if disconnect_first:
            if cancelled():
                return None
            body = _read(session, base + "/snnuportal/userstatus.jsp")
            mac_plain = re.sub(r"[^0-9a-f]", "", str(mac).lower())
            mac_colon = ":".join(mac_plain[i:i + 2]
                                 for i in range(0, len(mac_plain), 2))
            target = find_disconnect_target(
                body, base,
                identity_hints=(wifi.source_ip, mac_plain, mac_colon))
            if target is None:
                log("无线会话第二档：状态页未找到可信的断开入口，"
                    "不猜测端点，保留现有会话并需人工处理")
                return None
            method, url, data = target
            log("无线公网未恢复，身份复核通过，第二档先断开假死会话再重新登录")
            try:
                if method == "post":
                    response = session.post(url, data=data, timeout=(3, 8),
                                            allow_redirects=False)
                else:
                    response = session.get(url, timeout=(3, 8),
                                           allow_redirects=False)
                try:
                    log("无线会话第二档：断开请求已提交（HTTP %d）"
                        % response.status_code)
                finally:
                    response.close()
            except Exception as exc:
                log("无线会话第二档：断开请求失败（%s），仍尝试重新登录"
                    % type(exc).__name__)
            atomic_json(journal, dict(record, stage="disconnected"))
            after = _read(session, base + "/snnuportal/userstatus.jsp")
            from campus_reconnect import parse_status_page
            status = parse_status_page(after or "")
            if normalize_account(getattr(status, "account", None)) == \
                    normalize_account(account):
                log("无线会话第二档：断开后状态页仍显示在线，继续重新登录")
            else:
                log("无线会话第二档：断开后状态页不再显示本账号在线")
            if cancelled():
                return None
        else:
            log("无线公网未恢复，身份复核通过，尝试无注销重认证")
        if cancelled():
            return None
        result = relogin()
        if getattr(result, "ok", False):
            atomic_json(journal, dict(record, stage="finished", restored=True))
        return result
    finally:
        _LOCK.release()


def finish_interrupted_login(journal, *, if_index):
    """Close a reservation after a later verified login on that wireless interface."""
    if not _LOCK.acquire(blocking=False):
        return False
    try:
        try:
            record = json.loads(journal.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if (not isinstance(record, dict) or record.get("stage") != "reserved"
                or record.get("if_index") != if_index):
            return False
        atomic_json(journal, dict(record, stage="finished", restored=True))
        return True
    finally:
        _LOCK.release()
