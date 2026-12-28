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
            if not app.get_config().get("remote_restart_enabled", True) or app._cancelled():
                return stop("未授权或守护已暂停")
            ops = app._get_remote_app_ops()
            status = discover(ops)
            command = safe_command(status)
            if status.error or not command or not status.user_processes:
                return stop("缺少可信启动入口、进程或服务信息")
            result = recheck()
            if (result[0] if isinstance(result, tuple) else result) is not True:
                return stop("出口变化或接口复核未通过")
            # R09：非在线守护路径 monitor 可能从未采样（previous=None），
            # 旧代码只在有旧样本时定义 probe/quiet_probe，随后却无条件
            # 使用，未定义变量直接崩掉唤起。远控探针与旧样本无关，
            # 有 monitor 就必须取；静默窗口复核仍只在有旧样本时做。
            probe = None
            if self.monitor is not None:
                remote = getattr(app, "remote", None)
                if not app.get_config().get("remote_guard") or not remote:
                    return stop("远控保护不可用")
                probe = remote.ops.probe()
                if self.monitor.previous is not None:
                    prior = self.monitor.previous
                    if (self.monitor.refresh(app) is not False or not self.monitor.ready()
                            or not prior or self.monitor.previous.identity != prior.identity):
                        return stop("会话活动或采样变化")
            snapshot = evidence()
            pids, client, background, other, udp = snapshot
            app.log.info("[UU复核] 客户端=%d 服务443=%d 其他外连=%d UDP绑定=%d",
                         client, background, other, udp)
            if self.monitor is not None:
                from campus_route_safety import quiet_probe
                if (background or not quiet_probe(probe, snapshot)
                        or not app.get_config().get("remote_guard")):
                    return stop("保护远控通道或采样不完整")
            if (client or other or background > 1 or app._cancelled()
                    or not app.get_config().get("remote_restart_enabled", True)
                    or pids != {p.pid for p in status.user_processes}):
                return stop("连接、进程或开关发生变化")
            if not ops.launch(command):
                app.notify("UU 唤起失败", "已保留原进程，请核实远控状态。")
                return stop("启动请求失败")
            guard.mark()
            self.sent = self.clock()
            app.log.info("[UU复核] 已请求无清退唤起，等待客户端外连")
            return True


# --------------------------------------------------------------------------- #
# 恢复成功后 UU 健康检查：总外连为 0 时重启 GameViewerService（本地自包含）
#
# 与 Wake（无清退唤起用户态进程）互补：Wake 管「客户端无外连但服务后台还在」，
# 本策略只管更重的形态——恢复事件后宽限期满，GameViewer 全族（客户端 +
# 服务 443 + 其他）外连**总数为 0**，即 UU 整体离线。此时仅唤起用户态
# 无效，重启 Windows 服务 GameViewerService 才能让 Server/Healthd 重建连接。
# 全部在本机触发：不依赖远控会话、不依赖远程指令；触发源只有本机记录的
# 「断网 → 恢复成功」事件（note_recovery），开机即在线 / 持续在线不触发。
# --------------------------------------------------------------------------- #

#: 服务重启限频：30 分钟至多 1 次（失败尝试同样计入，防反复重启 / 反复报警）。
SERVICE_RESTART_COOLDOWN = 1800.0
SERVICE_RESTART_COOLDOWN_MIN = 1800.0
SERVICE_RESTART_COOLDOWN_MAX = 86400.0
#: 恢复成功后先给 UU / Wake 自行重连的宽限期（秒），满期仍为 0 连接才动手。
SERVICE_HEALTH_DELAY = 75.0
#: 双采样确认间隔（秒）：两次采样总外连都为 0 才重启，防瞬时采样误判。
SERVICE_HEALTH_CONFIRM_DELAY = 10.0
#: 重启后验证连接恢复的轮询次数与间隔（秒）。
SERVICE_VERIFY_ATTEMPTS = 6
SERVICE_VERIFY_INTERVAL = 5.0


def clamp_service_cooldown(value):
    """限幅服务重启冷却到 1800..86400 秒；非法值回退默认 1800。

    下限即 30 分钟：配置只能拉长间隔，不能把限频压没。
    """
    if isinstance(value, bool):
        return SERVICE_RESTART_COOLDOWN
    try:
        number = float(value)
    except (TypeError, ValueError):
        return SERVICE_RESTART_COOLDOWN
    if number != number or number in (float("inf"), float("-inf")):
        return SERVICE_RESTART_COOLDOWN
    return min(SERVICE_RESTART_COOLDOWN_MAX,
               max(SERVICE_RESTART_COOLDOWN_MIN, number))


