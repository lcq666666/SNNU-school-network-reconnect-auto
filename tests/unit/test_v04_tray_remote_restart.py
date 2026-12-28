# -*- coding: utf-8 -*-
"""V0.4-3 托盘侧接线：**确认真的连上后**无清退唤起 UU 远程（默认关闭）。

需求原文（2026-10-16 用户）：UU 远程在「断网 → 重连」后卡在「正在重新连接」而连不上
本机；希望确认网络真连上后把 UU 远程后台清退重启。

接线判据（方案 §3.3）：
- 触发点 = 已记录断网后的当前出口通过接口受限公网校验；
- **默认关闭**（``remote_restart_enabled=False``）：不主动调用即零副作用；
- 冷却 ≥ ``remote_restart_cooldown``（默认 300s），跨在线段仍然生效；
- 失败**如实提示**，不改动状态机、不触发重连/路由动作。

约束：零真实进程操作（假 ops）、零真实网络、零真实 sleep。
"""
from __future__ import annotations

import logging
import time
from types import SimpleNamespace

import campus_reconnect_tray as tray
from campus_reconnect import PathVerificationResult
from campus_recovery import UuRestartRequest
from campus_remote_app import RestartGuard
from tests.fakes import FakeRemoteAppOps

LOG = logging.getLogger("campus")


