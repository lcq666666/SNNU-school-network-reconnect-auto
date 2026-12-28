# -*- coding: utf-8 -*-
"""恢复成功后 UU 健康检查：总外连 0 → 重启 GameViewerService → 验证恢复。

硬验收（离线模拟）：笔记本本地自包含触发，不依赖远程；模拟
「恢复成功 + UU 连接 0」应自动重启并验证；默认开启、30 分钟限频；
失败报警并留日志。全部假件：零真实进程 / 服务 / 网络 / sleep。
"""
from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

import campus_reconnect_tray as tray
import campus_uu_watch as watch


class _Log:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, args):
        self.records.append((level, msg % args if args else msg))

    def info(self, msg, *args):
        self._add("info", msg, args)

    def warning(self, msg, *args):
        self._add("warning", msg, args)

    def error(self, msg, *args):
        self._add("error", msg, args)

    def text(self):
        return "\n".join(text for _level, text in self.records)


def _app(config=None):
    notices = []
    app = SimpleNamespace(
        log=_Log(), notify=lambda *a: notices.append(a),
        get_config=lambda: dict(config or {}), _cancelled=lambda: False)
    app.notices = notices
    return app


def _policy(now, samples, restart_result=(True, "已重启"), **kwargs):
    """samples: evidence 返回值序列（耗尽后重复最后一项）或异常实例。"""
    state = {"i": 0, "restarts": 0}
    seq = list(samples)

    def evidence_fn():
        item = seq[min(state["i"], len(seq) - 1)]
        state["i"] += 1
        if isinstance(item, Exception):
            raise item
        return item

    def restart_fn():
        state["restarts"] += 1
        return restart_result

    policy = watch.ServiceHealth(
        clock=lambda: now[0], delay=75, confirm_delay=10,
        verify_attempts=3, verify_interval=5, sleep=lambda _s: None,
        evidence_fn=evidence_fn, restart_fn=restart_fn, **kwargs)
    return policy, state


OFFLINE = ({100}, 0, 0, 0, 1)      # 客户端在跑，全族外连总数 0
IDLE = ({100}, 0, 1, 0, 1)         # 仅服务 443 后台连接：空闲在线
ONLINE = ({100}, 1, 1, 0, 1)


def test_offline_simulation_recovery_then_zero_connections_restarts_and_verifies():
    now = [1000.0]
    # 双采样 0 → 重启 → 验证采样外连恢复
    policy, state = _policy(now, [OFFLINE, OFFLINE, ONLINE])
    app = _app()  # 配置缺省：开关默认开
    policy.note_recovery()
    assert policy.run_due(app) is False       # 宽限期未满：不查不重启
    assert state["restarts"] == 0
    now[0] += 75
    assert policy.run_due(app) is True        # 自动重启并验证连接恢复
    assert state["restarts"] == 1
    assert "外连持续为 0" in app.log.text()
    assert "UU 已恢复" in app.log.text()
    assert app.notices == []
    # 一次恢复事件只查一次：无新恢复事件不再触发
    assert policy.run_due(app) is False
    assert state["restarts"] == 1


def test_no_recovery_event_never_restarts_even_when_offline():
    now = [0.0]
    policy, state = _policy(now, [OFFLINE])
    assert policy.run_due(_app()) is False
    now[0] += 100000
    assert policy.run_due(_app()) is False
    assert state["restarts"] == 0


def test_idle_background_connection_is_online_not_restarted():
    now = [0.0]
    policy, state = _policy(now, [IDLE])
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(_app()) is False
    assert state["restarts"] == 0


def test_client_not_running_is_not_pulled_up():
    now = [0.0]
    policy, state = _policy(now, [(set(), 0, 0, 0, 0)])
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(_app()) is False
    assert state["restarts"] == 0


def test_second_sample_recovery_cancels_restart():
    now = [0.0]
    policy, state = _policy(now, [OFFLINE, ONLINE])
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(_app()) is False
    assert state["restarts"] == 0


def test_evidence_failure_fails_closed():
    now = [0.0]
    policy, state = _policy(now, [ValueError("netstat")])
    app = _app()
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is False
    assert state["restarts"] == 0
    assert "采集失败" in app.log.text()


def test_disabled_switch_blocks_restart():
    now = [0.0]
    policy, state = _policy(now, [OFFLINE])
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(
        _app({"uu_service_health_enabled": False})) is False
    assert state["restarts"] == 0


def test_rate_limit_30min_even_across_recovery_events():
    now = [0.0]
    policy, state = _policy(now, [OFFLINE, OFFLINE, ONLINE,
                                  OFFLINE, OFFLINE, ONLINE])
    app = _app({"uu_service_restart_cooldown": 60})  # 配置压不破下限
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is True
    # 10 分钟后又一次恢复事件 + 仍离线：限频拦截
    now[0] += 600
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is False
    assert state["restarts"] == 1
    assert "限频中" in app.log.text()
    # 满 30 分钟后新的恢复事件才允许再重启
    now[0] = 75 + 1800
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is True
    assert state["restarts"] == 2


