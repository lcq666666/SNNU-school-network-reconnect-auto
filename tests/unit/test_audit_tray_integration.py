# -*- coding: utf-8 -*-
"""Audit Phase 2 offline unit tests for campus_reconnect_tray.py integration."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import campus_reconnect_tray as tray
from campus_core import PortalStatus, RepairResult
from campus_network import HealthState
from campus_update import UpdateInfo

LOG = logging.getLogger("campus")


def _app(**overrides):
    cfg = dict(tray.DEFAULT_CONFIG)
    cfg.update(overrides)
    return tray.TrayApp(LOG, config=cfg)


def _newer_info(tag="v99.0.0"):
    return UpdateInfo(tag=tag, name="Campus " + tag, html_url="https://example.invalid/" + tag)


# ---------- 1. [C6-tray] & [H18a] updater ----------

def test_is_installed_app_uses_markers_not_folder_name(tmp_path):
    portable = tmp_path / "CampusReconnect"
    portable.mkdir()
    exe_p = portable / "CampusReconnect.exe"
    exe_p.write_bytes(b"MZ")
    assert tray._is_installed_app(exe_p) is False

    renamed = tmp_path / "CustomAppDir"
    renamed.mkdir()
    exe_u = renamed / "CampusReconnect.exe"
    exe_u.write_bytes(b"MZ")
    (renamed / "unins000.exe").write_bytes(b"MZ")
    assert tray._is_installed_app(exe_u) is True

    onedir = tmp_path / "AnyFolder"
    (onedir / "_internal").mkdir(parents=True)
    exe_i = onedir / "CampusReconnect.exe"
    exe_i.write_bytes(b"MZ")
    assert tray._is_installed_app(exe_i) is True


def test_update_download_qt_mode_skips_tk_and_passes_sidecar_sha256(monkeypatch, tmp_path):
    app = _app()
    app.root = None
    errors = []
    app._qt_controller = SimpleNamespace(window=None, _error=lambda t, m: errors.append((t, m)))
    app._update_info = _newer_info()
    notified = []
    app.notify = lambda title, body: notified.append((title, body))
    monkeypatch.setattr(tray.sys, "frozen", True, raising=False)
    exe = tmp_path / "CustomDir" / "CampusReconnect.exe"
    exe.parent.mkdir()
    exe.write_bytes(b"MZ")
    (exe.parent / "unins000.exe").write_bytes(b"MZ")
    monkeypatch.setattr(tray.sys, "executable", str(exe))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path / "data")
    monkeypatch.setattr(tray, "save_config", lambda cfg: True)
    monkeypatch.setattr(tray.tk, "Toplevel", lambda *a, **kw: pytest.fail("must not call tk.Toplevel in Qt mode"))

    staged = tmp_path / "CampusReconnectSetup.exe"
    payload = b"MZfake-installer"
    staged.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    staged.with_name(staged.name + ".sha256").write_text(f"{digest}  {staged.name}\n", encoding="utf-8")

    import campus_update
    import campus_update_install

    monkeypatch.setattr(campus_update, "download_installer", lambda sess, info, d, prog: staged)
    launched = []
    monkeypatch.setattr(
        campus_update_install,
        "launch_setup",
        lambda path, expected_sha256=None: launched.append((path, expected_sha256)),
    )

    class _SyncThread:
        def __init__(self, target, daemon=True, name=""):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(tray.threading, "Thread", _SyncThread)
    quitted = []
    app.on_quit = lambda: quitted.append(True)

    app._on_update_download()
    while not app._ui_actions.empty():
        app._ui_actions.get_nowait()()

    assert errors == []
    assert launched == [(staged, digest)]
    assert quitted == [True]
    assert not app._update_install_busy.is_set()


def test_update_download_headless_start_failure_rolls_back_busy(monkeypatch):
    app = _app()
    app.root = None
    app._qt_controller = None
    app._update_info = _newer_info()
    monkeypatch.setattr(tray.sys, "frozen", True, raising=False)
    monkeypatch.setattr(tray.tk, "Toplevel", lambda *a, **kw: pytest.fail("must not call tk.Toplevel"))

    class _BoomThread:
        def __init__(self, **kw):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

    monkeypatch.setattr(tray.threading, "Thread", _BoomThread)
    app._on_update_download()
    assert not app._update_install_busy.is_set()


def test_update_banner_should_show_accepts_info_and_dict():
    app = _app()
    app._update_info = {"tag": "v99.0.0"}
    assert app._update_banner_should_show() is True
    app.update_config({"update_dismissed_tag": "v99.0.0"})
    assert app._update_banner_should_show() is False
    app._update_info = _newer_info("v99.1.0")
    assert app._update_banner_should_show() is True


# ---------- 2. [H2-tray] standby clear & reset_wireless_session args ----------

def test_update_config_clears_standby_detail_and_hot_standby():
    app = _app(lifeline_enabled=True, paused=False)
    cleared = []
    app._standby_detail = "备用 Wi-Fi 已就绪"
    app._hot_standby = SimpleNamespace(clear=lambda: cleared.append("cleared"))

    app.update_config({"paused": True})
    assert app._standby_detail is None
    assert cleared == ["cleared"]

    app._standby_detail = "再次就绪"
    app.update_config({"lifeline_enabled": False})
    assert app._standby_detail is None
    assert cleared == ["cleared", "cleared"]


def test_reset_degraded_wifi_passes_operator_and_clamped_cooldown(monkeypatch, tmp_path):
    import campus_network as network
    import campus_reconnect as engine
    import campus_session_reset as sreset
    from tests.unit.test_v05_dual_path_integration import WIFI_IF, snapshot
    from tools import netdiag

    snap = snapshot(eth=network.HealthState.INTERNET_UNREACHABLE,
                    wifi=network.HealthState.INTERNET_UNREACHABLE,
                    egress_if=WIFI_IF)
    adapter = SimpleNamespace(if_index=WIFI_IF, name=snap.wifi.interface,
                              media="wifi", virtual=False, mac="10:11:12:13:14:15")
    report = SimpleNamespace(adapters=[adapter], default_routes=[])
    captured = {}

    class ScopedTransport:
        interface_bound = True
        if_index = WIFI_IF
        source_ip = snap.wifi.source_ip

        def bind_session(self, bound):
            return True

    @contextmanager
    def fake_session():
        yield SimpleNamespace()

    app = SimpleNamespace(
        get_config=lambda: {
            "standby_session_reset_enabled": True,
            "ssid": "SNNU",
            "yys": "",
            "standby_session_reset_cooldown": 100,
        },
        _cancelled=lambda: False,
        snapshot_source=lambda: SimpleNamespace(
            observe=lambda now: SimpleNamespace(trusted=True, snapshot=snap)),
        _build_path_verifier=lambda: SimpleNamespace(verify=lambda req: SimpleNamespace(
            reliability="ok", allows_recovery=False,
            gate_result=SimpleNamespace(ok=False),
            cross_results=(SimpleNamespace(ok=False), SimpleNamespace(ok=False)))),
        _repair_standby_wifi=lambda *a, **kw: None,
        log=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray, "direct_session", fake_session)
    monkeypatch.setattr(tray, "get_credentials", lambda: ("123456", "pw"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(engine, "_wifi_source_ip", lambda *a: snap.wifi.source_ip)
    monkeypatch.setattr(engine, "wifi_state", lambda *a: ("SNNU", "connected"))
    monkeypatch.setattr(network, "_interface_dns", lambda *a: snap.wifi.dns_servers)
    monkeypatch.setattr(network, "WindowsProbeEngine", lambda **kw: SimpleNamespace(
        for_interface=lambda *a: ScopedTransport()))
    monkeypatch.setattr(network.NetworkObserver, "route_lookup",
                        lambda self, target: SimpleNamespace(if_index=WIFI_IF))
    monkeypatch.setattr(netdiag, "collect_health", lambda r: report)
    monkeypatch.setattr(sreset, "reset_wireless_session",
                        lambda **kw: captured.update(kw) or None)

    tray.TrayApp._reset_degraded_wifi_session(
        app, RepairResult(auth_ok=True, network_ok=False,
                          status=PortalStatus.AUTHENTICATED_DEGRADED))
    assert captured["operator"] == ""
    assert captured["reset_interval"] == 100  # v0.13.27 D短冷却


# ---------- 3. [H3] tunnel_egress + PhysicalObserver + portal_post_guard ----------

@pytest.mark.parametrize("eth_state,phys_role,disconnect,allow", [
    (HealthState.HEALTHY, "wifi", False, False),
    # v0.13.23 gate grading: unconfirmed physical egress is soft for the
    # no-logout first tier (bound + L1 identity checked), hard for the
    # disconnect tier.
    (HealthState.INTERNET_UNREACHABLE, "eth", False, True),
    (HealthState.INTERNET_UNREACHABLE, "eth", True, False),
    (HealthState.INTERNET_UNREACHABLE, "wifi", False, True),
])
def test_reset_degraded_wifi_tunnel_checks_physical_route(
        monkeypatch, tmp_path, eth_state, phys_role, disconnect, allow):
    import campus_network as network
    import campus_physical_route as phys
    import campus_reconnect as engine
    import campus_session_reset as sreset
    from tests.unit.test_v05_dual_path_integration import ETH_IF, WIFI_IF, snapshot
    from tools import netdiag

    phys_if = WIFI_IF if phys_role == "wifi" else ETH_IF
    snap = snapshot(eth=eth_state, wifi=HealthState.INTERNET_UNREACHABLE, egress_if=99)
    report = SimpleNamespace(
        adapters=[
            SimpleNamespace(if_index=WIFI_IF, name=snap.wifi.interface, media="wifi",
                            virtual=False, mac="10:11:12:13:14:15", status="Up",
                            category="physical-wifi", description="Wi-Fi"),
            SimpleNamespace(if_index=ETH_IF, name="Ethernet", media="ethernet",
                            virtual=False, mac="20:21:22:23:24:25", status="Up",
                            category="physical-ethernet", description="Ethernet"),
            SimpleNamespace(if_index=99, name="Meta", media="other",
                            virtual=True, mac="", status="Up",
                            category="virtual", description="Meta Tunnel"),
        ],
        default_routes=[
            {"destination_prefix": "0.0.0.0/0", "if_index": phys_if,
             "route_metric": 0, "interface_metric": 10},
        ],
    )
    called = []

    class ScopedTransport:
        interface_bound = True
        if_index = WIFI_IF
        source_ip = snap.wifi.source_ip

        def bind_session(self, bound):
            return True

    @contextmanager
    def fake_session():
        yield SimpleNamespace()

    app = SimpleNamespace(
        get_config=lambda: {"standby_session_reset_enabled": True, "ssid": "SNNU"},
        _cancelled=lambda: False,
        snapshot_source=lambda: SimpleNamespace(
            observe=lambda now: SimpleNamespace(trusted=True, snapshot=snap)),
        _build_path_verifier=lambda: SimpleNamespace(verify=lambda req: SimpleNamespace(
            reliability="ok", allows_recovery=False,
            gate_result=SimpleNamespace(ok=False),
            cross_results=(SimpleNamespace(ok=False), SimpleNamespace(ok=False)))),
        _repair_standby_wifi=lambda *a, **kw: None,
        log=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray, "direct_session", fake_session)
    monkeypatch.setattr(tray, "get_credentials", lambda: ("123456", "pw"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(engine, "_wifi_source_ip", lambda *a: snap.wifi.source_ip)
    monkeypatch.setattr(engine, "wifi_state", lambda *a: ("SNNU", "connected"))
    monkeypatch.setattr(network, "_interface_dns", lambda *a: snap.wifi.dns_servers)
    monkeypatch.setattr(network, "WindowsProbeEngine", lambda **kw: SimpleNamespace(
        for_interface=lambda *a: ScopedTransport()))
    monkeypatch.setattr(network.NetworkObserver, "route_lookup",
                        lambda self, target: SimpleNamespace(
                            if_index=WIFI_IF if target == "202.117.144.205" else 99))
    monkeypatch.setattr(netdiag, "collect_health", lambda r: report)
    monkeypatch.setattr("campus_hot_standby.safe_remote", lambda *a: True)
    monkeypatch.setattr(phys, "physical_default",
                        lambda rep, tidx, fam: phys_if if fam == "IPv4" else None)
    monkeypatch.setattr(sreset, "reset_wireless_session",
                        lambda **kw: called.append(True) or "ok")

    res = tray.TrayApp._reset_degraded_wifi_session(
        app, RepairResult(auth_ok=True, network_ok=False,
                          status=PortalStatus.AUTHENTICATED_DEGRADED),
        disconnect=disconnect)
    assert (res == "ok") is allow
    assert bool(called) is allow


@pytest.mark.parametrize("disconnect,blocked", [(False, False), (True, False)])  # v0.13.27 A远控不挡
def test_reset_degraded_wifi_relogin_blocks_when_post_guard_fails(
        monkeypatch, tmp_path, disconnect, blocked):
    # v0.13.23: remote-sensitivity is soft for no-logout tier one, still
    # hard in the disconnect tier post-guard.
    import campus_network as network
    import campus_reconnect as engine
    import campus_session_reset as sreset
    from tests.unit.test_v05_dual_path_integration import WIFI_IF, snapshot
    from tools import netdiag

    snap = snapshot(eth=network.HealthState.INTERNET_UNREACHABLE,
                    wifi=network.HealthState.INTERNET_UNREACHABLE,
                    egress_if=WIFI_IF)
    adapter = SimpleNamespace(if_index=WIFI_IF, name=snap.wifi.interface,
                              media="wifi", virtual=False, mac="10:11:12:13:14:15")
    report = SimpleNamespace(adapters=[adapter], default_routes=[])
    repairs = []

    class ScopedTransport:
        interface_bound = True
        if_index = WIFI_IF
        source_ip = snap.wifi.source_ip

        def bind_session(self, bound):
            return True

    @contextmanager
    def fake_session():
        yield SimpleNamespace()

    app = SimpleNamespace(
        get_config=lambda: {"standby_session_reset_enabled": True, "ssid": "SNNU"},
        _cancelled=lambda: False,
        snapshot_source=lambda: SimpleNamespace(
            observe=lambda now: SimpleNamespace(trusted=True, snapshot=snap)),
        _build_path_verifier=lambda: SimpleNamespace(verify=lambda req: SimpleNamespace(
            reliability="ok", allows_recovery=False,
            gate_result=SimpleNamespace(ok=False),
            cross_results=(SimpleNamespace(ok=False), SimpleNamespace(ok=False)))),
        _repair_standby_wifi=lambda wifi, *, standby, reconnect_wifi, force_login, post_guard=None: (
            repairs.append(post_guard) or SimpleNamespace(ok=True, repair=None)),
        log=SimpleNamespace(info=lambda *a: None, warning=lambda *a: None),
    )
    app._verify_fresh = lambda req: app._build_path_verifier().verify(req)
    monkeypatch.setattr(tray, "direct_session", fake_session)
    monkeypatch.setattr(tray, "get_credentials", lambda: ("123456", "pw"))
    monkeypatch.setattr(tray, "data_directory", lambda: tmp_path)
    monkeypatch.setattr(engine, "_wifi_source_ip", lambda *a: snap.wifi.source_ip)
    monkeypatch.setattr(engine, "wifi_state", lambda *a: ("SNNU", "connected"))
    monkeypatch.setattr(network, "_interface_dns", lambda *a: snap.wifi.dns_servers)
    monkeypatch.setattr(network, "WindowsProbeEngine", lambda **kw: SimpleNamespace(
        for_interface=lambda *a: ScopedTransport()))
    monkeypatch.setattr(network.NetworkObserver, "route_lookup",
                        lambda self, target: SimpleNamespace(if_index=WIFI_IF))
    monkeypatch.setattr(netdiag, "collect_health", lambda r: report)
    monkeypatch.setattr("campus_hot_standby.safe_remote", lambda *a: False)
    monkeypatch.setattr(sreset, "reset_wireless_session", lambda **kw: kw["relogin"]())

    outcome = tray.TrayApp._reset_degraded_wifi_session(
        app, RepairResult(auth_ok=True, network_ok=False,
                          status=PortalStatus.AUTHENTICATED_DEGRADED),
        disconnect=disconnect)
    if blocked:
        assert outcome.ok is False
        assert outcome.error == "E_POST_GUARD_BLOCKED"
        assert repairs == []
    else:
        assert outcome.ok is True
        assert len(repairs) == 1


# ---------- 4. [H5] failover sync & executor invalidation ----------

def test_sync_failover_disables_authorized_under_lifeline_and_invalidates_executor():
    app = _app(failover_mode="AUTO", auto_switch_authorized=True, lifeline_enabled=True)
    calls = []
    bridge = SimpleNamespace(
        set_mode=lambda m: calls.append(("mode", m)),
        set_lock_target=lambda t: calls.append(("lock", t)),
        set_clash_keep=lambda k: calls.append(("clash", k)),
        set_authorized=lambda a: calls.append(("auth", a)),
        set_remote_guard=lambda g, d: calls.append(("remote", d)),
        invalidate_executor=lambda: calls.append(("invalidate", True)),
    )
    app.failover = bridge
    app._sync_failover_from_config()
    assert ("auth", False) in calls
    assert ("invalidate", True) not in calls

    calls.clear()
    app.update_config({"yys": "telecom"})
    app._sync_failover_from_config()
    assert ("invalidate", True) in calls


def test_failover_tick_invalidates_executor_on_snapshot_signature_change():
    app = _app(failover_mode="MONITOR", auto_switch_authorized=False)
    invalidated = []
    app.failover = SimpleNamespace(
        mode=tray.FailoverMode.MONITOR,
        set_snapshot_trust=lambda *a, **kw: True,
        tick=lambda now, snap: SimpleNamespace(executed=()),
        status=lambda: None,
        invalidate_executor=lambda: invalidated.append(True),
        graded_active=False,
    )
    snaps = [
        SimpleNamespace(ethernet=SimpleNamespace(if_index=9, source_ip="10.0.0.1"),
                        wifi=SimpleNamespace(if_index=12, source_ip="10.0.0.2")),
        SimpleNamespace(ethernet=SimpleNamespace(if_index=9, source_ip="10.0.0.99"),
                        wifi=SimpleNamespace(if_index=12, source_ip="10.0.0.2")),
    ]
    app._failover_snapshot_provider = lambda: snaps.pop(0)
    app._failover_tick(1.0, True)
    assert invalidated == []
    app._failover_tick(2.0, True)
    assert invalidated == [True]


# ---------- 5. [H9-tray] repair_once & _wifi_bringup ----------

@pytest.mark.parametrize("ssid,wstate,cfg_extra,expect_bringup", [
    ("MyHotspot", "connected", {"auto_switch_authorized": False, "failover_mode": "MONITOR"}, False),
    ("MyHotspot", "connected", {"auto_switch_authorized": True, "failover_mode": "AUTO"}, True),
    (None, "disconnected", {"auto_wifi_radio_enabled": True, "failover_mode": "MONITOR"}, True),
    (None, "no-wireless", {"auto_wifi_radio_enabled": True, "failover_mode": "MONITOR"}, False),
])
def test_repair_once_bringup_gating_and_explicit_interface(
    monkeypatch, ssid, wstate, cfg_extra, expect_bringup
):
    monkeypatch.setattr(tray.TrayApp, "_build_auto_executor", lambda self: None)
    app = _app(interface="WLAN-2", ssid="SNNU", **cfg_extra)
    seen_iface = []
    bringup_calls = []
    monkeypatch.setattr(tray.engine, "wifi_state", lambda iface=None: seen_iface.append(iface) or (ssid, wstate))
    monkeypatch.setattr(app, "_wifi_bringup", lambda target, interface=None: bringup_calls.append((target, interface)))
    monkeypatch.setattr(tray, "direct_session", lambda: SimpleNamespace())
    monkeypatch.setattr(tray, "repair_service", lambda *a, **kw: RepairResult(auth_ok=True, network_ok=True, detail="ok"))
    app.repair_once()
    assert seen_iface == ["WLAN-2"]
    assert bool(bringup_calls) is expect_bringup
    if expect_bringup:
        assert bringup_calls == [("SNNU", "WLAN-2")]


def test_wifi_bringup_fails_closed_when_saved_wifi_unavailable(monkeypatch):
    import campus_saved_wifi
    app = _app(interface="WLAN")
    monkeypatch.setattr(tray.os, "name", "nt")
    monkeypatch.setattr(
        tray.engine, "_run_console",
        lambda cmd: (0, "Name : WLAN\nState : disconnected\n"),
    )
    monkeypatch.setattr(campus_saved_wifi, "saved_wifi", lambda run, interface=None: None)
    result = app._wifi_bringup("SNNU", interface="WLAN")
    assert result is not None and result.ok is False
    assert result.failed_step == "ensure_profile"


def test_wifi_bringup_exact_match_pins_interface_and_decodes_stderr(monkeypatch):
    import subprocess
    import campus_saved_wifi
    app = _app(interface="WLAN-2")
    monkeypatch.setattr(tray.os, "name", "nt")
    monkeypatch.setattr(
        tray.engine, "_run_console",
        lambda cmd: (0, "Name : WLAN-2\nState : disconnected\n"),
    )
    # Only substring-similar profile exists -> must import profile for exact "SNNU".
    monkeypatch.setattr(campus_saved_wifi, "saved_wifi", lambda run, interface=None: ["SNNU-Guest"])
    ran = []

    def fake_run(cmd, capture_output, timeout, creationflags):
        ran.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout=b"ok ", stderr="完成".encode("gbk"))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(tray.engine, "wifi_state", lambda iface=None: ("SNNU", "connected"))
    monkeypatch.setattr(tray.engine, "_ipv4_ready", lambda iface=None: True)

    result = app._wifi_bringup("SNNU", interface="WLAN-2")
    assert result.ok is True
    assert any("add" in c and "profile" in c and "interface=WLAN-2" in c for c in ran)
    assert any("connect" in c and "interface=WLAN-2" in c for c in ran)
    add_cmd = next(c for c in ran if "add" in c and "profile" in c)
    fn_arg = next(a for a in add_cmd if a.startswith("filename="))
    assert not Path(fn_arg.split("=", 1)[1]).exists()  # temp XML cleaned up


# ---------- 6. [H17] update scheduler disabled ----------

def test_start_update_scheduler_skips_when_disabled(monkeypatch):
    app = _app(update_check_enabled=False)

    class _StopAfterSleep:
        def __init__(self):
            self.waits = []

        def is_set(self):
            return len(self.waits) >= 2

        def wait(self, timeout):
            self.waits.append(timeout)
            return len(self.waits) >= 2

    app.stop_event = _StopAfterSleep()
    checked = []
    app._check_update_async = lambda: checked.append(True)
    monkeypatch.setattr(tray, "UPDATE_FIRST_CHECK_DELAY_S", 0.0)
    monkeypatch.setattr(tray, "UPDATE_CHECK_INTERVAL_S", 123.0)
    app._start_update_scheduler()
    app._update_scheduler_thread.join(timeout=2)
    assert checked == []
    assert app.stop_event.waits == [0.0, 123.0]


# ---------- 7. [M] concurrency, lifecycle, proxy & UU ----------

def test_uu_outage_flags_preserved_when_recovery_not_triggered(monkeypatch):
    app = _app(remote_restart_enabled=True)
    app._v06_had_outage = True
    app._v06_uu_was_running = True
    follow_disabled = SimpleNamespace(schedules_uu_restart=False,
                                      uu_request=SimpleNamespace(network_epoch=1))
    app._uu_recovery_after_verification(follow_disabled, SimpleNamespace(allows_recovery=True))
    assert app._v06_had_outage is True
    assert app._v06_uu_was_running is True

    monkeypatch.setattr(app, "_get_restart_guard", lambda: SimpleNamespace(allow=lambda: (False, "cooldown")))
    follow_enabled = SimpleNamespace(schedules_uu_restart=True,
                                     uu_request=SimpleNamespace(network_epoch=2))
    app._uu_recovery_after_verification(follow_enabled, SimpleNamespace(allows_recovery=True))
    assert app._v06_had_outage is True
    assert app._v06_uu_was_running is True


def test_prompt_auto_switch_once_merges_only_changed_keys_and_skips_lifeline():
    app = _app(lifeline_enabled=True, failover_mode="MONITOR", auto_switch_authorized=False)
    app._ui_ask = lambda *a: pytest.fail("must not prompt when lifeline_enabled")
    app._prompt_auto_switch_once()

    app2 = _app(lifeline_enabled=False, failover_mode="MONITOR", auto_switch_authorized=False, yys="mobile")
    synced = []
    app2._sync_failover_from_config = lambda: synced.append(True)

    def ask_and_edit(*a):
        app2.update_config({"yys": "unicom"})
        return True

    app2._ui_ask = ask_and_edit
    app2._prompt_auto_switch_once()
    assert app2.config["yys"] == "unicom"
    assert app2.config["failover_mode"] == "AUTO"
    assert app2.config["auto_switch_authorized"] is True
    assert app2.config["v06_auto_prompted"] is True
    assert synced == [True]


def test_auto_switch_timer_is_daemon_and_cancelled_on_quit(monkeypatch):
    app = _app()
    timers = []

    class _FakeTimer:
        def __init__(self, delay, fn):
            self.delay = delay
            self.fn = fn
            self.daemon = False
            self.cancelled = False

        def start(self):
            timers.append(self)

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(tray.threading, "Timer", _FakeTimer)
    monkeypatch.setattr(tray, "ActionableTrayIcon", lambda *a, **kw: SimpleNamespace(run=lambda: None, stop=lambda: None))
    app._ensure_worker = lambda: None
    app._start_update_scheduler = lambda: None
    app.start()
    assert app._auto_switch_timer is not None and app._auto_switch_timer.daemon is True
    app.on_quit()
    assert all(t.cancelled for t in timers)


def test_clash_heal_execute_gates_cycle_system_proxy(monkeypatch):
    import campus_resilience_windows as native
    app = _app(clash_auto_proxy=True, allow_manual_proxy_recovery=False)
    monkeypatch.setattr(tray.os, "name", "nt")
    cycled = []
    monkeypatch.setattr(native, "cycle_system_proxy", lambda *a, **kw: cycled.append(True) or True)
    plan = SimpleNamespace(actions=["toggle_system_proxy"])

    assert app._clash_heal_execute(plan, endpoint_ok=True) is False
    app.update_config({"allow_manual_proxy_recovery": True})
    assert app._clash_heal_execute(plan, endpoint_ok=False) is False
    assert app._clash_heal_execute(plan, endpoint_ok=True) is True
    assert app._clash_heal_execute(plan, endpoint_ok=True) is False  # cooldown
    assert cycled == [True]


def test_verify_lifeline_paths_clears_uu_verified_path_on_route_switch(monkeypatch):
    app = _app()
    primary = SimpleNamespace(role="ethernet", source_ip="10.0.0.1")
    app._build_path_verifier = lambda: SimpleNamespace(
        verify=lambda req: SimpleNamespace(reliability=tray.engine.PATH_OK, allows_recovery=True))

    @contextmanager
    def fake_session():
        yield SimpleNamespace()

    monkeypatch.setattr(tray, "direct_session", fake_session)
    monkeypatch.setattr(tray, "verify_internet", lambda *a, **kw: (True, "ok"))
    result = app._verify_lifeline_paths(primary, None, on_routes=lambda *a: True)
    assert result is True
    assert app._uu_verified_path is None


def test_lifeline_tick_ignores_untrusted_snapshot(monkeypatch):
    app = _app(lifeline_enabled=True)
    app._lifeline_next = 0.0
    untrusted_snap = SimpleNamespace(ethernet=object(), wifi=object())
    app._observe_snapshot = lambda now: SimpleNamespace(
        trusted=False, usable_snapshot=None, snapshot=untrusted_snap)
    seen = []
    monkeypatch.setattr(tray, "path_request_from_snapshot",
                        lambda snap, role, generation=0: seen.append((snap, role)) or None)
    app._verify_lifeline_paths = lambda *a, **kw: True

    class _SyncThread:
        def __init__(self, target, **kw):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(tray.threading, "Thread", _SyncThread)
    app._lifeline_tick()
    assert seen == []


def test_thread_start_failure_rolls_back_busy_flags(monkeypatch):
    app = _app()

    class _BoomThread:
        def __init__(self, **kw):
            pass

        def start(self):
            raise RuntimeError("boom")

    monkeypatch.setattr(tray.threading, "Thread", _BoomThread)
    cancelled = []
    app.dual_path = SimpleNamespace(
        cancel_verifications=lambda reqs: cancelled.append(reqs),
        status=lambda: SimpleNamespace(network_epoch=1, active_path="wifi"),
        build_recheck=lambda role: lambda: True,
    )
    app._verify_paths_async([SimpleNamespace(role="wifi")])
    assert not app._verify_path_busy.is_set()
    assert len(cancelled) == 1

    app._uu_recovery_async(SimpleNamespace(network_epoch=1, active_path="wifi"),
                           SimpleNamespace(allows_recovery=True))
    assert not app._uu_recovery_busy.is_set()

    app._manual_uu_restart_async()
    assert not app._manual_uu_busy.is_set()

    app._remote_ops = object()
    app.remote = SimpleNamespace(probe_due=lambda now: True, poll=lambda now: None)
    app._remote_poll(10.0)
    assert not app._remote_probe_busy.is_set()

    app._lifeline_next = 0.0
    app._lifeline_tick()
    assert not app._lifeline_busy.is_set()
    assert not app._repair_busy.is_set()


def test_uu_tier2_restart_relaunches_on_partial_kill_and_respects_direct_ok(monkeypatch):
    monkeypatch.setattr(tray, "_REAL_SLEEP", lambda _s: None)
    app = _app()
    from campus_remote_app import discover
    from tests.fakes import FakeRemoteAppOps

    ops = FakeRemoteAppOps(
        processes=[
            {"pid": 101, "process_name": "GameViewer", "path": "C:\\UU\\GameViewer.exe"},
            {"pid": 102, "process_name": "GameViewerServer", "path": "C:\\UU\\GameViewerServer.exe"},
        ],
        run_entries=[{"command": "C:\\UU\\GameViewer.exe --auto-run"}],
    )
    status = discover(ops)
    assert app._uu_tier2_restart(ops, status, direct_ok=False) is False

    ops2 = FakeRemoteAppOps(
        processes=[
            {"pid": 101, "process_name": "GameViewer", "path": "C:\\UU\\GameViewer.exe"},
            {"pid": 102, "process_name": "GameViewerServer", "path": "C:\\UU\\GameViewerServer.exe"},
        ],
        run_entries=[{"command": "C:\\UU\\GameViewer.exe --auto-run"}],
    )
    orig_kill = ops2.kill
    ops2.kill = lambda pid: orig_kill(pid) if pid == 101 else False
    status2 = discover(ops2)
    assert app._uu_tier2_restart(ops2, status2, direct_ok=True) is False
    assert ops2.killed == [101]
    assert ops2.launched == ["C:\\UU\\GameViewer.exe --auto-run"]
