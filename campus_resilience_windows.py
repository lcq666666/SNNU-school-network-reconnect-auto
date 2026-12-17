"""Windows actions used by the explicitly enabled three-stage controller."""
from __future__ import annotations

import csv
import ipaddress
import os
import json
import subprocess

from campus_windows import PROXY_REG_PATH, ProxyController, default_refresh


def set_awake(required):
    import ctypes
    flags = 0x80000001 if required else 0x80000000
    if not ctypes.windll.kernel32.SetThreadExecutionState(flags):
        raise OSError("无法设置运行期间的自动睡眠保护")


def recover_pending_proxy():
    from campus_install import atomic_json, data_directory
    from campus_auto_setup import WindowsClientLifecycle
    path = data_directory() / "recovery.json"
    try:
        if path.is_file():
            state = json.loads(path.read_text(encoding="utf-8"))
            if state.get("proxy_before") is not None:
                proxy_restore(state["proxy_before"])
                state["proxy_before"] = None
                atomic_json(path, state)
    finally:
        WindowsClientLifecycle(journal=data_directory() / "client-restart.json").recover()


def proxy_snapshot():
    import winreg
    values = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_REG_PATH) as key:
        for name in ProxyController.VALUE_NAMES:
            try:
                value, kind = winreg.QueryValueEx(key, name)
                values[name] = {"value": value, "type": kind}
            except FileNotFoundError:
                pass
    return values


def set_manual_proxy_enabled(enabled):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_REG_PATH, 0,
                        winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enabled))
    if not default_refresh():
        raise OSError("系统代理刷新失败")


def proxy_disable():
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_REG_PATH, 0,
                        winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
        winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, "")
    if not default_refresh():
        raise OSError("系统代理刷新失败")


def proxy_restore(values):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_REG_PATH, 0,
                        winreg.KEY_SET_VALUE) as key:
        for name in ProxyController.VALUE_NAMES:
            if name in values:
                item = values[name]
                winreg.SetValueEx(key, name, 0, item["type"], item["value"])
            else:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
    if not default_refresh():
        raise OSError("原系统代理配置已写回，但刷新失败")


def cycle_system_proxy(journal_path, *, snapshot=None, disable=None, restore=None, pause=None):
    """One reversible cycle; injected callbacks keep tests independent of threads."""
    import time
    from pathlib import Path
    from campus_install import atomic_json
    snapshot = snapshot or proxy_snapshot
    disable = disable or proxy_disable
    restore = restore or proxy_restore
    pause = pause or time.sleep
    before = snapshot()
    if not before.get("ProxyEnable", {}).get("value"):
        return False
    journal_path = Path(journal_path)
    state = json.loads(journal_path.read_text(encoding="utf-8")) if journal_path.is_file() else {}
    if state.get("proxy_before") is not None:
        return False
    state["proxy_before"] = before
    atomic_json(journal_path, state)
    try:
        disable()
        pause(1.0)
    finally:
        restore(before)
        state["proxy_before"] = None
        atomic_json(journal_path, state)
    return True


def _windows_output(command, *args):
    path = os.path.join(os.environ["SystemRoot"], "System32", command)
    return subprocess.run([path, *args], check=True, stdout=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW,
                          timeout=2).stdout.decode("ascii", "replace")


def _external(address):
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not (ip.is_loopback or ip.is_unspecified or ip.is_link_local or ip.is_multicast)


def uu_connected():
    """Use independent process and TCP tables; never infer loss from a query error."""
    try:
        tasks = _windows_output("tasklist.exe", "/FO", "CSV", "/NH")
        rows = list(csv.reader(tasks.splitlines()))
        if not rows or any(len(row) < 2 or not row[1].isdigit() for row in rows):
            raise ValueError("invalid task list")
        pids = {row[1] for row in rows if row[0].lower() in
                ("gameviewer.exe", "gameviewerlauncher.exe")}
        if not pids:
            return False
        table = _windows_output("netstat.exe", "-ano")
        seen = False
        for line in table.splitlines():
            fields = line.split()
            if not fields or fields[0] != "TCP":
                continue
            if len(fields) != 5 or not fields[4].isdigit():
                raise ValueError("invalid TCP row")
            if fields[3] == "ESTABLISHED":
                seen = True
                if fields[4] in pids and _external(fields[2].rsplit(":", 1)[0].strip("[]")):
                    return True
        if seen:
            return False
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error):
        pass
    return _uu_powershell()


