from campus_manual_proxy_guard import ManualProxyGuard


def _guard(tmp_path, *, app=True):
    windows = {"ProxyEnable": {"value": 1, "type": 4},
               "ProxyServer": {"value": "127.0.0.1:7897", "type": 1}}
    live = {"online": False}
    changes = []

    def toggle(enabled):
        changes.append(enabled)
        windows["ProxyEnable"] = {"value": enabled, "type": 4}

    guard = ManualProxyGuard(tmp_path / "proxy.json", lambda: dict(windows), toggle,
                             lambda _endpoint: live["online"], lambda: app, lambda _line: None)
    return guard, windows, live, changes


def test_proxy_requires_confirmed_failure_and_restores_when_recovers(tmp_path):
    guard, _, live, changes = _guard(tmp_path)
    assert [guard.tick(allowed=True) for _ in range(3)] == [
        "unavailable", "unavailable", "temporarily_disabled"]
    live["online"] = True
    assert [guard.tick(allowed=True) for _ in range(3)] == [
        "temporarily_disabled", "temporarily_disabled", "restored"]
    assert changes == [0, 1]


def test_proxy_does_not_overwrite_a_manual_edit(tmp_path):
    guard, windows, _, changes = _guard(tmp_path)
    for _ in range(3):
        guard.tick(allowed=True)
    windows["ProxyServer"] = {"value": "127.0.0.1:9999", "type": 1}
    assert guard.tick(allowed=True) == "settings_changed"
    assert changes == [0]


def test_proxy_rolls_back_when_application_still_fails(tmp_path):
    guard, _, _, changes = _guard(tmp_path, app=False)
    for _ in range(3):
        assert guard.tick(allowed=True) == "unavailable"
    assert changes == [0, 1]


def test_pac_and_absent_consent_prevent_mutation(tmp_path):
    guard, windows, _, changes = _guard(tmp_path)
    for _ in range(4):
        assert guard.tick(allowed=False) == "unavailable"
    windows["AutoConfigURL"] = {"value": "http://example.invalid/proxy.pac", "type": 1}
    for _ in range(4):
        assert guard.tick(allowed=True) == "unsupported"
    assert not changes
