"""v0.13.21 P0 fixes from the second Codex review.

- Explicit ``portal_disconnect_relogin_enabled: false`` must disable the
  second tier (the key was never loaded, so it was always on).
- Confirmation verifications before a disruptive recovery must be fresh
  measurements, not a cached failure counted twice.
- A first tier that never executed must not unlock the disconnect tier,
  and a disconnect attempt that never executed must not consume the
  single per-outage chance.
"""
import json
import sys
import types

# Tray module imports GUI packages at module level; stub them so the
# config-loader tests also run on headless CI.
for _name in ("pystray", "customtkinter"):
    sys.modules.setdefault(_name, types.ModuleType(_name))
for _attr in ("Icon", "Menu", "MenuItem"):
    if not hasattr(sys.modules["pystray"], _attr):
        setattr(sys.modules["pystray"], _attr, type(_attr, (), {}))

from campus_core import PortalStatus, RepairResult  # noqa: E402
from campus_reconnect import PathVerifier  # noqa: E402
from campus_resilience import RecoveryController, RecoveryOps, RecoveryPolicy  # noqa: E402


def degraded():
    return RepairResult(
        network_ok=False, auth_ok=True, already_authenticated=True,
        no_login_sent=True, status=PortalStatus.AUTHENTICATED_DEGRADED,
        detail="Portal 已在线但公网探测仍未通过")


def test_disconnect_switch_explicit_false_is_loaded(tmp_path, monkeypatch):
    import campus_reconnect_tray as tray
    cfg_file = tmp_path / "tray_config.json"
    cfg_file.write_text(json.dumps(
        {"portal_disconnect_relogin_enabled": False}), encoding="utf-8")
    monkeypatch.setattr(tray, "_read_config_text",
                        lambda: (cfg_file.read_text(encoding="utf-8"), cfg_file))
    assert tray.load_config()["portal_disconnect_relogin_enabled"] is False


def test_disconnect_switch_missing_defaults_on(tmp_path, monkeypatch):
    import campus_reconnect_tray as tray
    cfg_file = tmp_path / "tray_config.json"
    cfg_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(tray, "_read_config_text",
                        lambda: (cfg_file.read_text(encoding="utf-8"), cfg_file))
    assert tray.load_config()["portal_disconnect_relogin_enabled"] is True


def test_fresh_verify_bypasses_failure_cache():
    calls = {"n": 0}

    class Result:
        allows_recovery = False
        reliability = "ok"
        captive_portal = False

    verifier = PathVerifier(cache_enabled=True, clock=lambda: 1000.0)
    verifier._verify_uncached = lambda path: (
        calls.__setitem__("n", calls["n"] + 1) or Result())

    class Path:
        role = "wifi"
        interface_index = 1
        source_ip = "10.0.0.2"
        dns_servers = ()
        network_generation = 1

    verifier.verify(Path())
    verifier.verify(Path())            # cached
    assert calls["n"] == 1
    verifier.verify(Path(), fresh=True)  # independent measurement
    assert calls["n"] == 2


def make_controller(tmp_path, *, recheck_result, disconnect_result):
    calls = {"recheck": 0, "disconnect": 0}
    logs = []
    now = [1000.0]

    def recheck():
        calls["recheck"] += 1
        return recheck_result

    def disconnect():
        calls["disconnect"] += 1
        return disconnect_result

    ops = RecoveryOps(
        network_ok=lambda: False, uu_ok=lambda: None,
        restart_uu=lambda: False, proxy_snapshot=lambda: None,
        proxy_disable=lambda: None, proxy_restore=lambda value: None,
        repair=lambda: degraded(), reboot_ready=lambda: False,
        reboot=lambda: None, cancel_reboot=lambda: None,
        recheck_degraded=recheck, disconnect_relogin=disconnect)
    policy = RecoveryPolicy(manage_system_proxy=False,
                            repair_retry_delay=180.0)
    controller = RecoveryController(
        tmp_path / "recovery.json", ops, clock=lambda: now[0],
        log=logs.append, policy=policy)
    return controller, calls, logs, now


def test_unexecuted_first_tier_never_unlocks_disconnect(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, recheck_result=None, disconnect_result=degraded())
    for _ in range(6):
        controller._repair(now[0])
        now[0] += 400
    assert calls["disconnect"] == 0
    assert any("不升级第二档" in line for line in logs)


def test_unexecuted_disconnect_does_not_consume_chance(tmp_path):
    controller, calls, logs, now = make_controller(
        tmp_path, recheck_result=degraded(), disconnect_result=None)
    for _ in range(8):
        controller._repair(now[0])
        now[0] += 1000
    # Disconnect was attempted (but never executed) more than once
    # across backoff windows instead of being permanently consumed.
    assert calls["disconnect"] >= 1
    assert controller._disconnect_done is False
