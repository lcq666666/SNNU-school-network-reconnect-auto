"""Opt-in Windows software radio recovery for a single physical WLAN interface."""
import ctypes as c
import time
import uuid
from contextlib import contextmanager

from campus_resilience import RepairDeferred

RADIO_STATE = 4  # wlan_intf_opcode_radio_state
ON, OFF = 1, 2
DWORD = c.c_uint32


class Phy(c.Structure):
    _fields_ = [("index", DWORD), ("software", DWORD), ("hardware", DWORD)]


def decode(data):
    if len(data) < 4:
        raise ValueError("missing radio state")
    n = DWORD.from_buffer_copy(data).value
    if not 1 <= n <= 64 or len(data) < 4 + n * c.sizeof(Phy):
        raise ValueError("invalid PHY count")
    rows = (Phy * n).from_buffer_copy(data, 4)
    if len({r.index for r in rows}) != n:
        raise ValueError("ambiguous PHY")
    return [(r.index, r.software, r.hardware) for r in rows]


def airplane_off():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             r"SYSTEM\CurrentControlSet\Control\RadioManagement\SystemRadioState") as key:
            return winreg.QueryValueEx(key, "") == (0, winreg.REG_DWORD)
    except OSError:
        return False


def _check(code):
    if code:
        raise OSError(code, "Windows WLAN")


@contextmanager
def wlan(guid):
    """Caller supplies the GUID from the selected physical adapter, never a wildcard."""
    key = (c.c_ubyte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le)
    api = c.WinDLL("wlanapi.dll", winmode=0x800)
    handle, version = c.c_void_p(), DWORD()
    _check(api.WlanOpenHandle(2, None, c.byref(version), c.byref(handle)))

    def read():
        size, ptr = DWORD(), c.c_void_p()
        _check(api.WlanQueryInterface(handle, key, RADIO_STATE, None,
                                      c.byref(size), c.byref(ptr), None))
        try:
            if not ptr or size.value > 4096:
                raise ValueError("invalid radio buffer")
            return decode(c.string_at(ptr, size.value))
        finally:
            api.WlanFreeMemory(ptr)

    def enable(index):
        state = Phy(index, ON, 0)
        _check(api.WlanSetInterface(handle, key, RADIO_STATE, c.sizeof(state),
                                    c.byref(state), None))

    try:
        yield read, enable
    finally:
        api.WlanCloseHandle(handle, None)


def ensure_radio(app, wifi, *, clock=time.monotonic, pause=time.sleep):
    """Only turn on a verified software-off radio. Never disable or cycle it."""
    from campus_recovery_deadline import CampusDeadlineExpired, operation_timeout

    def permitted():
        cfg = app.get_config()
        return (cfg.get("auto_wifi_radio_enabled") is True and cfg.get("lifeline_enabled") is True
                and not cfg.get("paused") and not app._cancelled()
                and (not cfg.get("interface") or cfg["interface"] == wifi.name))

    if not permitted():
        return False
    if (wifi.category != "physical-wifi" or wifi.virtual is not False or not wifi.guid
            or not wifi.name or not wifi.if_index):
        raise RepairDeferred("无法确认物理无线网卡，未打开 Wi-Fi")
    try:
        with wlan(wifi.guid) as (read, enable):
            rows = read()
            if not rows or any(hw != ON or sw not in (ON, OFF) for _, sw, hw in rows):
                raise RepairDeferred("无线硬件不可用或状态未知，保留原状")
            pending = [i for i, sw, _ in rows if sw == OFF]
            if not pending:
                return False
            if clock() < getattr(app, "_radio_retry_at", 0):
                raise RepairDeferred("打开 Wi-Fi 冷却中，稍后复查")
            for i in pending:
                operation_timeout(1)
                if not permitted() or not airplane_off():
                    raise RepairDeferred("已暂停、飞行模式开启或状态不可确认，未继续打开 Wi-Fi")
                states = {j: (sw, hw) for j, sw, hw in read()}
                if states.get(i) == (ON, ON):
                    continue
                if states.get(i) != (OFF, ON):
                    raise RepairDeferred("无线状态已变化，停止本轮操作")
                app._radio_retry_at = clock() + 60
                enable(i)
            for attempt in range(13):
                if not permitted():
                    raise RepairDeferred("已停止自动恢复，未继续连接 Wi-Fi")
                current = read()
                if ({i for i, _, _ in current} == {i for i, _, _ in rows}
                        and all(sw == hw == ON for _, sw, hw in current)):
                    app.log.info("[无线恢复] 已打开 Wi-Fi 并回读确认，等待连接校园网")
                    return True
                if attempt < 12:
                    pause(operation_timeout(0.5))
            raise RepairDeferred("已请求打开 Wi-Fi，状态回读尚未确认")
    except CampusDeadlineExpired:
        raise
    except (OSError, ValueError) as exc:
        app._radio_retry_at = clock() + 60
        raise RepairDeferred("Windows 无线状态读取或开启失败，错误码 %s" %
                             getattr(exc, "errno", "未知")) from exc


def restore_link(app, wifi):
    """No Portal requests here. The caller must obtain a fresh binding after DHCP."""
    import campus_reconnect as engine
    from campus_windows import DISCONNECTED_STATES
    from campus_saved_wifi import saved_wifi

    cfg = app.get_config()
    target = (cfg.get("ssid") or "SNNU").strip()
    profile = (cfg.get("profile") or target).strip()
    if cfg.get("auto_wifi_radio_enabled") is not True or not cfg.get("lifeline_enabled"):
        return False
    if engine.wifi_state(wifi.name)[0]:
        return False
    if not ensure_radio(app, wifi):
        return False
    ssid, status = engine.wifi_state(wifi.name)
    if ssid and ssid != target:
        raise RepairDeferred("Windows 已连接其他网络，保留当前连接")
    if not ssid:
        if status.strip().casefold() not in DISCONNECTED_STATES:
            raise RepairDeferred("Wi-Fi 已打开，等待 Windows 完成扫描")
        profiles = saved_wifi(engine._run_console, wifi.name)
        if not profiles or profile not in profiles:
            raise RepairDeferred("Wi-Fi 已打开，目标配置尚未确认，请检查已保存网络")
        current = app.get_config()
        if (app._cancelled() or not current.get("lifeline_enabled")
                or current.get("auto_wifi_radio_enabled") is not True or not airplane_off()
                or any(cfg.get(k) != current.get(k) for k in ("ssid", "profile", "interface"))):
            raise RepairDeferred("恢复设置或无线状态已变化，停止连接")
        if not engine.wifi_state(wifi.name)[0]:
            app.log.info("[无线恢复] 用已保存的配置连接 %s", target)
            engine.wifi_reconnect(target, app.log, profile=profile, interface=wifi.name,
                                  timeout=12, wait=lambda: (
                                      engine.wifi_state(wifi.name)[0] == target
                                      and engine._ipv4_ready(wifi.name)))
    if (app._cancelled() or engine.wifi_state(wifi.name)[0] != target
            or not engine._ipv4_ready(wifi.name)):
        raise RepairDeferred("Wi-Fi 已打开，等待目标网络关联及 DHCP 地址")
    app.log.info("[无线恢复] 已确认目标 Wi-Fi 和 IPv4，刷新接口绑定后复核校园认证")
    return True
