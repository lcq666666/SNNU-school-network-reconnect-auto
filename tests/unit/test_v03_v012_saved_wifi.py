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
