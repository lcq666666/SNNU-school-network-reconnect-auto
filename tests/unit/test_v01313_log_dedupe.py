# -*- coding: utf-8 -*-
"""v0.13.13 日志降噪：状态未变化不重复写、变化立即写、周期汇总、关键日志不吞。"""
import logging

from campus_reconnect import RepeatedLogFilter, setup_logging


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _record(message, level=logging.INFO):
    return logging.LogRecord(
        "campus", level, __file__, 1, message, (), None)


def test_state_unchanged_not_repeated_within_window():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    msg = "状态 -> online（公网校验通过，UU 已建立外部连接）"
    assert flt.filter(_record(msg)) is True
    for _ in range(29):  # 约 10 秒一行、5 分钟内
        clock.advance(10)
        assert flt.filter(_record(msg)) is False


def test_state_change_logged_immediately():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    assert flt.filter(_record("状态 -> online（公网校验通过）")) is True
    clock.advance(10)
    # mode 变化立即写
    assert flt.filter(_record("状态 -> reconnecting（公网校验通过）")) is True
    clock.advance(10)
    # v0.13.17：同状态 detail 轮换合并，窗口内不重复写
    assert flt.filter(
        _record("状态 -> reconnecting（Portal 已在线但公网探测仍未通过）")
    ) is False


def test_periodic_summary_with_suppressed_count():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    msg = "状态 -> online（公网校验通过）"
    assert flt.filter(_record(msg)) is True
    for _ in range(59):
        clock.advance(10)
        assert flt.filter(_record(msg)) is False
    clock.advance(10)  # 距首条 600 秒，窗口到期（v0.13.17）
    record = _record(msg)
    assert flt.filter(record) is True
    assert "此前同因重复 59 次已省略" in record.getMessage()


def test_routine_lines_normalize_numbers_and_use_long_window():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    first = "[观测] 三轴采集发布：task=12 elapsed=3.4s generation=(1, 2)"
    assert flt.filter(_record(first)) is True
    clock.advance(60)
    # 仅数字不同视为同因重复
    assert flt.filter(_record(
        "[观测] 三轴采集发布：task=13 elapsed=5.1s generation=(1, 3)")
    ) is False
    clock.advance(300)  # 状态窗口已过，常规行 1800 秒窗口未过
    assert flt.filter(_record(first)) is False
    clock.advance(1500)
    record = _record(first)
    assert flt.filter(record) is True
    assert "此前同因重复 2 次已省略" in record.getMessage()


def test_recovery_key_logs_never_suppressed():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    key_lines = [
        "[恢复] 假在线满 2 轮，升级第一档无注销重认证",
        "[恢复] 第二档：断开假死会话并重新登录（含验证码）",
        "[恢复] 仍未恢复，退避 900 秒，需人工处理",
        "[恢复] 门控未通过：身份核验失败，不执行断开",
        "[恢复] 网络世代 +1（epoch=9）",
    ]
    for _ in range(3):
        for line in key_lines:
            assert flt.filter(_record(line)) is True
        clock.advance(10)


def test_error_never_suppressed_and_levels_separate():
    clock = FakeClock()
    flt = RepeatedLogFilter(clock=clock)
    assert flt.filter(_record("采集失败", logging.ERROR)) is True
    assert flt.filter(_record("采集失败", logging.ERROR)) is True
    # 同文案不同级别互不吞
    assert flt.filter(_record("[自动准备] 本轮未完成：ValueError",
                              logging.WARNING)) is True
    assert flt.filter(_record("[自动准备] 本轮未完成：ValueError",
                              logging.INFO)) is True
    assert flt.filter(_record("[自动准备] 本轮未完成：ValueError",
                              logging.WARNING)) is False


def test_setup_logging_installs_filter_idempotently():
    logger = setup_logging(False)
    try:
        filters = [f for f in logger.filters
                   if isinstance(f, RepeatedLogFilter)]
        assert len(filters) == 1
        logger = setup_logging(False)
        filters = [f for f in logger.filters
                   if isinstance(f, RepeatedLogFilter)]
        assert len(filters) == 1
    finally:
        for flt in list(logger.filters):
            if isinstance(flt, RepeatedLogFilter):
                logger.removeFilter(flt)
