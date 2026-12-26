"""Independent per-user Windows task guard for CampusReconnect.

The normal tray process owns network recovery.  This module owns only the
out-of-process liveness contract: a scheduled ``--guard`` process watches a
heartbeat and starts the tray again when it crashes or stops servicing its
worker loop.  All state is deliberately stored below ``%LOCALAPPDATA%`` and
contains no credentials.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence
from xml.etree import ElementTree as ET

from campus_install import atomic_json, data_directory

TASK_NAME = "CampusReconnect.Guard"
HEARTBEAT_FILE = "guard-heartbeat.json"
GUARD_POLL_SECONDS = 15.0
GUARD_STALE_SECONDS = 45.0
GUARD_RESTART_LIMIT = 3
GUARD_RESTART_WINDOW = 600.0
#: 拉起后宽限期：新实例冷启动（解包/Qt/凭据）实测可达 70 秒以上才写首个
#: 心跳；宽限期内不重复拉起，避免重复实例撞单实例互斥体空转。
GUARD_LAUNCH_GRACE_SECONDS = 120.0
#: 活进程心跳陈旧上限：降级工况一轮可串行叠加多个 25 秒 PowerShell 超时，
#: 进展触点仍可能覆盖不到（2026-12-26 13:29 实测心跳陈旧 68.5 秒被杀活
#: 进程）。判死前复核进程存活：活着只告警不杀，心跳陈旧超过本上限才
#: retire+拉起，保留真卡死恢复（最迟约本上限 + 轮询间隔）。
GUARD_ALIVE_STALE_LIMIT_SECONDS = 600.0
BOOT_EPOCH_TOLERANCE_SECONDS = 15.0
HEARTBEAT_FUTURE_SKEW_SECONDS = 5.0


@dataclass(frozen=True)
class GuardStatus:
    ok: bool
    action: str
    detail: str
    restart_count: int = 0


def heartbeat_path(path: Path | None = None) -> Path:
    return Path(path) if path is not None else data_directory() / HEARTBEAT_FILE


def _system_uptime_seconds() -> float:
    if os.name == "nt":
        try:
            import ctypes
            return float(ctypes.windll.kernel32.GetTickCount64()) / 1000.0
        except (AttributeError, OSError, TypeError):
            pass
    return max(0.0, float(time.monotonic()))


def current_boot_epoch() -> float:
    """Return the calculated wall-clock boot epoch in seconds."""
    return time.time() - _system_uptime_seconds()


def current_boot_id() -> int:
    """Return a process-independent marker that changes after Windows reboot."""
    # Process start times differ by milliseconds, so use a minute bucket of
    # the calculated boot epoch rather than the current monotonic tick.
    return int(current_boot_epoch() // 60)


def write_heartbeat(path: Path | None = None, *, active: bool = True,
                    pid: int | None = None, version: str = "",
                    now: float | None = None,
                    boot_id: int | None = None) -> None:
    """Atomically write a redacted liveness record."""
    target = heartbeat_path(path)
    record = {
        "active": bool(active),
        "pid": int(pid if pid is not None else os.getpid()),
        "version": str(version or ""),
        "updated_at": float(time.time() if now is None else now),
    }
    if boot_id is None:
        epoch = current_boot_epoch()
        record["boot_id"] = int(epoch // 60)
        record["boot_epoch"] = epoch
    else:
        record["boot_id"] = int(boot_id)
    if os.name == "nt" and pid is None and getattr(sys, "frozen", False):
        kernel = _process_kernel()
        created = _process_created(kernel, kernel.GetCurrentProcess())
        if created is not None:
            record["process_created"] = created
    atomic_json(target, record)


def read_heartbeat(path: Path | None = None) -> dict:
    target = heartbeat_path(path)
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def heartbeat_age(record: Mapping[str, object], *, now: float | None = None) -> float | None:
    stamp = record.get("updated_at")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    stamp_f = float(stamp)
    current = time.time() if now is None else float(now)
    if not math.isfinite(stamp_f) or not math.isfinite(current):
        return None
    delta = current - stamp_f
    if not math.isfinite(delta) or delta < -HEARTBEAT_FUTURE_SKEW_SECONDS:
        return None
    return max(0.0, delta)


def build_main_command(executable: Path | None = None, *, frozen: bool | None = None,
                       script: Path | None = None) -> list[str]:
    """Build a source or frozen tray command without shell interpretation."""
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else bool(frozen)
    if frozen:
        return [str(Path(executable or sys.executable).resolve()), "--background"]
    interpreter = Path(sys.executable)
    pythonw = interpreter.with_name("pythonw.exe")
    return [str(pythonw if pythonw.exists() else interpreter),
            str(Path(script or __file__).with_name("campus_reconnect_tray.py")),
            "--background"]


def build_guard_command(executable: Path | None = None, *, frozen: bool | None = None,
                        script: Path | None = None) -> list[str]:
    command = build_main_command(executable, frozen=frozen, script=script)
    # The guard is the same executable/script in a separate process.  Replace
    # the tray's background flag rather than appending duplicate switches.
    if "--background" in command:
        command.remove("--background")
    command.append("--guard")
    return command


def _task_run(args: Sequence[str], **kwargs):
    return subprocess.run(args, capture_output=True, text=True, errors="replace", check=False,
                          timeout=15,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                          **kwargs)


def register_task(executable: Path | None = None, *, run: Callable = _task_run,
                  task_name: str = TASK_NAME, frozen: bool | None = None,
                  script: Path | None = None) -> GuardStatus:
    """Register an ONLOGON per-user task; no administrator elevation is needed."""
    if os.name != "nt":
        return GuardStatus(False, "unsupported", "非 Windows 环境，跳过任务计划守护")
    identity = run(["whoami.exe", "/user", "/fo", "csv", "/nh"])
    sid = re.search(r"\bS-1-(?:\d+-)*\d+\b", identity.stdout or "")
    if identity.returncode != 0 or sid is None:
        return GuardStatus(False, "identity_failed", "未能确认守护任务的 Windows 用户")
    command = build_guard_command(executable, frozen=frozen, script=script)
    task = ET.Element("Task", xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task",
                      version="1.2")
    trigger = ET.SubElement(ET.SubElement(task, "Triggers"), "LogonTrigger")
    # Some scheduler failures are not retried after an on-demand start.
    # Repeating the logon trigger also recovers a stopped guard in that session.
    repetition = ET.SubElement(trigger, "Repetition")
    ET.SubElement(repetition, "Interval").text = "PT5M"
    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", id="CurrentUser")
    ET.SubElement(trigger, "UserId").text = sid.group()
    ET.SubElement(principal, "UserId").text = sid.group()
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, "Settings")
    for key, value in (("MultipleInstancesPolicy", "IgnoreNew"),
                       ("DisallowStartIfOnBatteries", "false"),
                       ("StopIfGoingOnBatteries", "false"), ("ExecutionTimeLimit", "PT0S")):
        ET.SubElement(settings, key).text = value
    restart = ET.SubElement(settings, "RestartOnFailure")
    ET.SubElement(restart, "Interval").text = "PT1M"
    ET.SubElement(restart, "Count").text = "3"
    action = ET.SubElement(ET.SubElement(task, "Actions", Context="CurrentUser"), "Exec")
    ET.SubElement(action, "Command").text = command[0]
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(command[1:])
    with tempfile.TemporaryDirectory() as directory:
        xml_path = Path(directory) / "guard.xml"
        ET.ElementTree(task).write(xml_path, encoding="utf-16", xml_declaration=True)
        result = run(["schtasks.exe", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F"])
    if result.returncode != 0:
        detail = " ".join((result.stderr or result.stdout or "").split())[:240]
        return GuardStatus(False, "register_failed", "任务计划注册失败（退出码 %s） %s"
                           % (result.returncode, detail))
    check = run(["schtasks.exe", "/Query", "/TN", task_name])
    if check.returncode != 0:
        return GuardStatus(False, "verify_failed", "任务计划已提交，但回查失败（退出码 %s）"
                           % check.returncode)
    started = run(["schtasks.exe", "/Run", "/TN", task_name])
    if started.returncode != 0:
        return GuardStatus(False, "start_failed", "已注册独立守护，但未能立即启动")
    return GuardStatus(True, "registered", "独立任务计划守护已启用")


def unregister_task(*, run: Callable = _task_run, task_name: str = TASK_NAME) -> GuardStatus:
    if os.name != "nt":
        return GuardStatus(True, "skipped", "非 Windows 环境，跳过任务计划清理")
    result = run(["schtasks.exe", "/Delete", "/TN", task_name, "/F"])
    if result.returncode not in (0, 1):
        return GuardStatus(False, "unregister_failed", "任务计划清理失败（退出码 %s）" % result.returncode)
    return GuardStatus(True, "unregistered", "独立任务计划守护已清理")


class GuardSupervisor:
    """Bounded stale-heartbeat recovery, injectable for deterministic tests."""

    def __init__(self, launch: Callable[[], object], *, heartbeat: Path | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep,
                 stale_after: float = GUARD_STALE_SECONDS,
                 max_restarts: int = GUARD_RESTART_LIMIT,
                 restart_window: float = GUARD_RESTART_WINDOW,
                 launch_grace: float = GUARD_LAUNCH_GRACE_SECONDS,
                 boot_id: int | None = None,
                 retire: Callable[[Mapping[str, object]], bool] | None = None,
                 alive_check: Callable[[Mapping[str, object]], bool] | None = None,
                 alive_stale_limit: float = GUARD_ALIVE_STALE_LIMIT_SECONDS,
                 log: Callable[[str], None] | None = None):
        self.launch = launch
        self.heartbeat = heartbeat_path(heartbeat)
        self.clock = clock
        self.sleep = sleep
        self.stale_after = float(stale_after)
        self.max_restarts = int(max_restarts)
        self.restart_window = float(restart_window)
        self.launch_grace = float(launch_grace)
        self._last_launch_at: float | None = None
        if boot_id is None:
            self.boot_epoch: float | None = current_boot_epoch()
            self.boot_id = int(self.boot_epoch // 60)
        else:
            self.boot_epoch = None
            self.boot_id = int(boot_id)
        self.retire = retire
        self.alive_check = alive_check
        self.alive_stale_limit = float(alive_stale_limit)
        self._alive_stale_pid: object = None
        self.log = log or (lambda message: None)
        self.restarts: list[float] = []

    def _same_boot(self, record: Mapping[str, object]) -> bool:
        stopped_boot = record.get("boot_id")
        if stopped_boot is None:
            return True
        if isinstance(stopped_boot, bool) or not isinstance(stopped_boot, int):
            return False
        if stopped_boot == self.boot_id:
            return True
        stopped_epoch = record.get("boot_epoch")
        if (self.boot_epoch is not None and not isinstance(stopped_epoch, bool)
                and isinstance(stopped_epoch, (int, float))
                and math.isfinite(float(stopped_epoch))):
            # Tolerate small NTP clock steps that cross a 60-second bucket boundary.
            return abs(float(stopped_epoch) - self.boot_epoch) <= BOOT_EPOCH_TOLERANCE_SECONDS
        return False

    def check_once(self) -> GuardStatus:
        now = self.clock()
        record = read_heartbeat(self.heartbeat)
        age = heartbeat_age(record, now=now)
        same_boot = self._same_boot(record)
        if record.get("active") is False and age is not None and same_boot:
            return GuardStatus(True, "stopped", "主程序由用户正常退出")
        if same_boot and record.get("active") is True and age is not None and age <= self.stale_after:
            return GuardStatus(True, "healthy", "主程序心跳正常")
        if (self._last_launch_at is not None
                and now - self._last_launch_at < self.launch_grace):
            return GuardStatus(True, "starting",
                               "主程序启动宽限期内，等待心跳恢复",
                               len(self.restarts))
        if (self.alive_check is not None and same_boot
                and record.get("active") is True and age is not None
                and age <= self.alive_stale_limit):
            try:
                alive = bool(self.alive_check(record))
            except Exception:
                alive = False
            if alive:
                if self._alive_stale_pid != record.get("pid"):
                    self._alive_stale_pid = record.get("pid")
                    self.log(
                        "守护复核：主程序进程仍存活但心跳陈旧 %.0f 秒，"
                        "暂不拉起（陈旧上限 %.0f 秒）"
                        % (age, self.alive_stale_limit))
                return GuardStatus(
                    True, "alive_stale",
                    "主程序进程仍存活，心跳陈旧 %.0f 秒，暂不拉起" % age,
                    len(self.restarts))
        self._alive_stale_pid = None
        self.restarts = [stamp for stamp in self.restarts
                         if now - stamp < self.restart_window]
        if len(self.restarts) >= self.max_restarts:
            return GuardStatus(False, "restart_limited", "主程序持续失联，已达到守护拉起上限",
                               len(self.restarts))
        try:
            if (self.retire is not None and record.get("active") is True and same_boot
                    and not self.retire(record)):
                return GuardStatus(False, "previous_instance_unconfirmed",
                                   "旧助手进程尚未确认退出", len(self.restarts))
            self.restarts.append(now)
            self.launch()
            self._last_launch_at = now
        except Exception as exc:  # guard must keep running after a failed launch
            self.log("守护拉起主程序失败（%s）" % type(exc).__name__)
            return GuardStatus(False, "launch_failed", "主程序拉起失败（%s）" % type(exc).__name__,
                               len(self.restarts))
        self.log("守护已拉起主程序（第 %d 次）" % len(self.restarts))
        return GuardStatus(True, "launched", "已拉起主程序，等待心跳恢复", len(self.restarts))

    def run(self, *, stop: Callable[[], bool] | None = None,
            interval: float = GUARD_POLL_SECONDS) -> None:
        stop = stop or (lambda: False)
        while not stop():
            self.check_once()
            self.sleep(float(interval))


def _process_kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "GetCurrentProcess": (wintypes.HANDLE, []),
        "OpenProcess": (wintypes.HANDLE, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]),
        "GetProcessTimes": (wintypes.BOOL, [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4),
        "QueryFullProcessImageNameW": (
            wintypes.BOOL, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                           ctypes.POINTER(wintypes.DWORD)]),
        "WaitForSingleObject": (wintypes.DWORD, [wintypes.HANDLE, wintypes.DWORD]),
        "TerminateProcess": (wintypes.BOOL, [wintypes.HANDLE, wintypes.UINT]),
        "CloseHandle": (wintypes.BOOL, [wintypes.HANDLE]),
    }
    for name, (result, arguments) in signatures.items():
        fn = getattr(kernel, name)
        fn.restype, fn.argtypes = result, arguments
    return kernel


def _process_created(kernel, handle):
    created, exited, cpu_kernel, cpu_user = (wintypes.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                  ctypes.byref(cpu_kernel), ctypes.byref(cpu_user)):
        return None
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _retire_previous(record, executable, heartbeat):
    pid, created = record.get("pid"), record.get("process_created")
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    kernel = _process_kernel()
    handle = kernel.OpenProcess(0x101001, False, pid)  # synchronize, query, terminate
    if not handle:
        return ctypes.get_last_error() == 87  # PID no longer exists
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return True
        if type(created) is int:
            actual_created = _process_created(kernel, handle)
            if actual_created is None:
                return False
            if actual_created != created:
                return True  # heartbeat is for a PID that has since been reused
        elif created is not None:
            return False
        name = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(name))
        if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
            return False
        if os.path.normcase(name.value) != os.path.normcase(executable):
            return created is None  # missing process_created: treat mismatched image as PID reuse
        if created is None:
            age = heartbeat_age(record)
            if age is None or age <= GUARD_STALE_SECONDS:
                return False
        if read_heartbeat(heartbeat) != record:
            return False
        kernel.TerminateProcess(handle, 1)
        return kernel.WaitForSingleObject(handle, 8000) == 0
    finally:
        kernel.CloseHandle(handle)


def _process_alive(record, executable) -> bool:
    """True only if the heartbeat PID is still our live tray process.

    Identity is confirmed the same way as _retire_previous (creation time
    and image path), so a reused PID does not count as alive.
    """
    pid, created = record.get("pid"), record.get("process_created")
    if type(pid) is not int or pid <= 0 or pid == os.getpid():
        return False
    kernel = _process_kernel()
    # synchronize + query limited information (no terminate right needed)
    handle = kernel.OpenProcess(0x101000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5  # exists but access denied
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:
            return False
        if type(created) is int:
            actual_created = _process_created(kernel, handle)
            if actual_created is None or actual_created != created:
                return False
        elif created is not None:
            return False
        name = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(name))
        if not kernel.QueryFullProcessImageNameW(handle, 0, name, ctypes.byref(size)):
            return False
        return os.path.normcase(name.value) == os.path.normcase(executable)
    finally:
        kernel.CloseHandle(handle)


def run_guard(*, executable: Path | None = None, heartbeat: Path | None = None,
              log: Callable[[str], None] | None = None) -> int:
    """Run the long-lived guard entrypoint used by Task Scheduler."""
    command = build_main_command(executable, frozen=getattr(sys, "frozen", False),
                                 script=Path(__file__))
    target = heartbeat_path(heartbeat)

    def launch():
        subprocess.Popen(command, close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    retire = None
    alive_check = None
    if os.name == "nt" and getattr(sys, "frozen", False):
        def retire(record):
            return _retire_previous(record, command[0], target)

        def alive_check(record):
            return _process_alive(record, command[0])

    GuardSupervisor(launch, heartbeat=target, retire=retire,
                    alive_check=alive_check, log=log).run()
    return 0


__all__ = [
    "TASK_NAME", "HEARTBEAT_FILE", "GUARD_POLL_SECONDS", "GUARD_STALE_SECONDS",
    "GUARD_LAUNCH_GRACE_SECONDS", "GUARD_ALIVE_STALE_LIMIT_SECONDS",
    "GUARD_RESTART_LIMIT", "GUARD_RESTART_WINDOW", "GuardStatus", "GuardSupervisor",
    "heartbeat_path", "current_boot_id", "write_heartbeat", "read_heartbeat", "heartbeat_age",
    "build_main_command", "build_guard_command", "register_task", "unregister_task",
    "run_guard",
]
