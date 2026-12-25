"""Second-tier ghost-session recovery (v0.13.12).

2026-12-25 15:10 on the second laptop the Portal showed the account
online while public access was dead; only a manual disconnect + captcha
relogin cleared it.  After the first-tier no-logout renewal fails and
two more degraded rounds confirm the ghost session, the controller must
run exactly one identity-checked disconnect + relogin per outage, then
back off long and ask for a human instead of kicking repeatedly.
"""
from types import SimpleNamespace as NS

import campus_reconnect
import campus_session_reset as reset_mod
from campus_core import PortalStatus, RepairResult
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy
from campus_session_reset import find_disconnect_target, reset_wireless_session

BASE = "http://202.117.144.205:8601"


def degraded(no_login=True):
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=no_login, status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过")


def healthy():
    return RepairResult(network_ok=True, auth_ok=True, detail="公网恢复")


def make_controller(tmp_path, *, recheck_result=None, disconnect_result=None,
                    disconnect_enabled=True, with_disconnect=True):
    calls = {"repair": 0, "recheck": 0, "disconnect": 0}
    logs, now = [], [1000.0]
    results = [degraded()]

    def repair():
        calls["repair"] += 1
        return results[0]

    def recheck():
        calls["recheck"] += 1
        return recheck_result

    def disconnect():
        calls["disconnect"] += 1
        return disconnect_result

    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda v: None,
        repair=repair, reboot_ready=lambda: False, reboot=lambda: None,
        cancel_reboot=lambda: None, recheck_degraded=recheck,
        disconnect_relogin=disconnect if with_disconnect else None)
    policy = RecoveryPolicy(
        manage_system_proxy=False, repair_retry_delay=180.0,
        degraded_disconnect_enabled=disconnect_enabled)
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append, policy=policy)
    return controller, calls, logs, now, results


def drive_to_tier1(controller, now):
    controller._repair(now[0])          # degraded round 1
    now[0] += 31
    controller._repair(now[0])          # round 2 -> tier 1 escalation


def test_tier1_success_never_disconnects(tmp_path):
    controller, calls, logs, now, results = make_controller(
        tmp_path, recheck_result=healthy(), disconnect_result=healthy())
    drive_to_tier1(controller, now)
    assert calls["recheck"] == 1 and calls["disconnect"] == 0
    assert controller._degraded_rounds == 0  # cleared on recovery


def test_tier2_fires_after_two_more_degraded_rounds(tmp_path):
    controller, calls, logs, now, results = make_controller(
        tmp_path, recheck_result=degraded(), disconnect_result=degraded(False))
    drive_to_tier1(controller, now)
    # Tier 1 failed but tier 2 is pending: short 30 s confirmation cadence,
    # not the 300 s backoff.
    assert controller.state["next_action"] == now[0] + 30.0
    now[0] += 31
    controller._repair(now[0])          # post round 1
    assert calls["disconnect"] == 0
    assert controller.state["next_action"] == now[0] + 30.0
    now[0] += 31
    controller._repair(now[0])          # post round 2 -> tier 2
    assert calls["disconnect"] == 1
    assert any("第二档" in line and "断开" in line for line in logs)
    # Still dead after tier 2: long backoff + human alarm.
    assert controller.state["next_action"] == now[0] + 900.0
    assert any("需人工处理" in line for line in logs)


def test_tier2_only_once_per_outage(tmp_path):
    controller, calls, logs, now, results = make_controller(
        tmp_path, recheck_result=degraded(), disconnect_result=degraded(False))
    drive_to_tier1(controller, now)
    for _ in range(4):
        now[0] += 901
        controller._repair(now[0])
    assert calls["disconnect"] == 1


def test_tier2_disabled_keeps_v01311_backoff(tmp_path):
    controller, calls, logs, now, results = make_controller(
        tmp_path, recheck_result=degraded(), disconnect_result=healthy(),
        disconnect_enabled=False)
    drive_to_tier1(controller, now)
    assert controller.state["next_action"] == now[0] + 300.0
    now[0] += 301
    controller._repair(now[0])
    assert calls["disconnect"] == 0


