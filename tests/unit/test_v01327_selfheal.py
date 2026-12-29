"""v0.13.27 真机回放回归：五次事件挡回点钉死。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]


def src(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_a_remote_sensitive_not_block_tier2():
    s = src("campus_reconnect_tray.py")
    assert "远控敏感，第二档断开保留原会话" not in s
    assert "远控敏感，第二档仍放行" in s


def test_b_window_180():
    assert "expires_at += 135" in src("campus_resilience.py")


def test_c_uu_result_oriented():
    assert "不属于任何可用路径恢复事件：不重启 UU" not in src("campus_recovery.py")


def test_d_cooldown_short():
    s = src("campus_reconnect_tray.py")
    assert '"standby_session_reset_cooldown": 300' in s


def test_f_parked_retry_not_observe():
    assert "停放改降频重试" in src("campus_resilience.py")


def test_e_unconfirmed_decoupled():
    assert "绑WiFi假死检查继续" in src("campus_resilience.py")