def _sc_runner(args):
    """真实执行 ``sc.exe``（固定服务名、无 shell）；返回 ``(rc, stdout)``。"""
    import os
    import subprocess

    root = os.environ.get("SystemRoot") or r"C:\Windows"
    exe = ntpath.join(root, "System32", "sc.exe")
    kwargs = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    done = subprocess.run([exe, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=30, **kwargs)
    return done.returncode, done.stdout.decode("mbcs", "replace")


def _service_state(output):
    """从 ``sc query`` 输出解析 STATE 数字（1=STOPPED … 4=RUNNING）。"""
    for line in str(output or "").splitlines():
        if "STATE" in line and ":" in line:
            for token in line.split(":", 1)[1].split():
                if token.isdigit():
                    return int(token)
    return None


def restart_gameviewer_service(*, runner=None, sleep=time.sleep,
                               poll_attempts=20, poll_interval=1.0):
    """重启 ``GameViewerService`` 并确认回到 RUNNING；返回 ``(ok, detail)``。

    只用固定服务名经 ``sc.exe`` stop/start，不拼 shell、不弹 UAC：托盘以
    管理员运行或服务 ACL 允许时直接成功；权限不足时如实返回失败，由上层
    报警留日志（绝不反复弹提权框）。服务不存在 / 已禁用同样如实失败。
    """
    from campus_remote_app import GAMEVIEWER_SERVICE

    run = runner or _sc_runner

    def query():
        rc, out = run(["query", GAMEVIEWER_SERVICE])
        return rc, _service_state(out), out

    try:
        rc, state, _out = query()
        if rc != 0 or state is None:
            return False, "查询 %s 失败（sc rc=%s）" % (GAMEVIEWER_SERVICE, rc)
        if state != 1:  # 非 STOPPED：先停，并等它真的停下再启动
            rc, _out = run(["stop", GAMEVIEWER_SERVICE])
            if rc not in (0, 1062):  # 1062 = 服务未运行
                return False, "停止 %s 失败（sc rc=%s，可能需要管理员权限）" % (
                    GAMEVIEWER_SERVICE, rc)
            for _ in range(poll_attempts):
                sleep(poll_interval)
                _rc, state, _out = query()
                if state == 1:
                    break
            else:
                return False, "%s 停止超时（STATE=%s）" % (GAMEVIEWER_SERVICE, state)
        rc, _out = run(["start", GAMEVIEWER_SERVICE])
        if rc not in (0, 1056):  # 1056 = 已在运行
            return False, "启动 %s 失败（sc rc=%s，可能需要管理员权限）" % (
                GAMEVIEWER_SERVICE, rc)
        for _ in range(poll_attempts):
            _rc, state, _out = query()
            if state == 4:
                return True, "%s 已重启并回到 Running" % GAMEVIEWER_SERVICE
            sleep(poll_interval)
        return False, "%s 启动后未回到 Running（STATE=%s）" % (
            GAMEVIEWER_SERVICE, state)
    except Exception as exc:  # noqa: BLE001 - 执行层不可信，如实报告
        return False, "重启 %s 异常（%s）" % (GAMEVIEWER_SERVICE, type(exc).__name__)


class ServiceHealth:
    """恢复事件后的一次性 UU 健康检查（限频、双采样、重启后验证）。

    生命周期：本机确认「断网 → 恢复成功」时 :meth:`note_recovery` 武装一次
    检查；宽限期满后 :meth:`run_due` 执行且只执行一次（下一次恢复事件
    重新武装）。没有恢复事件绝不检查、绝不重启——开机在线、持续在线时
    UU 空闲 0 客户端连接是正常形态，不归本策略管。
    """

    def __init__(self, clock=time.monotonic, *, delay=SERVICE_HEALTH_DELAY,
                 confirm_delay=SERVICE_HEALTH_CONFIRM_DELAY,
                 verify_attempts=SERVICE_VERIFY_ATTEMPTS,
                 verify_interval=SERVICE_VERIFY_INTERVAL,
                 sleep=time.sleep, evidence_fn=None, restart_fn=None):
        self.clock = clock
        self.delay = float(delay)
        self.confirm_delay = float(confirm_delay)
        self.verify_attempts = int(verify_attempts)
        self.verify_interval = float(verify_interval)
        self.sleep = sleep
        self._evidence_fn = evidence_fn
        self._restart_fn = restart_fn
        self.lock = threading.Lock()
        self._due_at = None
        self._running = False
        self.last_restart_at = None

    # -- 武装 / 到期 ---------------------------------------------------- #
    def note_recovery(self):
        """记录一次本机恢复成功事件，武装宽限期后的一次健康检查。

        已武装时保留更早的到期时刻：网络抖动连环恢复不无限推迟检查。
        """
        with self.lock:
            due = self.clock() + self.delay
            if self._due_at is None or due < self._due_at:
                self._due_at = due
            return self._due_at

    def seconds_until_due(self):
        with self.lock:
            if self._due_at is None:
                return None
            return max(0.0, self._due_at - self.clock())

    def run_due(self, app):
        """到期才执行一次检查；未武装 / 未到期零副作用返回 ``False``。"""
        with self.lock:
            if self._due_at is None or self.clock() < self._due_at:
                return False
            self._due_at = None  # 一次恢复事件只查一次，先消费再检查
        return self._check(app)

    # -- 检查与重启 ----------------------------------------------------- #
    def _sample(self):
        fn = self._evidence_fn or evidence
        pids, client, background, other, _udp = fn()
        return set(pids), int(client) + int(background) + int(other)

    def _check(self, app):
        def stop(reason):
            app.log.info("[UU健康] 未重启服务：%s", reason)
            return False

        config = app.get_config() or {}
        if config.get("uu_service_health_enabled", True) is False:
            return stop("开关已关闭（uu_service_health_enabled=False）")
        cancelled = getattr(app, "_cancelled", None)
        if callable(cancelled) and cancelled():
            return stop("守护已暂停")
        cooldown = clamp_service_cooldown(
            config.get("uu_service_restart_cooldown", SERVICE_RESTART_COOLDOWN))
        with self.lock:
            if self._running:
                return stop("已有健康检查在途")
            last = self.last_restart_at
            if last is not None and self.clock() - last < cooldown:
                return stop("限频中：距上次服务重启 %.0fs（需 ≥%.0fs）"
                            % (self.clock() - last, cooldown))
            self._running = True
        try:
            return self._check_locked(app, stop)
        finally:
            with self.lock:
                self._running = False

    def _check_locked(self, app, stop):
        try:
            pids, total = self._sample()
        except Exception as exc:  # noqa: BLE001 - 采集不可信，fail-closed
            app.log.warning("[UU健康] 连接采集失败（%s）：不重启服务",
                            type(exc).__name__)
            return False
        if not pids:
            return stop("UU 客户端未在运行（不替用户拉起已关闭的 UU）")
        if total > 0:
            app.log.info("[UU健康] GameViewer 外连=%d：UU 在线，不重启服务", total)
            return False
        # 双采样确认：宽限期后仍为 0、且确认间隔后仍为 0，才算整体离线。
        self.sleep(self.confirm_delay)
        try:
            pids2, total2 = self._sample()
        except Exception as exc:  # noqa: BLE001
            app.log.warning("[UU健康] 二次连接采集失败（%s）：不重启服务",
                            type(exc).__name__)
            return False
        if not pids2:
            return stop("确认期间 UU 客户端已退出")
        if total2 > 0:
            app.log.info("[UU健康] 确认期间 GameViewer 外连恢复为 %d：不重启服务",
                         total2)
            return False
        # 尝试即计入限频：失败也 30 分钟内不重试，防反复重启 / 反复报警。
        with self.lock:
            self.last_restart_at = self.clock()
        app.log.warning("[UU健康] 恢复后 GameViewer 外连持续为 0（离线）："
                        "重启 GameViewerService")
        restart = self._restart_fn or restart_gameviewer_service
        try:
            ok, detail = restart()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, "重启异常（%s）" % type(exc).__name__
        if not ok:
            app.log.error("[UU健康] GameViewerService 重启失败：%s", detail)
            app.notify("UU 服务重启失败",
                       "网络已恢复但 UU 仍离线，自动重启 GameViewerService "
                       "未成功（%s）。请在本机手动重启该服务或 UU 远程。" % detail)
            return False
        app.log.info("[UU健康] %s，验证连接恢复中", detail)
        for attempt in range(self.verify_attempts):
            if attempt:
                self.sleep(self.verify_interval)
            try:
                _pids, total = self._sample()
            except Exception:  # noqa: BLE001 - 验证期采集失败继续轮询
                continue
            if total > 0:
                app.log.info("[UU健康] 服务重启后 GameViewer 外连=%d：UU 已恢复",
                             total)
                return True
        app.log.error("[UU健康] GameViewerService 已重启，但 %d 次验证内 "
                      "GameViewer 外连仍为 0", self.verify_attempts)
        app.notify("UU 仍未恢复连接",
                   "已自动重启 GameViewerService，但 UU 外连仍为 0，"
                   "请在本机检查 UU 远程登录状态。")
        return False