def test_recovery_after_tier1_clears_counters(tmp_path):
    controller, calls, logs, now, results = make_controller(
        tmp_path, recheck_result=degraded(), disconnect_result=healthy())
    drive_to_tier1(controller, now)
    results[0] = healthy()
    now[0] += 31
    assert controller._repair(now[0]) is True
    assert controller._degraded_post_rounds == 0
    assert controller._disconnect_done is False
    assert calls["disconnect"] == 0


def test_find_disconnect_target_form_and_link():
    body = ('<form action="/snnuportal/logout" method="post">'
            '<input type="hidden" name="token" value="x">'
            '<input type="submit" value="断开连接"></form>')
    method, url, data = find_disconnect_target(body, BASE)
    assert method == "post" and url == BASE + "/snnuportal/logout"
    assert data == {"token": "x"}
    body = '<a href="/snnuportal/offline.jsp">注销</a>'
    method, url, data = find_disconnect_target(body, BASE)
    assert method == "get" and url.endswith("/snnuportal/offline.jsp")


def test_find_disconnect_target_rejects_foreign_and_missing():
    assert find_disconnect_target(
        '<a href="http://evil.example.com/logout">断开</a>', BASE) is None
    assert find_disconnect_target(
        '<a href="/snnuportal/userstatus.jsp">刷新</a>', BASE) is None
    assert find_disconnect_target("", BASE) is None


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text
        self.encoding = "utf-8"
        self.headers = {}
        self.content = text.encode("utf-8")
        self.raw = None

    def close(self):
        pass


class FakeSession:
    trust_env = False
    proxies = {}

    def __init__(self, status_body):
        self.calls = []
        self.status_body = status_body
        self.disconnected = False

    def get_adapter(self, url):
        transport = NS(interface_bound=True, if_index=7,
                       source_ip="10.0.0.5")
        return NS(transport=transport)

    def get(self, url, **kwargs):
        self.calls.append(("GET", url))
        if "logout" in url:
            self.disconnected = True
            return FakeResponse(302)
        if self.disconnected:
            return FakeResponse(200, "<html>login 验证码</html>")
        return FakeResponse(200, self.status_body)

    def post(self, url, data=None, **kwargs):
        self.calls.append(("POST", url))
        self.disconnected = True
        return FakeResponse(302)


STATUS_BODY = (
    "当前登录账号：20210001 当前 IP：10.0.0.5 "
    '<form action="/snnuportal/logout" method="post">'
    '<input type="submit" value="断开连接"></form>')


def run_reset(tmp_path, monkeypatch, *, identity=True, body=STATUS_BODY):
    monkeypatch.setattr(reset_mod, "_identity_matches",
                        lambda *a, **k: identity)
    monkeypatch.setattr(campus_reconnect, "resolve_port",
                        lambda session, expected: (8601, None))
    session = FakeSession(body)
    relogins = []
    logs = []
    result = reset_wireless_session(
        session=session, wifi=NS(if_index=7, source_ip="10.0.0.5"),
        mac="aa:bb:cc:dd:ee:ff", account="20210001",
        journal=tmp_path / "disconnect.json",
        primary_ready=lambda: True,
        relogin=lambda: relogins.append(1) or NS(ok=True),
        enabled=True, log=logs.append, disconnect_first=True)
    return result, session, relogins, logs


def test_disconnect_then_relogin(tmp_path, monkeypatch):
    result, session, relogins, logs = run_reset(tmp_path, monkeypatch)
    assert result is not None and relogins == [1]
    assert ("POST", BASE + "/snnuportal/logout") in session.calls
    assert any("第二档" in line and "断开" in line for line in logs)


def test_identity_mismatch_never_disconnects(tmp_path, monkeypatch):
    result, session, relogins, logs = run_reset(
        tmp_path, monkeypatch, identity=False)
    assert result is None and relogins == []
    assert not any("logout" in url for _m, url in session.calls)


def test_missing_disconnect_entry_aborts_without_relogin(tmp_path, monkeypatch):
    result, session, relogins, logs = run_reset(
        tmp_path, monkeypatch, body="当前登录账号：20210001 当前 IP：10.0.0.5")
    assert result is None and relogins == []
    assert any("未找到可信的断开入口" in line for line in logs)
