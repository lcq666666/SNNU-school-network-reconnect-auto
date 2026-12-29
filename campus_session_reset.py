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
#: POST 未发出（guard 挡回/取消/无断开入口）时的分级短退避（秒）：
#: 第一档无注销重认证是低风险动作，未发出绝不能吃满 6 小时冷却
#: （2026-12-28 12:04），但也不能零间隔重试刷 Portal。
NOT_SENT_BACKOFF = (60.0, 180.0, 300.0, 900.0)
#: v0.13.28: 第一档认证成功但公网未恢复不吃满冷却，短退避后可升第二档/重试。
NOT_RESTORED_BACKOFF = 300.0
E_SESSION_RESET_COOLDOWN = "E_SESSION_RESET_COOLDOWN"


def _is_collect_not_ready(result):
    """relogin 结果是否因采集未就绪中止（POST 未发出，不消耗冷却）。"""
    if result is None:
        return False
    if getattr(result, "error", None) == "E_COLLECT_NOT_READY":
        return True
    repair = getattr(result, "repair", None)
    for item in (result, repair):
        if item is None:
            continue
        if str(getattr(item, "error_code", "") or "") == "E_COLLECT_NOT_READY":
            return bool(getattr(item, "no_login_sent", True))
    return False


def _post_not_sent(result):
    """relagin 结果是否**证明**登录 POST 未发出。"""
    if result is None:
        return False
    if getattr(result, "error", None) == "E_POST_GUARD_BLOCKED":
        return True
    repair = getattr(result, "repair", None)
    for item in (result, repair):
        if item is None:
            continue
        if str(getattr(item, "error_code", "") or "") == "E_POST_GUARD_BLOCKED":
            return bool(getattr(item, "no_login_sent", True))
    return False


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
    hints = [str(h).casefold() for h in identity_hints if h]
    if not hints:
        # 无身份提示时保持旧语义（生产调用方始终传本机 IP/MAC）：
        # 单一入口可用，多个入口无法绑定则拒绝。
        return valid[0][:3] if len(valid) == 1 else None
    # R02：身份绑定必须精确匹配，不能子串匹配——10.0.0.2 是
    # 10.0.0.20 的子串，子串命中会把他人入口误认成本机。入口显式
    # 携带异机 IP/MAC 时即使只有一个也拒绝；无标识的通用入口
    # （状态页本机会话注销）仍可用。Portal 主机地址不算设备标识。
    from urllib.parse import unquote
    hint_ips = {h for h in hints
                if re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", h)}
    hint_macs = {re.sub(r"[^0-9a-f]", "", h) for h in hints
                 if h not in hint_ips
                 and len(re.sub(r"[^0-9a-f]", "", h)) == 12
                 and re.fullmatch(r"[0-9a-f:.\-]+", h)}
    eligible = []
    matched = []
    for item in valid:
        text = unquote(item[3])
        ips = set(re.findall(
            r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])", text))
        ips.discard("202.117.144.205")
        macs = {re.sub(r"[:.\-]", "", found)
                for found in re.findall(
                    r"(?<![0-9a-f])(?:(?:[0-9a-f]{2}[:.\-]){5}[0-9a-f]{2}"
                    r"|(?:[0-9a-f]{4}\.){2}[0-9a-f]{4})(?![0-9a-f])", text)}
        plain_macs = set(re.findall(
            r"(?<![0-9a-f])[0-9a-f]{12}(?![0-9a-f])", text))
        if (ips - hint_ips) or (macs - hint_macs):
            continue
        eligible.append(item)
        if (ips & hint_ips) or (macs & hint_macs) \
                or (plain_macs & hint_macs):
            matched.append(item)
    if len(eligible) == 1:
        return eligible[0][:3]
    if len(matched) == 1:
        # 多个断开入口（可能逐设备）：只选唯一带本机 IP/MAC 标识的，
        # 无法唯一绑定已核验的本机会话时拒绝，绝不猜第一个误踢他人。
        return matched[0][:3]
    return None


def _read(session, url, timeout=(3, 6)):
    response = session.get(url, timeout=timeout, allow_redirects=False)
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
                           disconnect_first=False, preflight=None):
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
        previous = {}
        if journal.exists():
            try:
                previous = json.loads(journal.read_text(encoding="utf-8"))
                last = previous["last_attempt"]
                if type(last) not in (int, float) or not math.isfinite(last):
                    return None
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                log("无线会话恢复记录无法读取，保留现有会话")
                return None
            if previous.get("stage") in ("not_sent", "not_restored"):
                # POST 未发出只吃分级短退避，不吃满 reset_interval。
                retry_at = previous.get("next_retry_at")
                if type(retry_at) in (int, float) and math.isfinite(retry_at):
                    remaining = retry_at - now
                else:
                    remaining = interval - (now - last)
                if remaining > 0:
                    log("无线旧会话重建短退避中（stage=%s，第 %s 次），"
                        "还需 %d 秒" % (previous.get("stage"),
                                        previous.get("blocked_count", "?"),
                                        int(remaining)))
                    from types import SimpleNamespace
                    return SimpleNamespace(
                        ok=False, error=E_SESSION_RESET_COOLDOWN,
                        detail="旧会话重建短退避中（stage=%s），还需 %d 秒"
                               % (previous.get("stage"), int(remaining)),
                        no_login_sent=True, repair=None,
                        cooldown_remaining=float(remaining))
            elif now - last < interval:
                remaining = int(max(0, interval - (now - last)))
                log("无线旧会话重建处于冷却（%d 秒），还需 %d 秒" % (int(interval), remaining))
                from types import SimpleNamespace
                return SimpleNamespace(
                    ok=False, error=E_SESSION_RESET_COOLDOWN,
                    detail="旧会话重建处于冷却（%d 秒），还需 %d 秒"
                           % (int(interval), remaining),
                    no_login_sent=True, repair=None,
                    cooldown_remaining=float(remaining))

        def mark_not_sent(reason):
            """回滚 journal：未发出只记分级短退避，保留报警日志。

            ``last_attempt`` 同步回拨，使旧版本读者按原冷却公式
            得到的也是短退避而非 6 小时。
            """
            count = previous.get("blocked_count") \
                if previous.get("stage") == "not_sent" else 0
            count = (count if type(count) is int and count >= 0 else 0) + 1
            backoff = NOT_SENT_BACKOFF[min(count - 1,
                                           len(NOT_SENT_BACKOFF) - 1)]
            if interval > 0:
                backoff = min(backoff, interval)
            atomic_json(journal, {
                "last_attempt": now - interval + backoff,
                "stage": "not_sent", "if_index": wifi.if_index,
                "blocked_count": count, "blocked_at": now,
                "next_retry_at": now + backoff, "reason": str(reason)})
            log("无线会话恢复：POST 未发出（%s），不消耗 %d 秒冷却，"
                "分级短退避 %d 秒后可重试（第 %d 次）"
                % (reason, int(interval), int(backoff), count))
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
        if preflight is not None:
            try:
                preflight_ok = bool(preflight())
            except Exception as exc:  # noqa: BLE001
                log("无线会话恢复：POST 前安全复核异常（%s），未发出" % type(exc).__name__)
                return None
            if not preflight_ok:
                log("无线会话恢复：POST 前安全复核未通过，未发出，不消耗冷却")
                return None
        from campus_recovery_deadline import operation_timeout, seconds_left
        operation_timeout(1, reserve=55 if disconnect_first else 40)
        if disconnect_first and not _identity_matches(
                session, base, wifi, mac, account, log, operator):
            log("无线会话第二档：断开前身份复核未通过，保留现有会话")
            return None
        if cancelled():
            return None
        operation_timeout(1, reserve=50 if disconnect_first else 40)
        record = {"last_attempt": now, "stage": "reserved", "if_index": wifi.if_index}
        atomic_json(journal, record)
        disconnect_sent = False
        if disconnect_first:
            if cancelled():
                mark_not_sent("第二档断开前取消")
                return None
            body = _read(session, base + "/snnuportal/userstatus.jsp",
                         timeout=(3, operation_timeout(6, reserve=15)))
            mac_plain = re.sub(r"[^0-9a-f]", "", str(mac).lower())
            mac_colon = ":".join(mac_plain[i:i + 2]
                                 for i in range(0, len(mac_plain), 2))
            target = find_disconnect_target(
                body, base,
                identity_hints=(wifi.source_ip, mac_plain, mac_colon))
            if target is None:
                log("无线会话第二档：状态页未找到可信的断开入口，"
                    "不猜测端点，保留现有会话并需人工处理")
                mark_not_sent("未找到可信断开入口")
                return None
            method, url, data = target
            # 入口已确认、即将真正断开时才写冷却预留：此前中止
            # （无入口/身份变化/时间不足）不消耗断开冷却。
            atomic_json(journal, record)
            log("无线公网未恢复，身份复核通过，第二档先断开假死会话再重新登录")
            disconnect_sent = True
            try:
                # 断开请求本身不得吃掉重登预留（R06）。
                disconnect_timeout = (3, operation_timeout(8, reserve=12))
                if method == "post":
                    response = session.post(url, data=data,
                                            timeout=disconnect_timeout,
                                            allow_redirects=False)
                else:
                    response = session.get(url, timeout=disconnect_timeout,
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
            remaining = seconds_left()
            if remaining is not None and remaining < 12:
                # 复核只是诊断，时间紧时跳过，把余量留给重登（R06）。
                log("无线会话第二档：剩余时间紧，跳过断开后状态复核，直接重新登录")
            else:
                after = _read(session, base + "/snnuportal/userstatus.jsp",
                              timeout=(3, operation_timeout(6, reserve=10)))
                from campus_reconnect import parse_status_page
                status = parse_status_page(after or "")
                if normalize_account(getattr(status, "account", None)) == \
                        normalize_account(account):
                    log("无线会话第二档：断开后状态页仍显示在线，继续重新登录")
                else:
                    log("无线会话第二档：断开后状态页不再显示本账号在线")
            if cancelled():
                # 断开请求已发出：保留 reserved 冷却，不回滚。
                return None
        else:
            atomic_json(journal, record)
            log("无线公网未恢复，身份复核通过，尝试无注销重认证")
        if cancelled():
            if not disconnect_sent:
                mark_not_sent("重新登录前取消")
            return None
        def mark_collect_not_ready(reason):
            """回滚 reserved 预留：采集未就绪未发 POST，不消耗冷却也不加退避。"""
            if previous:
                atomic_json(journal, previous)
            else:
                atomic_json(journal, {
                    "last_attempt": now - interval,
                    "stage": "not_sent", "if_index": wifi.if_index,
                    "blocked_count": 0, "blocked_at": now,
                    "next_retry_at": now, "reason": str(reason)})
            log("无线会话恢复：POST 未发出（采集未就绪：%s），不消耗 %d 秒冷却，"
                "等待采集就绪后短退避重试" % (reason, int(interval)))

        try:
            result = relogin()
        except Exception as exc:
            if (type(exc).__name__ == "PortalPostGuardBlocked"
                    and not disconnect_sent):
                guard_reason = getattr(exc, "guard_reason", "") or "原因未记录"
                if guard_reason.startswith("采集未就绪"):
                    mark_collect_not_ready(guard_reason)
                else:
                    mark_not_sent("安全复核挡回：%s" % guard_reason)
            raise
        if _is_collect_not_ready(result) and not disconnect_sent:
            detail = getattr(result, "detail", "") or "采集未就绪"
            mark_collect_not_ready(detail)
        elif _post_not_sent(result) and not disconnect_sent:
            detail = getattr(result, "detail", "") or "安全复核挡回"
            mark_not_sent(detail)
        elif getattr(result, "ok", False):
            atomic_json(journal, dict(record, stage="finished", restored=True))
        else:
            repair = getattr(result, "repair", None)
            auth_ok = getattr(repair, "auth_ok", getattr(result, "auth_ok", None))
            network_ok = getattr(repair, "network_ok",
                                 getattr(result, "network_ok", None))
            if auth_ok is True and network_ok is not True and not disconnect_sent:
                # v0.13.28 二次假死死锁：认证成功公网未恢复只短退避，
                # 不吃满 interval；新 epoch 假死可升第二档（独立 journal）。
                backoff = min(NOT_RESTORED_BACKOFF, interval) if interval > 0 else NOT_RESTORED_BACKOFF
                atomic_json(journal, {
                    "last_attempt": now - interval + backoff,
                    "stage": "not_restored", "if_index": wifi.if_index,
                    "blocked_count": 0, "blocked_at": now,
                    "next_retry_at": now + backoff,
                    "reason": "认证确认但公网未恢复"})
                log("无线会话恢复：认证确认但公网未恢复，stage=not_restored，"
                    "短退避 %d 秒（不吃满 %d 秒冷却）" % (int(backoff), int(interval)))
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
