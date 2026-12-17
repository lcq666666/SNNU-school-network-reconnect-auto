from unittest.mock import Mock

from campus_saved_wifi import SavedWifi, clean_order, saved_wifi, visible_wifi, wifi_candidates


def test_legacy_config_has_no_backup_and_order_is_preserved():
    from campus_core import load_config_text
    assert clean_order(None) == []
    assert clean_order(["Phone", "", "Lab", "Phone", 99]) == ["Phone", "Lab"]
    assert not load_config_text('{"backup_wifi_profiles":["Lab"]}').unknown_keys


def test_windows_profile_order_and_ssid_mapping():
    run = Mock(side_effect=[
        (0, "    All User Profile : Custom\n    所有用户配置文件 : SNNU\n"
            "    All User Profile : Phone\n    All User Profile : Old"),
        (0, "SSID 1 : Phone\nSSID 2 : Office\nSSID 3 : SNNU\n    BSSID 1 : 00:00:00"),
        (0, 'SSID name : "Phone"'),
        (0, 'SSID 名称 : "Office"'),
        (0, 'SSID name : "No longer here"'),
    ])
    saved = saved_wifi(run, "WLAN")
    nearby = visible_wifi(run, "WLAN")
    assert list(wifi_candidates(["Phone", "Missing", "SNNU", "Custom", "Old"], saved,
                                nearby, run, "WLAN", "SNNU")) == [
        SavedWifi("Phone", "Phone"), SavedWifi("Custom", "Office")]
    assert all("key=clear" not in args[0] for args, _ in run.call_args_list)


def test_failed_scan_preserves_unknown():
    assert visible_wifi(Mock(return_value=(1, "")), "WLAN") is None


def test_active_remote_blocks_wireless_failback(monkeypatch):
    from types import SimpleNamespace as NS
    import campus_reconnect_tray as tray
    from campus_remote import ACTIVITY_ACTIVE

    no_switch = Mock(side_effect=AssertionError("must not inspect or switch Wi-Fi"))
    monkeypatch.setattr(tray.engine, "wifi_interfaces", no_switch)
    status = NS(activity=ACTIVITY_ACTIVE, sensitive=True, at=100)
    app = NS(get_config=lambda: {"backup_wifi_profiles": ["Phone"],
                                 "auto_switch_authorized": True,
                                 "failover_mode": "AUTO", "remote_guard": True},
             _cancelled=lambda: False, remote=NS(status=lambda: status))
    tray.TrayApp._maybe_return_to_campus_wifi(app)
    no_switch.assert_not_called()


def test_disabled_network_preserves_order_but_does_not_join():
    from campus_saved_wifi import enabled_profiles
    cfg = {"backup_wifi_profiles": ["Phone", "Lab", "Travel"], "backup_wifi_disabled": ["Lab"]}
    assert enabled_profiles(cfg) == ["Phone", "Travel"]
    assert cfg["backup_wifi_profiles"] == ["Phone", "Lab", "Travel"]
