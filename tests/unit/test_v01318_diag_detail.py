# -*- coding: utf-8 -*-
"""v0.13.18: 采集超时重试 + 失败原因可诊断。"""
import json

import pytest

from tools import netdiag


def _batch_payload():
    return json.dumps({
        "adapters": [], "ip_addresses": [], "dns_servers": [],
        "default_routes": [], "egress_v4": []})


def test_health_batch_retries_once_within_unified_budget(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=10)
    calls = []

    def fake_execute(script):
        calls.append(runner.timeout)
        if len(calls) == 1:
            return 1, "", "TimeoutExpired: timed out after 10.0 seconds"
        return 0, _batch_payload(), ""

    monkeypatch.setattr(runner, "_execute", fake_execute)
    replies = runner.health_batch(
        ("adapters", "cim_adapters", "ip_addresses", "dns_servers",
         "default_routes", "egress_v4"),
        ("adapters", "ip_addresses", "dns_servers", "default_routes"))
    # v0.13.25 预算统一：timeout=10 是总预算，首试 6.25 + 重试 3.75，
    # 不再双倍到 10+20=30（假死采集 26.4s 主因之一）。
    assert calls == [6.25, 3.75]
    assert sum(calls) <= 10
    assert runner.timeout == 10  # 重试后恢复原预算
    assert replies["adapters"][0] == 0


def test_health_batch_no_retry_on_non_timeout(monkeypatch):
    runner = netdiag.PowerShellRunner(timeout=10)
    calls = []
    monkeypatch.setattr(
        runner, "_execute",
        lambda script: (calls.append(1), (1, "", "boom"))[1])
    with pytest.raises(RuntimeError):
        runner.health_batch(("adapters",), ("adapters",))
    assert len(calls) == 1


def test_uu_capture_reason_codes(monkeypatch):
    import campus_uu_session as uu

    def fake_evidence(details=None):
        details.update(servers=set(), tcp=False)
        return set(), 0, 0, 0, 0

    monkeypatch.setattr("campus_uu_watch.evidence", fake_evidence)
    with pytest.raises(ValueError, match="UU client process absent"):
        uu.capture()