def _uu_powershell():
    """Whether the UU user app has an established external TCP connection.

    The service child can remain alive after the remote desktop UI has exited.
    It must not make UU look healthy by itself.  Enumerating then filtering
    avoids PowerShell's non-zero exit code when ``-Name`` includes a process
    that is absent, which otherwise turns a normal missing-app state into
    ``None`` and prevents recovery from starting the app.
    """
    from tools.netdiag import PowerShellRunner
    script = ("Get-Process -ErrorAction SilentlyContinue "
              "| Where-Object { $_.ProcessName -in @('GameViewer', 'GameViewerLauncher') } "
              "| ForEach-Object { Get-NetTCPConnection -OwningProcess $_.Id "
              "-State Established -ErrorAction SilentlyContinue } "
              "| Select-Object RemoteAddress | ConvertTo-Json -Compress")
    rc, output, _ = PowerShellRunner(timeout=5).run("uu_connections", script)
    if rc != 0:
        return None
    try:
        rows = json.loads(output) if output.strip() else []
        if isinstance(rows, dict):
            rows = [rows]
        return any(_external(row["RemoteAddress"]) for row in rows)
    except (ValueError, TypeError, KeyError):
        return None


def restart_uu(log):
    from campus_remote_app import (build_windows_remote_app_ops, discover,
                                   launch_command, restart_user_app)
    from tools.netdiag import PowerShellRunner
    ops = build_windows_remote_app_ops(PowerShellRunner(timeout=5))
    status = discover(ops)
    if status.error:
        raise OSError("UU 进程或启动信息读取失败")
    if status.user_processes:
        result = restart_user_app(ops, status=status, recover_partial=True)
        if not result.ok:
            raise OSError("UU 重启未完成")
        log(result.detail)
    else:
        command = launch_command(status)
        if not command or not ops.launch(command):
            raise OSError("未找到可用的 UU 启动命令，请先安装并运行 UU")
    log("UU 启动操作已完成，等待外部连接验证")


def uu_available():
    from campus_remote_app import build_windows_remote_app_ops, discover, launch_command
    from tools.netdiag import PowerShellRunner
    status = discover(build_windows_remote_app_ops(PowerShellRunner(timeout=5)))
    if status.error:
        return None
    return bool(status.user_processes or launch_command(status))


def session_locked():
    """Confirm that this Windows session is locked. Unknown results are unsafe."""
    import ctypes
    from ctypes import wintypes

    class SessionInfo(ctypes.Structure):
        _fields_ = [("session_id", wintypes.DWORD), ("state", ctypes.c_int),
                    ("flags", wintypes.LONG)]

    class SessionData(ctypes.Union):
        _fields_ = [("info", SessionInfo), ("alignment", ctypes.c_longlong)]

    class SessionInfoEx(ctypes.Structure):
        _fields_ = [("level", wintypes.DWORD), ("data", SessionData)]

    try:
        api = ctypes.WinDLL("wtsapi32", use_last_error=True)
        query = api.WTSQuerySessionInformationW
        query.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                          ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        query.restype = wintypes.BOOL
        release = api.WTSFreeMemory
        release.argtypes = [ctypes.c_void_p]
        release.restype = None
        buffer, size = ctypes.c_void_p(), wintypes.DWORD()
        # WTS_CURRENT_SESSION and WTSSessionInfoEx.
        if not query(None, 0xFFFFFFFF, 25, ctypes.byref(buffer), ctypes.byref(size)):
            return False
        try:
            if not buffer or size.value < ctypes.sizeof(SessionInfoEx):
                return False
            info = ctypes.cast(buffer, ctypes.POINTER(SessionInfoEx)).contents
            return info.level == 1 and info.data.info.state == 0 and info.data.info.flags == 0
        finally:
            if buffer:
                release(buffer)
    except (AttributeError, OSError, ValueError):
        return False


def schedule_reboot():
    if not session_locked():
        raise OSError("Windows 已解锁或锁屏状态不可确认")
    subprocess.run(["shutdown.exe", "/r", "/t", "0", "/c",
                    "校园网持续故障，自动恢复申请重启。"],
                   check=True, capture_output=True, timeout=10,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def cancel_reboot():
    done = subprocess.run(["shutdown.exe", "/a"], capture_output=True, timeout=10,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    # 1116 means there is no shutdown in progress, as after the next Windows boot.
    if done.returncode not in (0, 1116):
        raise OSError("无法取消重启倒计时")
