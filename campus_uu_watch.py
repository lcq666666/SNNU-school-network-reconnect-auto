"""Read-only UU evidence and a non-destructive automatic recovery policy."""
import csv
import ntpath
import threading
import time

from campus_remote_app import discover, launch_command
from campus_resilience_windows import _external, _windows_output
from campus_windows import split_command_line

CLIENTS = ("gameviewer.exe", "gameviewerlauncher.exe")
FAMILY_PREFIXES = ("gameviewer", "uuyc")
SAFE_LAUNCH_FLAGS = frozenset(("--auto-run", "--minimized", "-minimized", "--silent", "--background"))


def evidence():
    """Count established sockets, never interpret a UDP binding as a session."""
    raw_lines = [line for line in _windows_output("tasklist.exe", "/FO", "CSV", "/NH").splitlines()
                 if line.strip()]
    rows = list(csv.reader(raw_lines))
    if not rows or any(len(r) < 2 or not r[1].isdigit() for r in rows):
        raise ValueError("tasklist")
    names = {r[1]: r[0].lower() for r in rows}
    clients = {int(pid) for pid, name in names.items() if name in CLIENTS}
    client = background = other = udp = tcp_udp_rows = 0
    for line in _windows_output("netstat.exe", "-ano").splitlines():
        f = line.split()
        if not f or f[0] not in ("TCP", "UDP"):
            continue
        if len(f) != (5 if f[0] == "TCP" else 4) or not f[-1].isdigit():
            raise ValueError("netstat")
        tcp_udp_rows += 1
        name = names.get(f[-1], "")
        if f[0] == "UDP":
            udp += int(name.startswith(FAMILY_PREFIXES))
            continue
        if f[3] != "ESTABLISHED":
            continue
        host, port = f[2].rsplit(":", 1)
        if not name.startswith(FAMILY_PREFIXES) or not _external(host.strip("[]")):
            continue
        if name in CLIENTS:
            client += 1
        elif name == "gameviewerserver.exe" and port == "443":
            background += 1
        else:
            other += 1
    if not tcp_udp_rows:
        raise ValueError("incomplete connection table")
    return clients, client, background, other, udp


def safe_command(status):
    args = split_command_line(launch_command(status))
    if not args:
        return ""
    exe = args[0]
    drive = ntpath.splitdrive(exe)[0]
    basename = ntpath.basename(exe).lower()
    if (not ntpath.isabs(exe) or len(drive) != 2 or drive[1] != ":"
            or not drive[0].isalpha() or basename not in CLIENTS or '"' in exe):
        return ""
    flags = args[1:]
    if any(flag.lower() not in SAFE_LAUNCH_FLAGS for flag in flags):
        return ""
    if not flags:
        return f'"{exe}" --auto-run' if basename == "gameviewer.exe" else f'"{exe}"'
    return f'"{exe}" ' + " ".join(flags)


class Wake:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.since = self.last = self.sent = None
        self.warned = False

    def observe(self, connected, app):
        with self.lock:
            now = self.clock()
            if connected is True:
                if self.since is not None or self.sent is not None:
                    app.log.info("[UU复核] 客户端外连恢复，远端可用性待确认")
                self.since = self.sent = None
                self.warned = False
            elif connected is None:
                self.since = None
            else:
                if self.since is None or self.last is None or now - self.last > 120:
                    self.since = now
                anchor = (self.sent if (self.sent is not None and self.sent >= self.since)
                          else self.since)
                if not self.warned and now - anchor >= 120:
                    self.warned = True
                    app.log.warning("[UU复核] 持续无客户端外连，保留进程，请人工核实")
                    app.notify("UU 外连仍未恢复", "已保留远控进程，请从控制端核实会话。")
            self.last = now

    def attempt(self, app, recheck, *, sustained):
        with self.lock:
            if sustained and (self.since is None or self.clock() - self.since < 60
                              or self.sent is not None):
                return False
            guard = app._get_restart_guard()
            if not guard.allow()[0] or not app.get_config().get("remote_restart_enabled"):
                return False
            ops = app._get_remote_app_ops()
            status = discover(ops)
            command = safe_command(status)
            if status.error or not command or not status.user_processes:
                app.log.info("[UU复核] 缺少可信启动入口或用户进程，跳过")
                return False
            result = recheck()
            if (result[0] if isinstance(result, tuple) else result) is not True:
                return False
            pids, client, background, other, udp = evidence()
            app.log.info("[UU复核] 客户端=%d 服务443=%d 其他外连=%d UDP绑定=%d",
                         client, background, other, udp)
            if (client or other or background > 1 or app._cancelled()
                    or not app.get_config().get("remote_restart_enabled")
                    or pids != {p.pid for p in status.user_processes}):
                app.log.info("[UU复核] 连接、进程或开关发生变化，跳过唤起")
                return False
            if not ops.launch(command):
                app.notify("UU 唤起失败", "已保留原进程，请核实远控状态。")
                return False
            guard.mark()
            if sustained:
                self.sent = self.clock()
            app.log.info("[UU复核] 已请求无清退唤起，等待客户端外连")
            return True