def test_restart_failure_alarms_logs_and_counts_toward_rate_limit():
    now = [0.0]
    policy, state = _policy(
        now, [OFFLINE], restart_result=(False, "启动失败（sc rc=5）"))
    app = _app()
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is False
    assert state["restarts"] == 1
    assert ("error", "[UU健康] GameViewerService 重启失败：启动失败（sc rc=5）") \
        in app.log.records
    assert app.notices and app.notices[0][0] == "UU 服务重启失败"
    # 失败同样限频：5 分钟后的恢复事件不重试、不重复报警
    now[0] += 300
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is False
    assert state["restarts"] == 1
    assert len(app.notices) == 1


def test_restart_ok_but_connection_never_returns_alarms():
    now = [0.0]
    policy, state = _policy(now, [OFFLINE])  # 验证期始终 0
    app = _app()
    policy.note_recovery()
    now[0] += 75
    assert policy.run_due(app) is False
    assert state["restarts"] == 1
    assert "仍为 0" in app.log.text()
    assert app.notices and app.notices[0][0] == "UU 仍未恢复连接"


def test_clamp_service_cooldown_floor_is_30min():
    assert watch.clamp_service_cooldown(60) == 1800
    assert watch.clamp_service_cooldown(None) == 1800
    assert watch.clamp_service_cooldown("x") == 1800
    assert watch.clamp_service_cooldown(True) == 1800
    assert watch.clamp_service_cooldown(3600) == 3600
    assert watch.clamp_service_cooldown(10 ** 9) == 86400


def test_restart_gameviewer_service_sc_sequence():
    calls = []
    states = iter([4, 1, 1, 4])  # Running → stop 后 Stopped → start 后 Running

    def runner(args):
        calls.append(list(args))
        if args[0] == "query":
            return 0, "        STATE              : %d  X" % next(states)
        return 0, ""

    ok, detail = watch.restart_gameviewer_service(
        runner=runner, sleep=lambda _s: None)
    assert ok and "Running" in detail
    assert calls == [["query", "GameViewerService"],
                     ["stop", "GameViewerService"],
                     ["query", "GameViewerService"],
                     ["start", "GameViewerService"],
                     ["query", "GameViewerService"],
                     ["query", "GameViewerService"]]


def test_restart_gameviewer_service_access_denied_reported():
    def runner(args):
        if args[0] == "query":
            return 0, "STATE : 1 STOPPED"
        return 5, "Access is denied."

    ok, detail = watch.restart_gameviewer_service(
        runner=runner, sleep=lambda _s: None)
    assert not ok and "rc=5" in detail


def test_restart_gameviewer_service_missing_service_reported():
    ok, detail = watch.restart_gameviewer_service(
        runner=lambda args: (1060, "not exist"), sleep=lambda _s: None)
    assert not ok and "1060" in detail


def test_config_default_on_and_reader_clamps():
    assert tray.DEFAULT_CONFIG["uu_service_health_enabled"] is True
    assert tray.DEFAULT_CONFIG["uu_service_restart_cooldown"] == 1800
    assert tray._read_uu_service_health_keys("{}") == {
        "uu_service_health_enabled": True,
        "uu_service_restart_cooldown": 1800}
    assert tray._read_uu_service_health_keys(json.dumps(
        {"uu_service_health_enabled": False,
         "uu_service_restart_cooldown": 60})) == {
        "uu_service_health_enabled": False,
        "uu_service_restart_cooldown": 1800}
    assert tray._read_uu_service_health_keys(
        '{"uu_service_health_enabled": "no"}')[
        "uu_service_health_enabled"] is True


def test_tray_schedule_runs_locally_after_recovery(monkeypatch):
    """托盘接线离线模拟：恢复事件 → 本地线程到期检查 → 重启 → 验证。"""
    now = [0.0]
    policy, state = _policy(now, [OFFLINE, OFFLINE, ONLINE])
    policy.delay = 0
    app = object.__new__(tray.TrayApp)
    app.log = logging.getLogger("campus-test-uu-health")
    app.config = dict(tray.DEFAULT_CONFIG)
    app._uu_service_health = policy
    monkeypatch.setattr(app, "get_config", lambda: dict(app.config))
    monkeypatch.setattr(app, "_cancelled", lambda: False)
    monkeypatch.setattr(app, "notify", lambda *a: None)
    app._schedule_uu_service_health()
    deadline = time.monotonic() + 3
    while state["restarts"] == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state["restarts"] == 1


def test_dual_path_recovery_arms_health_even_if_wake_disabled(monkeypatch):
    app = object.__new__(tray.TrayApp)
    app.log = logging.getLogger("campus-test-uu-health")
    app.config = dict(tray.DEFAULT_CONFIG, remote_restart_enabled=False)
    app._v06_had_outage = True
    app._v06_uu_was_running = True
    armed = []
    monkeypatch.setattr(app, "get_config", lambda: dict(app.config))
    monkeypatch.setattr(app, "_schedule_uu_service_health",
                        lambda: armed.append(True))
    follow = SimpleNamespace(
        uu_request=SimpleNamespace(network_epoch=1),
        schedules_uu_restart=False)
    app._uu_recovery_after_verification(
        follow, SimpleNamespace(allows_recovery=True))
    # 同一恢复世代重复验证不重复武装
    app._uu_recovery_after_verification(
        follow, SimpleNamespace(allows_recovery=True))
    assert armed == [True]
