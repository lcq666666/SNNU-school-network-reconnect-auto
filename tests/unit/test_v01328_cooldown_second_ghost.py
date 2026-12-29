"""v0.13.28 二次假死回放：间隔25分钟，第一档冷却中升第二档。"""
import json
from types import SimpleNamespace as NS
import campus_session_reset as sreset
from campus_core import RepairResult

def _run(monkeypatch, tmp_path, now, relogin, interval=3600):
    wifi = NS(if_index=6, source_ip="10.1.2.3", interface="WLAN")
    transport = NS(interface_bound=True, if_index=6, source_ip="10.1.2.3")
    session = NS(trust_env=False, proxies={}, get_adapter=lambda u: NS(transport=transport))
    monkeypatch.setattr("campus_reconnect.resolve_port", lambda s,p:(8601,"ok"))
    monkeypatch.setattr(sreset,"_identity_matches",lambda *a,**k:True)
    return sreset.reset_wireless_session(session=session,wifi=wifi,mac="10:11:12:13:14:15",
        account="u",journal=tmp_path/"wireless-session-reset.json",
        primary_ready=lambda:True,relogin=relogin,enabled=True,
        clock=lambda:now["t"],reset_interval=interval)

def test_not_restored_short_backoff_and_cooldown_error(monkeypatch,tmp_path):
    now={"t":1000.0}
    def relogin():
        return NS(ok=False,repair=RepairResult(network_ok=False,auth_ok=True,no_login_sent=False))
    first=_run(monkeypatch,tmp_path,now,relogin)
    assert first.repair.auth_ok is True
    data=json.loads((tmp_path/"wireless-session-reset.json").read_text(encoding="utf-8"))
    assert data["stage"]=="not_restored" and data["next_retry_at"]==1300.0
    now["t"]+=25*60  # 二次假死间隔25分钟：短退避已过，可重试
    second=_run(monkeypatch,tmp_path,now,lambda:NS(ok=True,repair=RepairResult(network_ok=True,auth_ok=True)))
    assert second.ok is True

def test_cooldown_blocked_has_own_error_code(monkeypatch,tmp_path):
    now={"t":1000.0}
    _run(monkeypatch,tmp_path,now,lambda:NS(ok=False,repair=RepairResult(network_ok=False,auth_ok=True,no_login_sent=False)))
    now["t"]+=60
    blocked=_run(monkeypatch,tmp_path,now,lambda:NS(ok=True))
    assert blocked.error=="E_SESSION_RESET_COOLDOWN" and blocked.no_login_sent is True

def test_config_migration_clamps_to_300():
    import pathlib
    root=pathlib.Path(__file__).resolve().parents[2]
    tray=(root/"campus_reconnect_tray.py").read_text(encoding="utf-8")
    hot=(root/"campus_hot_standby.py").read_text(encoding="utf-8")
    res=(root/"campus_resilience.py").read_text(encoding="utf-8")
    assert '"standby_session_reset_cooldown", 300, 60, 300' in tray
    assert "max(60, min(300, int(value)))" in hot
    assert "E_SESSION_RESET_COOLDOWN" in res and "升级第二档断开重登" in res
