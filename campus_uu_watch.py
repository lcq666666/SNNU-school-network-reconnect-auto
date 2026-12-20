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


def evidence(*, details=None):
    """Count established sockets, never interpret a UDP binding as a session."""
    raw_lines = [line for line in _windows_output("tasklist.exe", "/FO", "CSV", "/NH").splitlines()
                 if line.strip()]
    rows = list(csv.reader(raw_lines))
    if not rows or any(len(r) < 2 or not r[1].isdigit() for r in rows):
        raise ValueError("tasklist")
    names = {r[1]: r[0].lower() for r in rows}
    clients = {int(pid) for pid, name in names.items() if name in CLIENTS}
    if details is not None:
        details.update(servers={int(pid) for pid, name in names.items() if name == "gameviewerserver.exe"},
                       closing=[], channels=[], tcp=False, pending=False)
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
        if details is not None:
            if f[3] == "ESTABLISHED":
                details["tcp"] = True
            if name.startswith(FAMILY_PREFIXES):
                if f[3] == "CLOSE_WAIT":
                    details["closing"].append((f[1], f[2], f[4]))
                elif f[3] in ("SYN_SENT", "SYN_RECEIVED"):
                    details["pending"] = True
                elif f[3] == "ESTABLISHED" and name in CLIENTS and _external(f[2].rsplit(":", 1)[0].strip("[]")):
                    details["channels"].append((f[1], f[2]))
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
        self.monitor = None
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
                self.warned = False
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
        def stop(reason):
            app.log.info("[UU复核] 未唤起：%s", reason)
            return False

        with self.lock:
            if self.sent is not None:
                return stop("本轮已请求，等待稳定确认")
            if sustained and (self.since is None or self.clock() - self.since < 60):
                return stop("持续无外连不足 60 秒")
            if self.monitor is not None and self.monitor.previous is not None and not self.monitor.ready():
                return stop("缺少连续 120 秒的双端静默证据")
            guard = app._get_restart_guard()
            if not guard.allow()[0]:
                return stop("处于冷却期")
            if not app.get_config().get("remote_restart_enabled") or app._cancelled():
                return stop("未授权或守护已暂停")
            ops = app._get_remote_app_ops()
            status = discover(ops)
            command = safe_command(status)
            if status.error or not command or not status.user_processes:
                return stop("缺少可信启动入口、进程或服务信息")
            result = recheck()
            if (result[0] if isinstance(result, tuple) else result) is not True:
                return stop("出口变化或接口复核未通过")
            if self.monitor is not None and self.monitor.previous is not None:
                from campus_route_safety import quiet_probe
                if not app.get_config().get("remote_guard") or not app.remote:
                    return stop("远控保护不可用")
                probe = app.remote.ops.probe()
                prior = self.monitor.previous
                if (self.monitor.refresh(app) is not False or not self.monitor.ready()
                        or not prior or self.monitor.previous.identity != prior.identity):
                    return stop("会话活动或采样变化")
            snapshot = evidence()
            pids, client, background, other, udp = snapshot
            app.log.info("[UU复核] 客户端=%d 服务443=%d 其他外连=%d UDP绑定=%d",
                         client, background, other, udp)
            if self.monitor is not None and (background or not quiet_probe(probe, snapshot)
                    or not app.get_config().get("remote_guard")):
                return stop("保护远控通道或采样不完整")
            if (client or other or background > 1 or app._cancelled()
                    or not app.get_config().get("remote_restart_enabled")
                    or pids != {p.pid for p in status.user_processes}):
                return stop("连接、进程或开关发生变化")
            if not ops.launch(command):
                app.notify("UU 唤起失败", "已保留原进程，请核实远控状态。")
                return stop("启动请求失败")
            guard.mark()
            self.sent = self.clock()
            app.log.info("[UU复核] 已请求无清退唤起，等待客户端外连")
            return True
