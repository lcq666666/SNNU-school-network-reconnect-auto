"""Disconnect-entry discovery variants for the v0.13.12 second tier.

The real Portal status-page markup is not yet confirmed on a live ghost
session, so discovery must accept the plausible shapes a status page
uses (form/link, Chinese/English labels, relative/absolute same-host
URLs) and reject everything that could kick the wrong session or leave
the Portal host.  These cases pin that contract down; when a real ghost
session log shows the actual markup, add it here first.
"""
import pytest

from campus_session_reset import find_disconnect_target

BASE = "http://202.117.144.205:8601"

HITS = [
    # (body, expected_method, expected_url_suffix)
    ('<form method="post" action="/snnuportal/logout">'
     '<input type="hidden" name="token" value="t">'
     '<input type="submit" value="断开连接"></form>',
     "post", "/snnuportal/logout"),
    ('<form action="logout.jsp"><input type="submit" value="断开"></form>',
     "get", "/snnuportal/logout.jsp"),
    ('<a href="/snnuportal/logout">注销</a>',
     "get", "/snnuportal/logout"),
    ('<a href="http://202.117.144.205:8602/snnuportal/offline">退出登录</a>',
     "get", ":8602/snnuportal/offline"),
    ('<a href="/snnuportal/useroffline.do">下线</a>',
     "get", "/snnuportal/useroffline.do"),
    ('<form method="post" action="/snnuportal/offline.do"></form>',
     "post", "/snnuportal/offline.do"),
    ('<a href="/snnuportal/LOGOUT">LOGOUT</a>',
     "get", "/snnuportal/LOGOUT"),
    ('<a href="/snnuportal/logout?from=status">断开</a>',
     "get", "/snnuportal/logout?from=status"),
    ('<form method="post" action="/snnuportal/disconnect">'
     '<button type="submit">断开连接</button></form>',
     "post", "/snnuportal/disconnect"),
    ('<a href="http://202.117.144.205/snnuportal/logoff">logoff</a>',
     "get", "/snnuportal/logoff"),
]

MISSES = [
    '<a href="http://evil.example.com/snnuportal/logout">断开</a>',
    '<a href="https://202.117.144.205:8601/snnuportal/logout">断开</a>',
    '<a href="http://202.117.144.205:9999/snnuportal/logout">断开</a>',
    '<a href="/other/logout">断开</a>',
    '<a href="http://user:pass@202.117.144.205:8601/snnuportal/logout">断开</a>',
    '<a href="javascript:logout()">断开</a>',
    '<a href="/snnuportal/userstatus.jsp">刷新</a>',
    '<form method="post" action="/snnuportal/login">'
     '<input type="submit" value="登录"></form>',
    '<p>如需断开连接请点击下方按钮</p>'
     '<a href="/snnuportal/userstatus.jsp">状态</a>',
    "",
    "<html><body>已在线</body></html>",
]


@pytest.mark.parametrize("body,method,suffix", HITS)
def test_disconnect_discovery_hits(body, method, suffix):
    found = find_disconnect_target(body, BASE)
    assert found is not None
    found_method, url, _data = found
    assert found_method == method
    assert url.endswith(suffix)


@pytest.mark.parametrize("body", MISSES)
def test_disconnect_discovery_misses(body):
    assert find_disconnect_target(body, BASE) is None


def test_disconnect_form_hidden_fields_carried():
    body = ('<form method="post" action="/snnuportal/logout">'
            '<input type="hidden" name="session" value="abc">'
            '<input type="submit" value="断开"></form>')
    method, url, data = find_disconnect_target(body, BASE)
    assert method == "post"
    assert data.get("session") == "abc"


def test_disconnect_unknown_method_falls_back_to_get():
    body = ('<form method="put" action="/snnuportal/logout">'
            '<input type="submit" value="断开"></form>')
    method, _url, _data = find_disconnect_target(body, BASE)
    assert method == "get"