def wait_until(predicate, timeout=3.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _make_app(monkeypatch, online_series=None, **overrides):
    """构造托盘应用：外部副作用全部替换为假件（与 test_v04_tray_verify 同构）。"""
    replies = list(online_series or [True])
    state = {"i": 0}

    def fake_internet_ok(session, probes=None):
        index = min(state["i"], len(replies) - 1)
        state["i"] += 1
        return bool(replies[index]), "via"

    monkeypatch.setattr(tray, "load_config", lambda: dict(tray.DEFAULT_CONFIG))
    app = tray.TrayApp(LOG)
    app.config = dict(tray.DEFAULT_CONFIG)
    app.config.update(overrides)
    # V0.6.1：V0.4 测试不测 Clash 轴——双轴检查做真实代理探测，
    # 默认测试集零真实网络（AGENTS §2.4），且自愈会在 Windows 上真的
    # 改系统代理 / 拉 taskkill；轴本身由 test_v06_clash_health 覆盖。
    app.config["clash_heal_enabled"] = False
    # V0.6.1：关掉后台三轴采集——它在独立线程里调 internet_ok，
    # 会偷吃本测试 online_series 的条目（V0.5 引入的竞态：采集线程
    # 恰好吃掉 False 那一条，在线段就不断，第二次校验永远不触发；
    # Windows CI 上这正是第 4–6 项时过时不过的原因之一）。
    # 采集返回 None 即快照不可信（fail-closed），只影响显示，不影响
    # 本测试要验证的校验/重启逻辑；三轴本身由 test_v03_p75_1_* 覆盖。
    app._snapshot_collector = lambda: None
    app.icon = None
    app.root = None
    monkeypatch.setattr(tray, "wifi_state", lambda: ("SNNU", "已连接"))
    monkeypatch.setattr(tray, "internet_ok", fake_internet_ok)
    monkeypatch.setattr(app, "notify", lambda *a, **k: None)
    return app


def _attach_fake_restart(app, monkeypatch, **ops_kwargs):
    """装上假 UU 清退能力 + 记录 ``verify_internet`` 是否通过。"""
    app.session = object()
    ops = _fake_ops(**ops_kwargs)
    monkeypatch.setattr("campus_uu_watch.evidence", lambda: ({100, 200}, 0, 1, 0, 2))
    app._remote_app_ops = ops
    monkeypatch.setattr(tray, "verify_internet", lambda session: (True, "ok"))
    # 默认测试集零真实 sleep：确认轮询的休眠换成空操作（AGENTS §2.4）。
    import campus_remote_app as cra

    monkeypatch.setattr(cra, "_SLEEP", lambda seconds: None)
    app._wake_policy().monitor = None
    return ops


def _fake_ops(**kwargs):
    return FakeRemoteAppOps(
        processes=[{"pid": 100, "process_name": "GameViewer"},
                   {"pid": 200, "process_name": "GameViewerLauncher"},
                   {"pid": 300, "process_name": "GameViewerServer"}],
        service={"name": "GameViewerService", "status": "Running",
                 "start_type": "Automatic"},
        run_entries=[{"name": "GameViewer",
                      "command": r'"C:\_study\GameViewer\GameViewer.exe" --auto-run'}],
        **kwargs)


def _wait_restart_done(app):
    def done():
        busy = getattr(app, "_uu_recovery_busy", None)
        return busy is None or not busy.is_set()

    return wait_until(done)


def _start_verified_recovery(app, epoch=1):
    app.dual_path = SimpleNamespace(
        status=lambda: SimpleNamespace(network_epoch=epoch, active_path="wifi"),
        build_recheck=lambda role: lambda: True,
        note_uu_outcome=lambda *args, **kwargs: None,
    )
    app._v06_had_outage = True
    app._v06_uu_was_running = True
    request = UuRestartRequest(epoch, "wifi", "confirmed recovery", 1)
    follow = SimpleNamespace(uu_request=request, schedules_uu_restart=True)
    app._uu_recovery_after_verification(follow, PathVerificationResult(True, role="wifi"))


# --------------------------------------------------------------------------- #
# 默认关闭（fail-closed）
# --------------------------------------------------------------------------- #
def test_v04_default_config_has_restart_enabled_and_300s_cooldown():
    """配置默认：**开启**（v0.13.25 用户批准）+ 冷却 300s。"""
    assert tray.DEFAULT_CONFIG["remote_restart_enabled"] is True
    assert tray.DEFAULT_CONFIG["remote_restart_cooldown"] == 300


def test_v04_restart_not_triggered_when_disabled(monkeypatch):
    """显式关闭时：即使校验通过，也**不得**触碰任何 UU 进程。"""
    app = _make_app(monkeypatch, remote_restart_enabled=False)
    ops = _attach_fake_restart(app, monkeypatch)

    app._probe_tick(0.0)
    time.sleep(0.1)

    assert ops.killed == [], "默认关闭却在清退进程"
    assert ops.launched == []


# --------------------------------------------------------------------------- #
# 触发点 = 校验通过
# --------------------------------------------------------------------------- #
def test_restart_requires_an_outage_and_a_verified_recovery(monkeypatch):
    """启动校验只确认在线；真实掉线恢复后才允许一次 UU 重启。"""
    app = _make_app(monkeypatch, remote_restart_enabled=True)
    ops = _attach_fake_restart(app, monkeypatch)

    app._probe_tick(0.0)
    assert wait_until(lambda: not app._verify_busy.is_set())
    assert ops.killed == []
    _start_verified_recovery(app)

    assert wait_until(lambda: ops.launched), "校验通过后未触发 UU 远程重启"
    assert _wait_restart_done(app)
    assert ops.killed == []
    assert ops.launched == [r'"C:\_study\GameViewer\GameViewer.exe" --auto-run']


def test_v04_restart_not_triggered_when_verify_fails(monkeypatch):
    """校验**未通过**（疑似假死/没真连上）⇒ 不得重启 UU（否则白清一次）。"""
    app = _make_app(monkeypatch, remote_restart_enabled=True)
    ops = FakeRemoteAppOps(processes=[{"pid": 100, "process_name": "GameViewer"}],
                           run_entries=[{"name": "GameViewer", "command": "x.exe"}])
    monkeypatch.setattr("campus_uu_watch.evidence", lambda: ({100, 200}, 0, 1, 0, 2))
    app._remote_app_ops = ops
    app.session = object()
    monkeypatch.setattr(tray, "verify_internet",
                        lambda session: (False, "闸门 www.baidu.com(timeout)"))
    # V0.7.1 阶段 D：失败分支先经 IP 通道复核；打桩为不可达以保持旧
    # 「疑似假死」分支语义（离线测试不依赖真实探测）。
    monkeypatch.setattr(tray, "ip_channel_ok", lambda **kwargs: False)

    app._probe_tick(0.0)
    time.sleep(0.1)

    assert ops.killed == [], "校验未通过却清退了 UU 进程"


def test_v04_restart_cooldown_spans_online_segments(monkeypatch):
    """冷却跨在线段生效：掉线再连上（冷却期内）不得二次清退。"""
    app = _make_app(monkeypatch, remote_restart_enabled=True,
                    online_series=[True, False, True])
    ops = _attach_fake_restart(app, monkeypatch)
    clock = {"t": 1000.0}
    app._remote_restart_guard = RestartGuard(cooldown=300.0,
                                             clock=lambda: clock["t"])

    _start_verified_recovery(app)
    assert wait_until(lambda: ops.launched) and _wait_restart_done(app)
    clock["t"] += 20.0
    _start_verified_recovery(app, epoch=2)
    time.sleep(0.15)

    assert len(ops.launched) == 1, "冷却期内重复清退：%d 次" % len(ops.launched)


# --------------------------------------------------------------------------- #
# 失败/异常不得影响主流程
# --------------------------------------------------------------------------- #
def test_v04_restart_failure_notifies_and_keeps_state(monkeypatch):
    """清退/重启失败 ⇒ 气泡如实提示 + 只记日志；不改状态机、不触发重连。"""
    app = _make_app(monkeypatch, remote_restart_enabled=True)
    notices = []
    monkeypatch.setattr(app, "notify", lambda *a, **k: notices.append(a))
    ops = _attach_fake_restart(app, monkeypatch, launch_results=False)

    app.state["mode"] = "online"
    _start_verified_recovery(app)
    assert wait_until(lambda: notices), "重启失败未提示用户"
    assert app.state["mode"] == "online", "UU 重启失败不应改变在线状态"
    assert ops.killed == []


def test_v04_restart_exception_is_swallowed(monkeypatch):
    """清退能力自身异常不得炸掉校验/监测线程。"""
    app = _make_app(monkeypatch, remote_restart_enabled=True)
    app.session = object()
    app._remote_app_ops = _fake_ops(probe_error=OSError("wmi down"))
    monkeypatch.setattr(tray, "verify_internet", lambda session: (True, "ok"))

    app.state["mode"] = "online"
    _start_verified_recovery(app)

    assert app.state["mode"] == "online"
    assert _wait_restart_done(app), "重启线程未正常收尾"


# --------------------------------------------------------------------------- #
# 配置读写与开关
# --------------------------------------------------------------------------- #
def test_v04_restart_keys_are_known_config_keys():
    """新键须登记进 ``campus_core`` 已知键，否则每次读配置都报"未知键"告警。"""
    import json as _json

    from campus_core import load_config_text

    result = load_config_text(_json.dumps(
        {"remote_restart_enabled": True, "remote_restart_cooldown": 600}))

    assert result.unknown_keys == (), "新键被当成未知键隔离：%r" % (result.unknown_keys,)


def test_v04_read_restart_keys_defaults_and_clamps():
    """非法值回退默认（开启，v0.13.25）；冷却限幅 60..3600s。显式关闭被尊重。"""
    assert tray._read_remote_app_keys("{}") == {
        "remote_restart_enabled": True, "remote_restart_cooldown": 300}
    assert tray._read_remote_app_keys("not json")["remote_restart_enabled"] is True
    assert tray._read_remote_app_keys(
        '{"remote_restart_enabled": false}')["remote_restart_enabled"] is False
    assert tray._read_remote_app_keys('{"remote_restart_cooldown": 5}')[
        "remote_restart_cooldown"] == 60
    assert tray._read_remote_app_keys('{"remote_restart_cooldown": 99999}')[
        "remote_restart_cooldown"] == 3600
    assert tray._read_remote_app_keys('{"remote_restart_enabled": "yes"}')[
        "remote_restart_enabled"] is True


def test_v04_toggle_restart_flag_persists(monkeypatch):
    """菜单开关：写入配置并保存；默认从 False 切到 True。"""
    app = _make_app(monkeypatch)
    saved = {}
    monkeypatch.setattr(tray, "save_config",
                        lambda cfg: saved.update(cfg) or True)

    value = app.apply_remote_restart(True)

    assert value is True
    assert app.config["remote_restart_enabled"] is True
    assert saved.get("remote_restart_enabled") is True
