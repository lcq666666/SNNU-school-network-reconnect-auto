"""v0.13.15 heartbeat stoppage fixes.

2026-12-26 soak: degraded round exceeded the 240s publisher progress
window (only loop-top refreshed progress), cold start exceeded the 120s
launch grace with no publisher running yet, atomic replace raised
PermissionError with no retry, and the second guard launch was hidden
by log dedupe.
"""
import json
import logging
import os
import threading

import pytest

import campus_install
import campus_reconnect
import campus_reconnect_tray as tray


def test_atomic_json_retries_permission_error(tmp_path, monkeypatch):
    target = tmp_path / "guard-heartbeat.json"
    real_replace = os.replace
    attempts = {"n": 0}

    def flaky(src, dst):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(campus_install.os, "replace", flaky)
    campus_install.atomic_json(target, {"active": True})
    assert attempts["n"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"active": True}


def test_atomic_json_gives_up_after_retries(tmp_path, monkeypatch):
    target = tmp_path / "guard-heartbeat.json"

    def always_locked(src, dst):
        raise PermissionError("sharing violation")

    monkeypatch.setattr(campus_install.os, "replace", always_locked)
    with pytest.raises(PermissionError):
        campus_install.atomic_json(target, {"active": True})
    # No temp litter left behind.
    assert list(tmp_path.glob(".campus-*.tmp")) == []


def test_atomic_json_concurrent_writers(tmp_path):
    target = tmp_path / "guard-heartbeat.json"
    errors = []

    def writer(n):
        try:
            for i in range(30):
                campus_install.atomic_json(target, {"pid": n, "i": i})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    json.loads(target.read_text(encoding="utf-8"))  # valid JSON


def test_set_state_touches_worker_progress(monkeypatch):
    app = object.__new__(tray.TrayApp)
    app.state = {"mode": "boot", "detail": ""}
    app.icon = None
    app._heartbeat = 0.0
    app.log = logging.getLogger("test-v01315")
    monkeypatch.setattr(tray.time, "monotonic", lambda: 4242.0)
    app.set_state("reconnecting", "confirming")
    assert app._heartbeat == 4242.0


def test_publisher_survives_long_round_with_sub_progress(monkeypatch):
    app = object.__new__(tray.TrayApp)
    app.stop_event = threading.Event()
    app.config = {}
    app._external_heartbeat_at = 0.0
    writes = []
    monkeypatch.setattr(tray, "write_heartbeat",
                        lambda **kw: writes.append(kw))
    # Round started at 1000; sub-step progress at 1300 (>240s later).
    app._heartbeat = 1300.0
    assert app._heartbeat_publish_once(now_monotonic=1400.0) is True
    assert len(writes) == 1


def test_guard_launch_and_heartbeat_failure_logs_not_deduped():
    filt = campus_reconnect.RepeatedLogFilter(clock=lambda: 1000.0)
    for msg in ("[独立守护] 守护已拉起主程序（第 1 次）",
                "独立守护心跳写入失败：PermissionError"):
        for _ in range(3):
            record = logging.LogRecord(
                "campus", logging.INFO, __file__, 1, msg, (), None)
            assert filt.filter(record) is True
