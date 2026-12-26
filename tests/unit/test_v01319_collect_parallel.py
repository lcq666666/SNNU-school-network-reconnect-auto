# -*- coding: utf-8 -*-
"""v0.13.19: collect() 独立命令并行预取，顺序与去重不变。"""
import threading
import time

from tools import netdiag


class SlowRunner:
    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.peak = 0
        self.active = 0

    def run(self, name, script):
        with self.lock:
            self.calls.append(name)
            self.active += 1
            self.peak = max(self.peak, self.active)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        return 0, "[]", ""


def test_collect_prefetches_in_parallel_and_dedupes():
    runner = SlowRunner()
    start = time.monotonic()
    report = netdiag.collect(runner)
    elapsed = time.monotonic() - start
    # 16 条预取命令并行：串行需 >=0.8s，并行应显著更短
    assert elapsed < 0.6
    assert runner.peak >= 2
    # ip_addresses 只执行一次（缓存去重）
    assert runner.calls.count("ip_addresses") == 1
    assert report.commands_executed.count("ip_addresses") == 1
    assert report.commands_executed[0] == "adapters"
