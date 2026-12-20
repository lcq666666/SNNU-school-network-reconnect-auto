import logging
from types import SimpleNamespace

import pytest

import campus_uu_watch as watch
from campus_remote_app import RestartGuard
from tests.fakes import FakeRemoteAppOps


def test_service_and_udp_are_not_a_client_session(monkeypatch):
    tasks = '"GameViewer.exe","100"\n"GameViewerServer.exe","200"'
    table = """TCP x 192.0.2.4:443 ESTABLISHED 200
TCP x [::ffff:127.0.0.1]:123 ESTABLISHED 100
UDP x *:* 100"""
    monkeypatch.setattr(watch, "_windows_output", lambda cmd, *a: tasks if cmd.startswith("task") else table)
    assert watch.evidence() == ({100}, 0, 1, 0, 1)
    table += "\nTCP x [2001:db8::1]:123 ESTABLISHED 100"
    assert watch.evidence()[1] == 1
    table = "TCP truncated"
    with pytest.raises(ValueError):
        watch.evidence()


@pytest.fixture
def setup(monkeypatch):
    ops = FakeRemoteAppOps(launch_spawns=False,
                           processes=[{"pid": 100, "process_name": "GameViewer"}],
                           run_entries=[{"name": "GameViewer",
                                         "command": r'"C:\UU\GameViewer.exe" --auto-run'}])
    notices = []
    now = [0]
    wake = watch.Wake(lambda: now[0])
    app = SimpleNamespace(log=logging.getLogger(), notify=lambda *a: notices.append(a),
                          _cancelled=lambda: False, _get_restart_guard=lambda: RestartGuard(0),
                          get_config=lambda: {"remote_restart_enabled": True},
                          _get_remote_app_ops=lambda: ops)
    monkeypatch.setattr(watch, "evidence", lambda: ({100}, 0, 1, 0, 1))
    wake.observe(False, app)
    yield app, wake, now, notices, ops
    assert not ops.killed


def test_long_loss_warns_once_and_rearms_only_on_client_return(setup):
    app, wake, now, notices, ops = setup
    for t in range(0, 2821, 30):
        now[0] = t
        wake.observe(False, app)
        assert wake.attempt(app, lambda: True, sustained=True) is (t == 60)
    assert len(notices) == len(ops.launched) == 1
    wake.observe(True, app)
    assert wake.sent is None
    wake.observe(False, app)
    now[0] += 60
    wake.observe(False, app)
    assert wake.attempt(app, lambda: True, sustained=True)


@pytest.mark.parametrize("snapshot", [({100}, 1, 1, 0, 4), ({100}, 1, 1, 0, 2), ({100}, 0, 2, 0, 0),
                                      ({100}, 0, 0, 1, 0), ({101}, 0, 1, 0, 1),
                                      ({100, 101}, 0, 1, 0, 1)])
def test_final_check_protects_sessions_and_changed_pid(setup, monkeypatch, snapshot):
    app, wake, now, _, ops = setup
    now[0] = 75
    wake.observe(False, app)
    monkeypatch.setattr(watch, "evidence", lambda: snapshot)
    assert not wake.attempt(app, lambda: True, sustained=True)
    assert not ops.launched


def test_unverified_network_and_probe_gap(setup):
    app, wake, now, _, ops = setup
    now[0] = 80
    wake.observe(False, app)
    assert not wake.attempt(app, lambda: (False, "offline"), sustained=True)
    wake.observe(None, app)
    now[0] += 30
    wake.observe(False, app)
    assert not wake.attempt(app, lambda: True, sustained=True)
    now[0] += 180
    wake.observe(False, app)
    assert not wake.attempt(app, lambda: True, sustained=True)
    assert not ops.launched


@pytest.mark.parametrize("command", [r"GameViewer.exe", r"C:\fakeGameViewer.exe",
                                     r"\\host\share\GameViewer.exe", r"C:\GameViewer.exe --restart"])
def test_reject_unsafe_command(command, monkeypatch):
    monkeypatch.setattr(watch, "launch_command", lambda status: command)
    assert not watch.safe_command(None)
