# -*- coding: utf-8 -*-
"""校园网自动重连助手 · 托盘版 (Windows)

在引擎 campus_reconnect.py 之上提供:
  - 任务栏托盘图标与右键菜单(在线 / 重连中 / 已断开 / 已暂停 / 异常)
  - 气泡通知: 启动状态 / 网络断开开始重连 / 重连成功(耗时) / 重连失败(原因)
  - 设置面板(tkinter): 实时状态、参数、开关
  - "重连成功后自动开启系统代理" 的三态授权(每次询问 / 自动开启 / 不开启)
  - 开机自启开关: HKCU Run 注册表项 CampusReconnectTray

阶段 2（稳定性与系统副作用止血）后的关键结构:
  - **单网络工作线程 + 命令队列**：手动 / 自动 / 启动检查统一投递，同一时刻最多
    一个认证任务在途；重复手动请求合并（F01）。
  - **工作单元异常边界**：探测 / 重连 / 结果处理任一步抛错都转成可识别的 ERROR
    状态并保留心跳，线程不静默失效，主线程可查看具体故障并重启（F02）。
  - **配置校验与原子持久化**：非法配置回退安全默认值并给出可见错误；保存使用
    同目录临时文件 + fsync + os.replace，失败保留旧文件且不谎报成功（F03/F13）。
  - **代理事务**：先读快照、再验证端点、最后才写 ProxyEnable；失败按事务回滚，
    回滚与系统刷新结果分别报告；默认不启用、不猜测端点（F04/F05）。
  - **取消令牌**：退出 / 暂停后不再启动新的 POST / Edge / 代理写入（F10）。
  - **凭据存储**：区分未配置 / 后端不可用 / 读写失败，部分失败尝试恢复旧对（F11）。
  - **授权版本**：过期的授权询问结果不应用，新的拒绝优先；设置只保存实际变更项（F12）。

阶段 3（统一认证、状态识别与调度）后的关键结构:
  - **共享重连服务**：CLI 与托盘共用 ``campus_core.repair_service``，同输入同结果；
    Edge / 系统代理 / UI 由上层按结果决定，不混入底层认证流程（F14）。
  - **登录结构化校验**：状态页账号字段完整比较、区分已有会话与本次成功、
    重定向目标白名单（F06/F07）。
  - **状态分类**：探测严格匹配结构，失败后区分非目标/断开/不可达/需认证/
    已认证但公网异常/需人工处理（F08）。
  - **统一冷却**：恢复不抹掉最短间隔，冷却只禁新认证；Edge 兜底按故障周期限频、
    如实通知（F09/F19）。
  - **空运营商保留**：``yys=""`` 端到端保留，UI 用"默认校园网"标签（F15）。

依赖: py -m pip install pystray pillow
运行: py campus_reconnect_tray.py   (run_tray.bat 可双击启动)
"""
from __future__ import annotations

import argparse
import dataclasses
import inspect
import json
import logging
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import uuid
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk
from typing import List, Optional

import keyring
import pystray
try:
    import winreg
except ImportError:  # Linux 离线测试：winreg 只在 Windows 存在
    winreg = None  # type: ignore[assignment]
from PIL import Image, ImageDraw

from campus_core import (E_AUTH_CAPTCHA, E_AUTH_DEVICE_LIMIT, E_AUTH_REJECTED, E_CRED_BACKEND,
                         E_CRED_MISSING, SCHEMA_VERSION,
                         CredentialClear, CredentialLoad, CredentialSave,
                         ProxyApplyResult, RepairAdapters, RepairOptions, RepairResult,
                         TimerTable, __version__, repair_service,
                         load_config_text)
import campus_reconnect as engine
from campus_reconnect import (VERIFY_DNS_DEGRADED,
                              direct_session, edge_fallback,
                              get_credentials,
                              internet_ok, ip_channel_ok, portal_login,
                              portal_reachable,
                              resolve_port, setup_logging, verify_internet,
                              wifi_reconnect, wifi_renew, wifi_state, PORTAL_ROOT)
from campus_windows import (DISCONNECTED_STATES, CredentialStore, ProxyController,
                            default_refresh)
from campus_install import data_directory, migrate_config, previous_install_directory
from campus_tray_failover import (MODE_ORDER, TrayFailoverBridge, light_snapshot,
                                  parse_lock, parse_mode, tray_mode_label)
from campus_tray_observer import (GUARD_WAIT_MAX, MODE_DEGRADED, MODE_REFUSED,
                                  TIER1_DEGRADED_MAX_STALE, ObservationResult,
                                  TraySnapshotSource,
                                  is_auto_executable_snapshot,
                                  is_full_snapshot)
from campus_failover import FailoverMode, FailoverPolicy, PATH_LABEL
from campus_dual_path import (path_request_failure_reason,
                               path_request_from_snapshot)
from campus_network import HealthState
from campus_remote import (MonitorWatchdog, RemoteSafetyGuard,
                           apply_watchdog_decision, build_windows_remote_ops)
from campus_timeline import NetworkTimeline
from campus_clash_health import (assess_dual_axis, check_endpoint,
                                 clamp_cooldown as _clamp_cooldown,
                                 clamp_interval as _clamp_interval,
                                 clamp_threshold as _clamp_threshold,
                                 heal_plan, probe_via_proxy)
from campus_uu_recovery import (confirm_back as uu_confirm_back,
                                decide as uu_decide,
                                diagnose_snapshot as uu_diagnose,
                                should_escalate as uu_should_escalate,
                                tier2_processes as uu_tier2_processes)
from campus_wifi_bringup import (build_snnu_open_profile_xml,
                                 run_bringup as wifi_run_bringup)
from campus_update import (UPDATE_CHECK_INTERVAL_S, UPDATE_RETRY_INTERVAL_S,
                           UPDATE_FIRST_CHECK_DELAY_S, check_latest,
                           is_newer, should_notify, update_status)
from campus_task_guard import (GUARD_RESTART_LIMIT, GUARD_STALE_SECONDS,
                               register_task, run_guard, unregister_task,
                               write_heartbeat)
from campus_resilience import RepairDeferred, RecoveryPolicy

# ---- V0.6：CustomTkinter 界面（缺失时回退原生 ttk，仍能启动）----
try:
    import customtkinter as ctk
except Exception:  # noqa: BLE001 - 无 CustomTkinter 即回退 ttk
    ctk = None  # type: ignore[assignment]


# ---- V0.6.1：导入时抓一份真实 sleep ----
# 托盘里 V0.6 新增的几处等待（Clash 自愈 / Wi-Fi 等 IP / UU Tier2 确认）
# 必须用真实时间，不能走可被计时器测试替换的模块级 time。
# V0.6 之前托盘里没有任何等待调用，只有 campus_remote_app._SLEEP
# 是导入时抓取的；V0.6 加的 4 处若走模块级 time，计时器测试装上
# 虚拟时钟后，残留的后台线程会把虚拟时间多推进几秒，i2_01 的探测
# 时刻从 [0, 15, 30, 45] 漂到 [0, 15, 30, 50]。
_REAL_SLEEP = time.sleep


def ui_backend() -> str:
    """当前可用的仪表盘后端：``customtkinter`` 或 ``ttk``（回退）。"""
    return "customtkinter" if ctk is not None else "ttk"


if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(sys.executable).resolve().parent   # PyInstaller 单文件: 用 exe 所在目录
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR / "logs"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "CampusReconnectTray"
BACKGROUND_FLAG = "--background"
PYTHONW = str(Path(sys.executable).with_name("pythonw.exe"))


def _portal_result_blocks_computer_reboot(result):
    status = getattr(result, "status", None)
    status = getattr(status, "value", status)
    error_code = str(getattr(result, "error_code", "") or "").upper()
    return (bool(getattr(result, "needs_user", False))
            or status == "AUTHENTICATED_DEGRADED"
            or error_code in (E_AUTH_REJECTED, E_AUTH_CAPTCHA,
                              "E_SNNU_AUTH_FAILED"))


CLASH_SERVER_DEFAULT = "127.0.0.1:7897"   # 仅在用户显式确认时作为**建议值**展示
APP_NAME = "校园网自动重连助手"
UI_POLL_MS = 120
#: V0.5-5：主窗口仪表盘刷新周期（毫秒）。UI 只消费状态映射，不发起任何网络 I/O。
DASHBOARD_REFRESH_MS = 1000
#: V0.5-5：主窗口尺寸（方案 §5.5：820–920 × 560–650）。
DASHBOARD_WIDTH = 880
DASHBOARD_HEIGHT = 620
DASHBOARD_MIN_WIDTH = 820
DASHBOARD_MIN_HEIGHT = 560

# pystray's Windows backend receives NIN_BALLOONUSERCLICK but does not expose
# it. Keep a small callback hook so actionable readiness notices can navigate.
NIN_BALLOONUSERCLICK = 0x0405
NIN_BALLOONTIMEOUT = 0x0404


def dispatch_balloon_click(event_code, action):
    """Run a pending notification action for the Windows balloon click event."""
    if event_code != NIN_BALLOONUSERCLICK or not callable(action):
        return False
    try:
        action()
    except Exception:
        pass
    return True


class ActionableTrayIcon(pystray.Icon):
    """pystray icon with activation support for clicked Windows notifications."""

    def __init__(self, *args, **kwargs):
        self._notification_action = None
        super().__init__(*args, **kwargs)

    def set_notification_action(self, action):
        self._notification_action = action

    def _on_notify(self, wparam, lparam):
        action = self._notification_action
        if dispatch_balloon_click(lparam, action):
            self._notification_action = None
            return
        handler = getattr(super(), "_on_notify", None)
        if handler is not None:
            return handler(wparam, lparam)

#: V0.3 P7 看门狗：巡检间隔与心跳容忍窗口（秒）。
WATCHDOG_INTERVAL = 30.0
WATCHDOG_HEARTBEAT_TIMEOUT = 90.0
#: V0.3 P7 看门狗：重启频次上限（窗口内），超过转人工处理。
WATCHDOG_MAX_RESTARTS = 3
WATCHDOG_RESTART_WINDOW = 1800.0
#: 独立守护心跳发布：工作线程一轮采集/恢复在降级工况可达数十秒至数分钟
#: （PowerShell 超时叠加），只在循环开头写心跳会被守护 45 秒阈值误判卡死
#: 并杀进程重拉（2026-12-26 实测约每 10~15 分钟一次）。发布线程在工作
#: 线程 240 秒内有进展时续写外部心跳；真正卡死超过该窗口仍会被发现。
HEARTBEAT_PUBLISH_INTERVAL = 5.0
HEARTBEAT_PUBLISH_MAX_WORKER_AGE = 240.0

#: V0.3 P7.5-1 三轴观测：快照有效期 / 采集超时 / 采集最小间隔（秒）。
#: 采集走**独立后台线程**（netdiag 的 PowerShell 只读管道），Tk 主线程不参与；
#: 限流用于避免诊断进程堆积；过期或代次失效的快照一律不得用于 AUTO 决策。
#: v0.13.25：与 DEFAULT_CONFIG / campus_tray_observer 保持同一组自洽值
#: (30/18/3)：采集预算耗时 ~12 + 间隔 3 ≤ max_age 30，timeout 18 < 30，
#: 病态采集跑满也不再保证快照过期（旧 45>30、发布周期 ~43s 必过期）。
#: 这三个常量只在 config **完全缺少对应键** 时兜底；正常路径由 DEFAULT_CONFIG 提供。
SNAPSHOT_MAX_AGE = 30.0
SNAPSHOT_COLLECT_TIMEOUT = 18.0
SNAPSHOT_MIN_INTERVAL = 3.0

#: 旧版写入 tray_config.json 的「未定制默认预算」(max_age, timeout)。
#: (8,12) 在真机上 100% 采集超时（P8 量化诊断）；(30,45) 是 v0.13.24
#: 及以前的默认，timeout>max_age 使假死后快照必过期。两者都视为需迁移
#: 的旧默认值；其他组合是用户显式配置，不静默改写。
LEGACY_SNAPSHOT_BUDGETS = frozenset({(8, 12), (30, 45)})
LEGACY_SNAPSHOT_BUDGET = (8, 12)

#: 托盘配置的完整键集合（保存时只写这些键，未知键永不落盘）。
DEFAULT_CONFIG = {
    "schema_version": SCHEMA_VERSION,
    "ssid": "SNNU",
    "profile": None,
    "interface": None,
    "yys": "mobile",
    "account_format": "plain",
    "interval": 5,
    "threshold": 2,
    "cooldown": 60,
    "browser_fallback": True,
    "clash_auto_proxy": None,   # None=尚未询问; True=同意联动; False=拒绝
    "proxy_endpoint": None,     # 用户显式确认的代理端点
    "paused": False,
    # ---- V0.3 P6：托盘三模式与手动锁定（方案 §11 / §9）----
    "failover_mode": "MONITOR",     # MONITOR(仅监测,默认) / AUTO(智能自动) / LOCKED(手动锁定)
    "failover_lock": None,          # LOCKED 下的锁定目标: "ethernet" / "wifi" / None
    "clash_keep": True,             # 网络切换期间保持 Clash 原样（默认开启）
    "auto_switch_authorized": False,  # 智能自动接入真实执行器的显式授权（默认关闭）
    # ---- V0.3 P7：远程保障（方案 §7.3 / §4.3）----
    "remote_guard": True,             # 远控探测与远程会话敏感期（只读，默认开启）
    "remote_defer_failback": True,    # 远程会话敏感期推迟自动切回（默认开启）
    "remote_probe_interval": 30,      # 远控探测最小间隔秒数（节流）
    # ---- V0.4-3：确认在线后唤起 UU 远程（方案 §3.3）----
    "remote_restart_enabled": True,   # **默认开启**（v0.13.25 用户批准）：恢复验证通过后自动唤起 UU；显式关闭仍被尊重
    "remote_restart_cooldown": 300,   # 两次真实清退最小间隔秒数
    # ---- 恢复成功后 UU 健康检查：总外连 0 则重启 GameViewerService ----
    "uu_service_health_enabled": True,    # **默认开启**；仅恢复事件后触发
    "uu_service_restart_cooldown": 1800,  # 服务重启限频秒数（下限 1800）
    # ---- V0.11：断链恢复 SLA 与独立任务计划守护 ----
    "recovery_probe_interval": 10,
    "recovery_failure_threshold": 3,
    "auth_retry_cooldown": 300,
    "captcha_max_attempts": 3,
    "standby_session_reset_cooldown": 300,
    "watchdog_enabled": True,
    "watchdog_stale_after": 45,
    "watchdog_restart_limit": 3,
    # ---- V0.3 P7.5-1A：三轴观测参数（可配置，范围受限）----
    # v0.13.25 预算自洽 (30, 18, 3)：采集提速后预算耗时 ~12s，
    # 12+3 ≤ max_age 30 且 timeout 18 < 30（旧 45 使发布周期 ~43s 必过期）。
    "snapshot_max_age": 30,           # 快照有效期（秒）；规格上限 30
    "snapshot_timeout": 18,           # 单次采集超时（秒）；覆盖预算耗时 ~12s
    "snapshot_interval": 3,           # 两次采集最小间隔（秒）
    # ---- V0.6：自动切换确认 / Clash 自愈 / UU 升级 ----
    "v06_auto_prompted": False,    # 是否已弹过一次智能自动确认
    "clash_heal_enabled": True,    # Clash 假死自愈（开关代理 / 重启 Verge）
    "uu_escalation_enabled": True,  # UU Tier1 满 60s 未恢复则升 Tier2
    # ---- V0.6.2：自动更新提醒（只提醒，不下载、不安装）----
    "lifeline_enabled": False,
    "automatic_proxy_enabled": True,
    "lifeline_reboot_enabled": False,
    "standby_session_reset_enabled": True,
    "portal_disconnect_relogin_enabled": True,  # 第二档：假死时断开重登
    "standby_reauth_enabled": False,
    "backup_wifi_profiles": [],
    "backup_wifi_disabled": [],
    # 备用网络切换默认开；备用列表为空（默认）时不动作。限频下限 900s
    # 与连续失败阈值由 campus_backup_network 钳制，配置只能更保守。
    "backup_network_enabled": True,
    "backup_network_switch_interval": 900,
    "backup_network_failure_threshold": 3,
    "allow_manual_proxy_recovery": False,
    "auto_wifi_radio_enabled": False,
    "lock_after_autologon": True,
    "autologon_prompted": False,
    "update_check_enabled": True,  # 启动 15 秒后首次检查，失败 5 分钟重试
    "update_notified_tag": None,   # 气泡已弹过的版本 tag（同一版本只弹一次）
    "update_dismissed_tag": None,  # 用户点过“以后再说 / 下载更新”的版本 tag
}
CONFIG_KEYS = tuple(DEFAULT_CONFIG)

MODE_COLOR = {"online": (63, 185, 80), "reconnecting": (210, 153, 34),
              "offline": (248, 81, 73), "paused": (139, 148, 158),
              "boot": (88, 166, 255), "error": (188, 140, 255)}
MODE_TEXT = {"online": "在线", "reconnecting": "重连中", "offline": "已断开",
             "paused": "已暂停", "boot": "启动中", "error": "异常"}

#: V0.3 P6 三模式说明（方案 §11；菜单与通知用）。
_MODE_HINT = {
    FailoverMode.MONITOR: "仅观察双网络状态，不修改系统路由",
    FailoverMode.AUTO: "有线优先，故障自动切 Wi-Fi，稳定后切回（需显式授权）",
    FailoverMode.LOCKED: "锁定优先路径，仍显示健康告警，不自动禁用另一网卡",
}

#: 代理授权三态在设置面板中的显示标签。
CONSENT_CHOICES = (("每次询问", None), ("自动开启", True), ("不开启", False))
CONSENT_LABELS = [label for label, _ in CONSENT_CHOICES]
CONSENT_LABEL_TO_VALUE = {label: value for label, value in CONSENT_CHOICES}
CONSENT_VALUE_TO_LABEL = {value: label for label, value in CONSENT_CHOICES}

#: 运营商选择：空串是**合法值**（默认校园网线路），用标签映射便于理解（F15）。
YYS_CHOICES = (("mobile", "移动"), ("unicom", "联通"),
               ("telecom", "电信"), ("", "默认校园网"))
YYS_LABELS = [label for _, label in YYS_CHOICES]
YYS_LABEL_TO_VALUE = {label: value for value, label in YYS_CHOICES}
YYS_VALUE_TO_LABEL = {value: label for value, label in YYS_CHOICES}


# --------------------------------------------------------------------------- #
# 数据目录与配置路径（F13）
# --------------------------------------------------------------------------- #
def _system_proxy_signature() -> str:
    """系统代理只读签名（开关+端点+PAC），供 LKG 零变化比较。

    读取失败返回 ``proxy:unknown:<类型>``：与 LKG 时刻的成功签名必然
    不等 ⇒ 第一档 DEGRADED 硬挡回（fail-closed）；两次都失败且类型
    相同则视为未变。只读比较，**禁止**把旧签名/旧值写回注册表。
    """
    try:
        from campus_resilience_windows import proxy_snapshot
        values = proxy_snapshot()
    except Exception as exc:  # noqa: BLE001 - 签名失败即未知，硬挡回
        return "proxy:unknown:%s" % type(exc).__name__
    parts = []
    for name in ("ProxyEnable", "ProxyServer", "AutoConfigURL",
                 "ProxyOverride"):
        item = values.get(name) or {}
        parts.append("%s=%r" % (name, item.get("value")))
    return "proxy:" + ";".join(parts)


def resolve_config_file() -> Path:
    """默认配置位置。

    源码与 EXE 共用 ``%LOCALAPPDATA%\\CampusReconnect\\tray_config.json``。
    启动入口迁移旧便携配置与旧自启路径。
    """
    return data_directory() / "tray_config.json"


CONFIG_FILE = resolve_config_file()


def _config_candidates() -> list:
    """候选配置路径：主路径优先，其次旧位置（仅只读加载，不移动/删除）。"""
    primary = Path(CONFIG_FILE)
    candidates = [primary]
    if primary == resolve_config_file():
        legacy = SCRIPT_DIR / "tray_config.json"
        if legacy != primary:
            candidates.append(legacy)
    return candidates


def _read_config_text():
    """返回 ``(文本, 来源路径)``；全部缺失时返回 ``("", 主路径)``。"""
    candidates = _config_candidates()
    for index, path in enumerate(candidates):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if index > 0:
            logging.getLogger("campus").warning(
                "检测到旧位置配置 %s，已只读加载（不移动、不删除旧文件）", path)
        return text, path
    return "", candidates[0]


def _read_paused_flag(text: str) -> bool:
    """从原始配置文本里读取 ``paused``（非 bool 一律按 ``False``）。"""
    raw = _raw_config(text)
    if isinstance(raw.get("paused"), bool):
        return raw["paused"]
    return False


def _raw_config(text: str) -> dict:
    """把原始配置文本解析为 dict（非法/非对象一律返回空 dict）。"""
    try:
        raw = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _read_failover_keys(text: str) -> dict:
    """读取 P6 三模式/锁定/Clash 键（非法值回退安全默认）。

    与 ``paused`` 一样，这些键由托盘自行读写（不进入 ``campus_core.Config``），
    因此从原始 JSON 文本读取并逐项校验：模式非法回退 MONITOR、锁定目标非法
    回退 ``None``、开关非 bool 回退默认；``AUTO`` 授权默认关闭（fail-closed）。
    """
    raw = _raw_config(text)
    mode = parse_mode(raw.get("failover_mode")).value
    lock = parse_lock(raw.get("failover_lock"))
    clash_keep = raw.get("clash_keep")
    if not isinstance(clash_keep, bool):
        clash_keep = DEFAULT_CONFIG["clash_keep"]
    authorized = raw.get("auto_switch_authorized")
    if not isinstance(authorized, bool):
        authorized = False
    return {"failover_mode": mode, "failover_lock": lock,
            "clash_keep": clash_keep, "auto_switch_authorized": authorized}


def _read_remote_keys(text: str) -> dict:
    """读取 P7 远程保障三键（非法值一律回退安全默认）。

    与 P6 的 ``_read_failover_keys`` 分开实现，保持既有读取器返回值稳定
    （P6 测试按整字典断言）；探测间隔限幅 5..600s，防止配置把轮询压到过密。
    """
    raw = _raw_config(text)
    remote_guard = raw.get("remote_guard")
    if not isinstance(remote_guard, bool):
        remote_guard = DEFAULT_CONFIG["remote_guard"]
    defer_failback = raw.get("remote_defer_failback")
    if not isinstance(defer_failback, bool):
        defer_failback = DEFAULT_CONFIG["remote_defer_failback"]
    probe_interval = raw.get("remote_probe_interval")
    if not isinstance(probe_interval, int) or isinstance(probe_interval, bool):
        probe_interval = DEFAULT_CONFIG["remote_probe_interval"]
    return {"remote_guard": remote_guard,
            "remote_defer_failback": defer_failback,
            "remote_probe_interval": max(5, min(600, int(probe_interval)))}


def _read_snapshot_keys(text: str) -> dict:
    """读取 P7.5-1A 三轴观测参数（非法值一律回退安全默认）。

    与 P6/P7 读取器分开，避免破坏既有整字典断言；
    各参数限幅防止任意放宽安全门槛：
    max_age 1..30s、timeout 3..60s、interval 1..30s。

    阶段 A 增加**旧默认值迁移**：旧版会把 ``(8, 12)`` 写进 tray_config.json，
    只改 DEFAULT_CONFIG 覆盖不了已有配置文件。该组合在真机上 100% 采集超时，
    视为「未经用户定制的旧默认值」升级到新默认；任何其他组合同样按原样保留
    （用户显式配置不被静默改写）。
    """
    raw = _raw_config(text)
    max_age = raw.get("snapshot_max_age")
    if not isinstance(max_age, int) or isinstance(max_age, bool):
        max_age = DEFAULT_CONFIG["snapshot_max_age"]
    timeout = raw.get("snapshot_timeout")
    if not isinstance(timeout, int) or isinstance(timeout, bool):
        timeout = DEFAULT_CONFIG["snapshot_timeout"]
    interval = raw.get("snapshot_interval")
    if not isinstance(interval, int) or isinstance(interval, bool):
        interval = DEFAULT_CONFIG["snapshot_interval"]
    values = {
        "snapshot_max_age": max(1, min(30, int(max_age))),
        "snapshot_timeout": max(3, min(60, int(timeout))),
        "snapshot_interval": max(1, min(30, int(interval))),
    }
    if (values["snapshot_max_age"], values["snapshot_timeout"]) \
            in LEGACY_SNAPSHOT_BUDGETS:
        values["snapshot_max_age"] = DEFAULT_CONFIG["snapshot_max_age"]
        values["snapshot_timeout"] = DEFAULT_CONFIG["snapshot_timeout"]
    return values


def _read_remote_app_keys(text: str) -> dict:
    """读取 V0.4-3「确认在线后唤起 UU 远程」两键（非法值一律回退安全默认）。

    与 P6/P7 的读取器分开实现，保持既有读取器返回值稳定（既有测试按整字典断言）：
    - ``remote_restart_enabled``：非 bool ⇒ 默认值 **True**（v0.13.25
      UU 自动恢复默认开，用户批准）；显式 False 仍被尊重；
    - ``remote_restart_cooldown``：限幅 60..3600s（防止把冷却压没或设成一天）。
    """
    raw = _raw_config(text)
    enabled = raw.get("remote_restart_enabled")
    if not isinstance(enabled, bool):
        enabled = DEFAULT_CONFIG["remote_restart_enabled"]
    cooldown = raw.get("remote_restart_cooldown")
    if not isinstance(cooldown, int) or isinstance(cooldown, bool):
        cooldown = DEFAULT_CONFIG["remote_restart_cooldown"]
    return {"remote_restart_enabled": enabled,
            "remote_restart_cooldown": max(60, min(3600, int(cooldown)))}


def _read_uu_service_health_keys(text: str) -> dict:
    """读取 UU 健康检查两键（默认开启；非法值回退默认，冷却下限 1800s）。"""
    raw = _raw_config(text)
    enabled = raw.get("uu_service_health_enabled")
    if not isinstance(enabled, bool):
        enabled = DEFAULT_CONFIG["uu_service_health_enabled"]
    cooldown = raw.get("uu_service_restart_cooldown")
    if not isinstance(cooldown, int) or isinstance(cooldown, bool):
        cooldown = DEFAULT_CONFIG["uu_service_restart_cooldown"]
    return {"uu_service_health_enabled": enabled,
            "uu_service_restart_cooldown": max(1800, min(86400, int(cooldown)))}


def _read_recovery_keys(text: str) -> dict:
    """Read V0.11 recovery budgets with bounded, fail-closed defaults."""
    raw = _raw_config(text)

    def integer(name, default, low, high):
        value = raw.get(name)
        if not isinstance(value, int) or isinstance(value, bool):
            value = default
        return max(low, min(high, int(value)))

    return {
        "recovery_probe_interval": integer("recovery_probe_interval", 10, 5, 120),
        "recovery_failure_threshold": integer("recovery_failure_threshold", 3, 1, 10),
        "auth_retry_cooldown": integer("auth_retry_cooldown", 300, 60, 3600),
        "captcha_max_attempts": integer("captcha_max_attempts", 3, 1, 3),
        # v0.13.28 冷却迁移：存量 3600/21600 自动降至 ≤300。
        "standby_session_reset_cooldown": integer(
            "standby_session_reset_cooldown", 300, 60, 300),
        "watchdog_enabled": raw.get("watchdog_enabled")
        if isinstance(raw.get("watchdog_enabled"), bool)
        else DEFAULT_CONFIG["watchdog_enabled"],
        "watchdog_stale_after": integer(
            "watchdog_stale_after", int(GUARD_STALE_SECONDS), 30, 300),
        "watchdog_restart_limit": integer(
            "watchdog_restart_limit", GUARD_RESTART_LIMIT, 1, 5),
    }


def _read_v06_keys(text: str) -> dict:
    """读取 V0.6 三键（非法值一律回退安全默认）。"""
    raw = _raw_config(text)
    prompted = raw.get("v06_auto_prompted")
    if not isinstance(prompted, bool):
        prompted = DEFAULT_CONFIG["v06_auto_prompted"]
    heal = raw.get("clash_heal_enabled")
    if not isinstance(heal, bool):
        heal = DEFAULT_CONFIG["clash_heal_enabled"]
    esc = raw.get("uu_escalation_enabled")
    if not isinstance(esc, bool):
        esc = DEFAULT_CONFIG["uu_escalation_enabled"]
    return {"v06_auto_prompted": prompted, "clash_heal_enabled": heal,
            "uu_escalation_enabled": esc}


def _read_update_keys(text: str) -> dict:
    """读取 V0.6.2 更新提醒三键（非法值一律回退安全默认）。

    开关非法 → 默认开启检查；tag 非字符串 / 空串 → None（未提醒过）。
    """
    raw = _raw_config(text)
    enabled = raw.get("update_check_enabled")
    if not isinstance(enabled, bool):
        enabled = DEFAULT_CONFIG["update_check_enabled"]

    def _tag(value):
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    return {"update_check_enabled": enabled,
            "update_notified_tag": _tag(raw.get("update_notified_tag")),
            "update_dismissed_tag": _tag(raw.get("update_dismissed_tag"))}


def should_prompt_auto_switch(cfg: dict) -> bool:
    """V0.6 首次启动是否弹一次智能自动确认（纯函数，可单测）。

    只在「从未问过 + 当前仍是仅监测 + 未授权」时弹一次；已问过、已是
    AUTO、已授权、手动锁定，一律不再弹。
    """
    if not isinstance(cfg, dict):
        return False
    return (not bool(cfg.get("v06_auto_prompted"))
            and cfg.get("failover_mode", "MONITOR") == "MONITOR"
            and not bool(cfg.get("auto_switch_authorized")))


def apply_auto_switch_consent(cfg: dict, agreed: bool) -> dict:
    """把一次智能自动确认的结果写进配置副本（纯函数，不写盘）。

    同意 ⇒ ``failover_mode=AUTO`` + ``auto_switch_authorized=True``；
    拒绝 ⇒ 保持 MONITOR，但记 ``v06_auto_prompted=True``，下次不再弹。
    """
    out = dict(cfg or {})
    out["v06_auto_prompted"] = True
    if agreed:
        out["failover_mode"] = "AUTO"
        out["auto_switch_authorized"] = True
    return out


def config_to_dict(config) -> dict:
    """把 :class:`campus_core.Config` 转成托盘内部 dict。"""
    return {
        "schema_version": config.schema_version,
        "ssid": config.ssid,
        "profile": config.profile,
        "interface": config.interface,
        "yys": config.operator,
        "account_format": config.account_format,
        "interval": config.interval,
        "threshold": config.threshold,
        "cooldown": config.cooldown,
        "browser_fallback": config.browser_fallback,
        "clash_auto_proxy": config.proxy_consent,
        "proxy_endpoint": config.proxy_endpoint,
        "paused": False,
    }


def load_config() -> dict:
    """读取并**校验**配置，返回托盘内部 dict（F03）。

    非法输入一律回退到安全默认值（绝不因此启用代理），未知键隔离并记录
    **脱敏**告警；缺失文件按默认值处理。
    """
    text, path = _read_config_text()
    result = load_config_text(text)
    cfg = config_to_dict(result.config)
    cfg["paused"] = _read_paused_flag(text)
    cfg.update(_read_failover_keys(text))
    cfg.update(_read_remote_keys(text))
    cfg.update(_read_snapshot_keys(text))
    cfg.update(_read_remote_app_keys(text))
    cfg.update(_read_uu_service_health_keys(text))
    cfg.update(_read_recovery_keys(text))
    cfg.update(_read_v06_keys(text))
    cfg.update(_read_update_keys(text))
    raw = _raw_config(text)
    for key in ("lifeline_enabled", "lifeline_reboot_enabled", "lock_after_autologon",
                "automatic_proxy_enabled", "autologon_prompted"):
        cfg[key] = raw.get(key) if isinstance(raw.get(key), bool) else DEFAULT_CONFIG[key]
    for key in ("standby_session_reset_enabled",
                "portal_disconnect_relogin_enabled"):
        # Explicit false must reliably disable the second tier; only a
        # missing key falls back to the (enabled) default.
        cfg[key] = raw.get(key, DEFAULT_CONFIG[key]) is True
    from campus_saved_wifi import clean_order
    cfg["backup_wifi_profiles"] = clean_order(raw.get("backup_wifi_profiles"))
    cfg["backup_wifi_disabled"] = [name for name in clean_order(raw.get("backup_wifi_disabled"))
                                   if name in cfg["backup_wifi_profiles"]]
    # Default on; only an explicit true (or a missing key) enables it, so
    # a malformed value fails closed instead of silently switching SSIDs.
    cfg["backup_network_enabled"] = raw.get("backup_network_enabled", True) is True
    for key in ("backup_network_switch_interval",
                "backup_network_failure_threshold"):
        value = raw.get(key)
        cfg[key] = value if isinstance(value, int) and not isinstance(value, bool) \
            else DEFAULT_CONFIG[key]
    cfg["allow_manual_proxy_recovery"] = raw.get("allow_manual_proxy_recovery") is True
    cfg["auto_wifi_radio_enabled"] = raw.get("auto_wifi_radio_enabled") is True
    cfg["standby_reauth_enabled"] = raw.get("standby_reauth_enabled") is True
    if not result.ok:
        logger = logging.getLogger("campus")
        for issue in result.issues:
            logger.warning("配置问题 [%s] %s：%s", path.name, issue.key, issue.detail)
        if result.unknown_keys:
            logger.warning("配置存在未知键 %s，已隔离（不写入运行时配置）",
                           ", ".join(result.unknown_keys))
    return cfg


_SAVE_LOCK = threading.Lock()


def _sanitize_config(cfg: dict) -> dict:
    """只保留已知键，避免把未知键写回磁盘。"""
    return {key: cfg[key] for key in CONFIG_KEYS if key in cfg}


def _fsync_file(path: Path) -> None:
    fd = os.open(str(path), os.O_RDWR)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_config(cfg: dict) -> bool:
    """**原子**保存配置（F13）。

    同目录临时文件 → 写入 → flush/fsync → ``os.replace``；任一步失败都返回
    ``False`` 且保留旧文件（绝不显示“已保存”）。并发保存由模块级锁串行化。
    """
    path = Path(CONFIG_FILE)
    tmp_path = None
    with _SAVE_LOCK:
        try:
            data = json.dumps(_sanitize_config(cfg), ensure_ascii=False, indent=2)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".tray_config-", suffix=".tmp",
                                            dir=str(path.parent))
            os.close(fd)
            tmp_path = Path(tmp_name)
            tmp_path.write_text(data, encoding="utf-8")
            _fsync_file(tmp_path)
            os.replace(str(tmp_path), str(path))
            return True
        except (OSError, TypeError, ValueError):
            return False
        finally:
            if tmp_path is not None:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass


# --------------------------------------------------------------------------- #
# 开机自启（F12 前置：核对命令内容，而非仅判断键是否存在）
# --------------------------------------------------------------------------- #
def launcher_command() -> str:
    """当前安装的启动命令（F21）；注册自启时另加后台标志。

    - **打包模式**：仅启动**当前 exe**（``sys.executable``），不按文件名切换入口，
      避免调试新分支时点到旁边的旧二进制；
    - **源码模式**：使用**当前解释器**（``sys.executable`` 同目录的 ``pythonw.exe``）
      启动本脚本，不再优先相邻 exe。
    """
    if getattr(sys, "frozen", False):
        return '"%s"' % Path(sys.executable).resolve()
    return '"%s" "%s"' % (PYTHONW, SCRIPT_DIR / "campus_reconnect_tray.py")


def _normalize_command(text) -> str:
    """归一化命令文本，用于比较（折叠空白、忽略大小写）。"""
    return " ".join(str(text or "").strip().split()).lower()


def get_autostart_command():
    """返回自启项当前记录的命令（不存在为 ``None``）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH) as key:
            return winreg.QueryValueEx(key, RUN_VALUE_NAME)[0]
    except OSError:
        return None


def autostart_matches_current() -> bool:
    """自启命令是否指向**当前安装**（而非旧路径 / 旧 exe，F21）。"""
    return _autostart_is_current(get_autostart_command())


def _autostart_is_current(command) -> bool:
    current = _normalize_command(launcher_command())
    return _normalize_command(command) in (current, f"{current} {BACKGROUND_FLAG}")


def autostart_foreign_command():
    """存在自启项但指向非当前安装时返回其命令，否则 ``None``。"""
    command = get_autostart_command()
    if command is None:
        return None
    if _autostart_is_current(command):
        return None
    return command


def get_autostart() -> bool:
    """自启状态：**核对命令内容**，仅当对应当前安装才返回 ``True``（F21）。"""
    return autostart_matches_current()


def set_autostart(enabled: bool) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0,
                            winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ,
                                  f"{launcher_command()} {BACKGROUND_FLAG}")
            else:
                try:
                    winreg.DeleteValue(key, RUN_VALUE_NAME)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# 系统代理（F04 / F05）
# --------------------------------------------------------------------------- #
def refresh_system_proxy() -> bool:
    """通知 Windows 代理设置已变更（独立函数，便于测试替换）。"""
    return default_refresh()


def apply_system_proxy(enabled: bool, endpoint=None,
                       registry=None, probe=None) -> ProxyApplyResult:
    """事务式切换系统代理，返回结构化结果（F04/F05）。

    ``enabled=True`` 时必须提供用户**显式确认**的 ``endpoint``；默认不猜测、
    不启用。任一步失败都不产生部分写入，已发生的写入会按事务回滚。
    """
    controller = ProxyController(registry if registry is not None else winreg,
                                 probe=probe, refresh=refresh_system_proxy)
    return controller.apply(enabled, endpoint)


def set_system_proxy(enabled: bool, endpoint=None) -> bool:
    """``apply_system_proxy`` 的布尔兼容层（仅表示“整体成功”）。"""
    return bool(apply_system_proxy(enabled, endpoint).ok)


# --------------------------------------------------------------------------- #
# 凭据（F11）
# --------------------------------------------------------------------------- #
def credential_store() -> CredentialStore:
    """构造凭据适配器（``keyring`` 为模块级引用，便于测试替换）。"""
    return CredentialStore(keyring)


def load_credentials() -> CredentialLoad:
    """读取凭据并区分「未配置 / 后端不可用」。"""
    return credential_store().load()


def save_credentials(username: str, password: str) -> CredentialSave:
    """保存凭据；第二条写入失败时尝试恢复旧对。"""
    return credential_store().save(username, password)


def clear_credentials() -> CredentialClear:
    """清除本程序保存的凭据。"""
    return credential_store().clear()


def _notification_page(title, body) -> str:
    """Map a notification to the Qt page its click should open."""
    text = f"{title or ''} {body or ''}"
    if "备用" in text and "Wi-Fi" in text:
        return "priority"
    if any(word in text for word in ("代理", "账号", "凭据", "更新")):
        return "settings"
    if any(word in text for word in ("守护", "UU", "重启", "电源", "锁屏")):
        return "guard"
    return "overview"


_UU_STATE_INIT_LOCK = threading.Lock()


def _is_installed_app(exe_path: Optional[Path] = None) -> bool:
    """Detect standard installed layout via installation markers rather than folder name."""
    exe_dir = Path(exe_path if exe_path is not None else sys.executable).resolve().parent
    return (exe_dir / "unins000.exe").is_file() or (exe_dir / "_internal").is_dir()


class TrayApp:
    def __init__(self, log, *, config=None):
        self.log = log
        self.config = load_config() if config is None else dict(config)
        self.session = None
        self.state = {"mode": "boot", "detail": "", "port": None,
                      "last_ok": None, "failures": 0}
        self.stop_event = threading.Event()
        self.icon = None
        self.root = None
        self.settings_win = None
        #: V0.5-5：主窗口仪表盘（惰性创建；关闭后置回 ``None``）。
        self.dashboard_win = None
        #: P5：Qt 界面控制器（None = 旧 Tk 路径）。Qt 模式下 root 为 None，
        #: _ui_post 队列由 QTimer 排空，绝不同时跑两个主循环。
        self._qt_controller = None
        #: V0.5-5：最近一次**手动**验证结果（``role`` → ``PathVerificationResult``）。
        #: 只用于展示逐站明细，不参与任何判定（判定一律走整合层）。
        self.manual_verification = {}
        self._dash_widgets = None
        self._dash_refresh_id = None

        # ---- 单网络工作线程与命令队列（F01 / F02）----
        self._commands: "queue.Queue" = queue.Queue()
        self._worker = None
        self._worker_lock = threading.Lock()
        self._heartbeat = 0.0
        self._external_heartbeat_at = 0.0
        self._heartbeat_publisher_thread = None
        self._guard_status = "等待守护配置"
        self._repair_busy = threading.Event()
        self._repair_pending = threading.Event()
        self._repair_override = False
        self._last_error = None
        self._op_seq = 0
        self._last_result = None
        #: Edge 兜底：同一故障周期只自动打开一次（F19）；手动按钮可再次打开。
        self._edge_opened_this_cycle = False
        self._lifeline_auth_notified = False
        #: V0.4-1：**本「在线段」**是否已做过连接后真实上网校验（进入在线段校验一次，
        #: 判为离线时重置 ⇒ 掉线后再连上/重连成功会重新校验）。
        self._online_verified = False
        #: 三表分离计时器（V0.3 P2）：网络检测 / Portal 认证冷却 / 网卡切换冷却
        #: 互不干涉；认证冷却只限制 ``_run_repair``，绝不推迟探测（F09 修复）。
        self._timers = TimerTable()

        # ---- 取消令牌（F10）----
        self._cancel = threading.Event()

        # ---- 配置版本（F01：过期结果不得覆盖新状态）----
        self._config_lock = threading.RLock()
        self._config_version = 0

        # ---- 授权版本（F12：过期询问结果不应用，新拒绝优先）----
        self._consent_version = 0
        self._consent_lock = threading.Lock()

        # ---- Tk 事件队列（F10：网络线程不直接调用 Tk）----
        self._ui_actions: "queue.Queue" = queue.Queue()
        self._ui_pump_id = None
        self._startup_timer = None
        self._auto_switch_timer = None
        self._v06_uu_lock = threading.Lock()
        self._clash_heal_lock = threading.Lock()
        self._clash_heal_next_at = 0.0
        self._clash_last_endpoint_ok = False
        self._uu_tier2_last_direct_ok = None
        self._failover_executor_cfg = None
        self._last_snapshot_signature = None

        # ---- V0.3 P6 故障切换桥接（默认仅监测；AUTO 需显式授权才接入执行器）----
        #: 只读快照提供者（注入点）。P7.5-1 起**默认指向真实三轴观测**
        #: （:meth:`_full_snapshot`：后台采集 + 可信度门禁），返回 ``None`` 时
        #: 托盘只回退到轻量占位快照，且该快照**不授权**任何 AUTO 执行。
        self._failover_snapshot_provider = self._full_snapshot
        #: 三轴观测源（惰性构造；注入点 ``_snapshot_collector`` / ``_snapshot_spawn``
        #: 便于离线测试替换采集能力与线程启动方式）。
        self._snapshot_source = None
        self._snapshot_collector = None
        self._snapshot_spawn = None
        self._last_system_probe: Optional[tuple[bool, str]] = None
        #: 最近一次三轴观测结论（含可信度与证据；供 UI 与告警展示）。
        self.last_observation = ObservationResult()
        #: 最近一次故障切换展示状态（由 :meth:`_failover_tick` 更新）。
        self.failover_status = None

        # ---- V0.5-4 双链路恢复整合（接口受限验证 + 恢复协调器 + UU 恢复）----
        #: 整合控制器（惰性接线；**构造零 I/O**，真正的接口受限探测在后台线程）。
        self.dual_path = None
        #: 最近一次整合判定（供日志 / 后续 UI；由 :meth:`_failover_tick` 更新）。
        self.dual_path_tick = None
        #: 接口受限验证能力（惰性构造；注入点便于离线测试替换）。
        self._path_verifier = None

        # ---- V0.5-6 网络事件时间线（纯逻辑；只记录，不判定）----
        #: 「**什么时候断的网 / 什么时候恢复 / 花了多久**」的可复盘台账（方案 §5.6）。
        #: 是否离线仍由真实探测 + 状态机滞回给出（``observe(offline=...)``）；本对象
        #: 只做记录、去重、计时与复盘，不触发任何网络动作。时钟与托盘其余接线同源。
        self.timeline = NetworkTimeline(
            clock=lambda: time.monotonic(), emit=self._emit_timeline_event,
            log=lambda message: self.log.warning("[时间线] %s", message))

        # ---- V0.3 P7 远程保障（默认未接线；由 :meth:`enable_remote_guard` 接入）----
        #: 远控只读探测能力（``None`` = 未接线：不产生任何子进程/文件 I/O）。
        self._remote_ops = None
        self._remote_probe_busy = threading.Event()
        #: 远程保障守卫（接线后非 ``None``）。
        self.remote = None
        #: Latest automatic readiness report; presentation reads this only.
        self.readiness_report = None
        self._last_readiness_warning_signature = None
        self._power_guard_busy = threading.Event()
        #: 后台监控看门狗（纯逻辑；巡检线程由 :meth:`start_supervisor` 启动）。
        self._watchdog = MonitorWatchdog(
            heartbeat_timeout=WATCHDOG_HEARTBEAT_TIMEOUT,
            max_restarts=WATCHDOG_MAX_RESTARTS,
            restart_window=WATCHDOG_RESTART_WINDOW,
            log=lambda message: self.log.info("[watchdog] %s", message))
        self._supervisor_thread = None
        self.last_watchdog = None

        self._lifeline = None
        self._lifeline_was_enabled = bool(self.config.get("lifeline_enabled", False))
        self._lifeline_busy = threading.Event()
        self._lifeline_next = 0.0
        self._automatic_setup_armed = False
        self._automatic_setup_next = 0.0
        #: 重复日志降噪台账：key -> (message, first_at, suppressed)
        self._log_dedupe: dict = {}
        self._log_dedupe_lock = threading.Lock()
        self._automatic_setup_message = "等待后台检查"
        self._interactive_start = False
        self._automatic_setup = None
        self._proxy_failure_count = 0
        self._proxy_restart_at = -300.0
        self._autostart_enabled = None
        self._update_install_busy = threading.Event()
        self.failover = self._build_failover_bridge()

        # ---- V0.6.2 自动更新提醒（只记状态，不发网络）----
        #: 最近一次查到的最新 Release（``campus_update.UpdateInfo`` 或 None）。
        #: 由后台线程写入；仪表盘渲染（1 秒周期）读取后决定横幅是否显示，
        #: 检查线程本身不直接碰 Tk 控件。
        self._update_info = None
        #: 检查线程在途标记（避免一次检查跑两个线程；测试可等待它清零）。
        self._update_busy = threading.Event()
        #: 最近一次检查线程（测试用 ``join`` 等它跑完；生产不依赖它）。
        self._update_thread = None
        #: 兼容旧测试和“立即检查”按钮的下一次检查时刻。
        self._update_next_check_at = (time.monotonic()
                                      + UPDATE_FIRST_CHECK_DELAY_S)
        #: 独立更新调度器；不依赖网络探测工作线程。
        self._update_scheduler_thread = None
        self._update_last_checked_at = None
        self._update_last_reason = ""
        self._update_last_check_ok = False
        #: 注入点：测试可替换为返回假 session 的工厂；默认用专用直连会话。
        self._update_session_factory = None
        #: 注入点：测试可替换为记录调用的 opener；默认打开系统浏览器。
        self._update_opener = webbrowser.open

    # ---------- 故障切换桥接（V0.3 P6）----------
    @staticmethod
    def _executor_config_signature(cfg: dict) -> tuple:
        return (
            cfg.get("ssid"), cfg.get("port"), cfg.get("yys", "mobile"),
            cfg.get("account_format", "plain"), cfg.get("interface"),
            cfg.get("profile"), cfg.get("interval"), cfg.get("threshold"),
            cfg.get("cooldown"), cfg.get("recovery_probe_interval"),
            cfg.get("recovery_failure_threshold"), cfg.get("auth_retry_cooldown"),
        )

    def _uu_state_lock(self):
        lock = getattr(self, "_v06_uu_lock", None)
        if lock is None:
            with _UU_STATE_INIT_LOCK:
                lock = self.__dict__.setdefault("_v06_uu_lock", threading.Lock())
        return lock

    def _build_failover_bridge(self) -> TrayFailoverBridge:
        """按当前配置构造故障切换桥接（默认**仅监测**）。

        执行器工厂指向 :meth:`_build_auto_executor`，但仅在 ``AUTO`` 与
        ``auto_switch_authorized`` **同时**成立时才会被调用（见
        :meth:`campus_tray_failover.TrayFailoverBridge._sync_executor`）；
        默认（仅监测/手动锁定/未授权）**不接入**任何真实执行器。
        """
        cfg = self.get_config()
        policy = FailoverPolicy(
            detection_interval=float(self._interval()),
            failure_threshold=int(self._threshold()),
            auth_cooldown=self._failover_auth_cooldown())
        controller = self._build_dual_path_controller()
        self._failover_executor_cfg = self._executor_config_signature(cfg)
        return TrayFailoverBridge(
            mode=cfg.get("failover_mode", "MONITOR"),
            lock_target=cfg.get("failover_lock"),
            clash_keep=bool(cfg.get("clash_keep", True)),
            authorized=(bool(cfg.get("auto_switch_authorized", False))
                        and not bool(cfg.get("lifeline_enabled", False))),
            executor_factory=self._build_auto_executor,
            policy=policy, timer_table=self._timers,
            remote_guard=getattr(self, "remote", None),
            defer_failback=bool(cfg.get("remote_defer_failback", True)),
            action_gate=(controller.gate if controller is not None else None),
            log=lambda message: self.log.info("[failover] %s", message))

    # ---------- V0.5-4 双链路恢复整合（构造，零 I/O）----------
    def _build_dual_path_controller(self):
        """构造 V0.5-4 双链路恢复整合层（**构造零 I/O**）。

        只把「接口受限验证（V0.5-1）+ 恢复协调器（V0.5-2）+ UU 恢复（V0.5-3）」
        接成一条流水线；**真实探测不在这里发生**，而在后台短命线程
        （:meth:`_verify_paths_async` / :meth:`_uu_recovery_async`）。

        构造失败时返回 ``None``：此时桥接不接入验证前置门（行为与 P6 一致），
        如实记日志，绝不让托盘崩溃。
        """
        if self.dual_path is not None:
            return self.dual_path
        try:
            from campus_dual_path import DualPathRecoveryController

            # 验证能力**惰性解析**：``_build_path_verifier()`` 每次调用取当前能力，
            # 于是运行期替换（含离线测试注入假件）立即生效，且构造仍是零 I/O。
            controller = DualPathRecoveryController(
                verifier=lambda request: self._build_path_verifier().verify(request),
                gate_verifier=(
                    lambda request: self._build_path_verifier().verify_gate(request)),
                uu_restart_enabled=lambda: bool(
                    self.get_config().get("remote_restart_enabled", True)),
                refresh_active_verification=True,
                # 与托盘其余接线同源：整合层与验证前置门共用**本进程**时钟
                # （测试用 VirtualClock 替换 ``tray.time`` 时保持一致）。
                clock=lambda: time.monotonic(),
                log=lambda message: self.log.info("[恢复] %s", message))
        except Exception as exc:                     # 接线失败不得让托盘崩溃
            self.log.warning("双链路恢复整合层构造失败：%s", type(exc).__name__)
            return None
        self.dual_path = controller
        restart_enabled = bool(self.get_config().get("remote_restart_enabled", True))
        self.log.info("双链路恢复整合层已接线：接口受限验证 + 恢复协调器 + UU 恢复"
                      "（UU 自动恢复=%s；路由切换须先通过接口受限验证）",
                      "开启" if restart_enabled else "关闭")
        return controller

    def _build_path_verifier(self):
        """接口受限验证能力（``PathVerifier`` + ``WindowsProbeEngine``，零 I/O 构造）。"""
        if self._path_verifier is None:
            from campus_network import WindowsProbeEngine
            from campus_reconnect import PathVerifier

            self._path_verifier = PathVerifier(
                WindowsProbeEngine(timeout=2), timeout=(2, 3), parallel=True,
                cache_enabled=True)
            # 预热共享 SSL 上下文（certifi 根证书一次性加载约数秒 CPU），
            # 避免首轮 HTTPS 验证在探测线程里同步承担。
            def _warm():
                try:
                    from campus_transport import shared_ssl_context
                    shared_ssl_context()
                except Exception:
                    pass
            threading.Thread(target=_warm, daemon=True,
                             name="campus-ssl-warm").start()
        return self._path_verifier

    def _verify_fresh(self, request):
        """Independent (uncached) verification for recovery confirmations."""
        verifier = self._build_path_verifier()
        try:
            return verifier.verify(request, fresh=True)
        except TypeError:
            return verifier.verify(request)

    def _log_repeated(self, key: str, level: int, message: str,
                      window: float = 300.0) -> bool:
        """重复日志降噪：同 key 同文案在窗口内只记首条，其余计数省略。

        窗口到期或文案变化时记新条并附带此前省略次数。返回是否已记录。
        """
        now = time.monotonic()
        dedupe = getattr(self, "_log_dedupe", None)
        if dedupe is None:
            dedupe = {}
            try:
                self._log_dedupe = dedupe
                self._log_dedupe_lock = threading.Lock()
            except Exception:
                pass
        lock = getattr(self, "_log_dedupe_lock", None) or threading.Lock()
        with lock:
            prev = dedupe.get(key)
            if prev is not None and prev[0] == message \
                    and now - prev[1] < window:
                dedupe[key] = (message, prev[1], prev[2] + 1)
                return False
            suppressed = prev[2] if prev is not None else 0
            dedupe[key] = (message, now, 0)
        if suppressed:
            message = "%s（此前同因重复 %d 次已省略）" % (message, suppressed)
        logger = getattr(self, "log", None)
        log_fn = getattr(logger, "log", None)
        if callable(log_fn):
            log_fn(level, "%s", message)
        else:
            level_fn = getattr(
                logger, logging.getLevelName(level).lower(), None)
            if callable(level_fn):
                level_fn(message)
        return True

    def _heartbeat_keeper_start(self, max_seconds: float = 180.0):
        """同步长操作期间续监测心跳，返回停止 Event。

        自动准备等操作在监测工作线程同步执行数十秒时，心跳陈旧会被
        看门狗误判为卡死并重启监测（2026-12-25 实测陈旧 111 秒）。
        续心跳有界（默认 180 秒），真正卡死仍会被看门狗发现。
        """
        stop = threading.Event()

        def keep():
            deadline = time.monotonic() + max_seconds
            while not stop.wait(5.0):
                if time.monotonic() > deadline:
                    return
                try:
                    self._heartbeat = time.monotonic()
                    self._write_external_heartbeat()
                except Exception:
                    return

        threading.Thread(target=keep, daemon=True,
                         name="campus-heartbeat-keeper").start()
        return stop

    def _build_auto_executor(self):
        """构造 P5 真实组合执行器（**仅**在 AUTO + 显式授权时被调用）。

        复用 CLI 侧同一套构件（P4 SNNU + P5 路由），保证托盘与 CLI 行为一致；
        构造过程含一次只读观察（解析网卡角色与无线源地址），属只读、无副作用。
        真实路由/Metric 变更仍由 P5 ``RouteGuard`` 的事务与单一副作用门把关。
        """
        import campus_reconnect as engine
        from types import SimpleNamespace
        from tools import netdiag
        from campus_network import NetworkObserver, resolve_roles

        cfg = self.get_config()
        runner = netdiag.PowerShellRunner()
        observer = NetworkObserver(runner)
        ssid = cfg.get("ssid") or "SNNU"
        report = netdiag.collect_health(netdiag.PowerShellRunner(timeout=10))
        roles = resolve_roles(report, engine._load_adapters_config())
        eth, wifi = roles.get("ethernet"), roles.get("wifi")
        args = SimpleNamespace(
            ssid=ssid, port=cfg.get("port"), yys=cfg.get("yys", "mobile"),
            account_format=cfg.get("account_format", "plain"),
            interval=int(self._interval()), threshold=int(self._threshold()),
            auth_cooldown=int(self._failover_auth_cooldown()), switch_min_interval=300, yes=True)
        guard = engine._build_route_guard(observer, runner, eth, wifi, args,
                                          self.log, timers=self._timers)
        self.log.warning("智能自动已授权：接入真实组合执行器（受控路由/Metric 变更）")
        return engine._build_composite_executor(observer, report, wifi, args, self.log, guard)

    def _failover_owns_actions(self) -> bool:
        """**自动**副作用是否已由故障切换管理器独占（P7.5-1：全模式恒真）。

        V0.3 P7.5-1 修复 F75-02：旧实现仅 ``AUTO`` 返回 ``True``，于是
        MONITOR / LOCKED 下 V0.2 的 ``_run_repair()`` 自动重连照常触发
        Portal 认证与 Wi-Fi 重连，形成**第二个副作用源**（违反 AGENTS §3.3）。

        修复后：任何模式下**后台自动**副作用都只可能来自 P3 单一副作用门；
        V0.2 自动重连路径已彻底移除，仅保留**显式手动**重连（:meth:`on_reconnect`）。
        """
        return getattr(self, "failover", None) is not None

    # ---------- 真实三轴观测（V0.3 P7.5-1，修复 F75-01）----------
    def snapshot_source(self) -> TraySnapshotSource:
        """惰性构造三轴观测源（构造过程零 I/O）。"""
        if self._snapshot_source is None:
            spawn = self._snapshot_spawn
            self._snapshot_source = TraySnapshotSource(
                collect=lambda: self._collect_health_snapshot(),
                clock=lambda: time.monotonic(),
                generation=lambda: self.config_version(),
                max_age=float(self.config.get("snapshot_max_age",
                                              SNAPSHOT_MAX_AGE)),
                collect_timeout=float(self.config.get("snapshot_timeout",
                                                       SNAPSHOT_COLLECT_TIMEOUT)),
                min_interval=float(self.config.get("snapshot_interval",
                                                    SNAPSHOT_MIN_INTERVAL)),
                spawn=spawn,
                log=lambda message: self.log.info("[观测] %s", message))
        return self._snapshot_source

    def _collect_health_snapshot(self):
        """一次三轴采集（**在后台线程执行**，绝不阻塞 Tk 主线程）。"""
        collector = self._snapshot_collector
        if collector is not None:          # 注入点（离线测试 / 受控环境）
            return collector()
        return self._real_collect_health_snapshot()

    def _real_collect_health_snapshot(self):
        """采集三轴健康所需的网卡、地址、DNS 和路由，再进行只读探测。

        全程**只读**（P0 ``netdiag`` 只读管道 + 只读探测），不切路由、不认证。
        """
        from tools import netdiag
        from campus_network import WindowsProbeEngine, evaluate

        system_probe = self._last_system_probe
        cfg = self.get_config()
        # v0.13.25：health_batch 总预算 8s（首试+重试统一封顶，旧
        # timeout=10 双倍重试最长 30s）；必填失败降级部分快照发布，
        # 不再整轮丢弃拉长发布周期。探针超时 1.5s、两轴并行（evaluate）。
        report = netdiag.collect_health(
            netdiag.PowerShellRunner(timeout=8), allow_partial=True)
        # 网关不开放 80/443 很常见。端口探测只用于详细诊断，不参与健康判定。
        snapshot = evaluate(
            report, WindowsProbeEngine(timeout=1.5), parallel_probes=True,
            system_probe=(lambda: system_probe) if system_probe is not None else None,
            portal_probe=lambda alias, scoped: engine.probe_snnu_portal(
                scoped, alias, cfg.get("ssid") or "SNNU", cfg.get("port")),
            config=engine._load_adapters_config(), gateway_ports=())
        snapshot.proxy_signature = tuple(snapshot.proxy_signature) + (
            _system_proxy_signature(),)
        return snapshot

    def _observe_snapshot(self, now: Optional[float] = None) -> ObservationResult:
        """发起（必要时）并读取一次三轴观测；**永不阻塞**。

        返回 :class:`ObservationResult`：``trusted`` 综合存在性 / 新鲜度 / 代次 /
        采集错误 / 结构完整性。``light_snapshot`` 因缺少 ``recommendation`` 与
        ``generated_at``，结构判定即为**不可信**，永远无法授权 AUTO 执行。
        """
        source = self.snapshot_source()
        try:
            source.request(now)
        except Exception as exc:                     # 采集调度故障不得影响主流程
            self.log.warning("三轴观测调度异常：%s", type(exc).__name__)
        self.last_observation = source.observe(now)
        return self.last_observation

    def _full_snapshot(self):
        """默认快照提供者：返回本轮**可用**的完整三轴快照（阶段 C）。

        - ``FULL``：本轮可信快照；
        - ``DEGRADED``：``usable_snapshot`` 即 LKG（年龄 <= 90s 的只读上下文），
          仅喂给状态机产生动作计划，动作仍由 ``GradedExecutor`` 白名单把关；
        - ``REFUSED``：``None`` → 轻量占位快照（只用于显示，不授权任何副作用）。

        注意：LKG 不是「新鲜可信数据」，``observation.trusted`` 仍为 ``False``；
        双链路整合层 / 时间线 / UU 重启仍按 ``trusted=False`` 保持 fail-closed。
        """
        observation = self._observe_snapshot()
        return observation.usable_snapshot

    def invalidate_snapshot(self, reason: str = "") -> int:
        """作废旧的三轴观测代次（SSID / 模式 / 配置变化后调用）。"""
        if self._snapshot_source is None:
            return 0
        return self._snapshot_source.invalidate(reason)

    def _build_failover_snapshot(self, online: bool):
        """构造喂给状态机的只读快照。

        - 提供者返回完整三轴快照 → 直接采用（AUTO 可据此执行）；
        - 提供者返回 ``None`` 或抛错 → 轻量占位快照（**仅显示**，不授权切换）。
        """
        provider = self._failover_snapshot_provider
        snapshot = None
        if provider is not None:
            try:
                snapshot = provider()
            except Exception as exc:
                self.log.warning("故障切换快照提供者异常：%s", type(exc).__name__)
                snapshot = None
        observation = getattr(self, "last_observation", None)
        if observation is None or (provider != self._full_snapshot
                                   and observation.snapshot is not snapshot):
            # 外部注入的提供者（兼容路径 / 测试）：只做**结构**判定，
            # 不假定新鲜度 —— 轻量占位快照仍会被判为不可信。
            observation = ObservationResult(
                snapshot=snapshot,
                trusted=bool(snapshot is not None and is_full_snapshot(snapshot)),
                reason=("NO_DATA" if snapshot is None else "EXTERNAL_PROVIDER"),
                detail="" if snapshot is None else "外部注入快照（未经新鲜度校验）")
            self.last_observation = observation
        if snapshot is None:
            return light_snapshot(system_online=bool(online),
                                  system_source="托盘轻量探测（占位，不授权切换）")
        return snapshot

    def _failover_tick(self, now: float, online: bool):
        """推进一轮故障切换状态机并刷新展示（不额外产生副作用）。"""
        bridge = getattr(self, "failover", None)
        if bridge is None:
            return None
        self._remote_poll(now)      # V0.3 P7：先刷新远控状态（按间隔节流）
        snapshot = self._build_failover_snapshot(online)
        from campus_tray_observer import snapshot_signature
        sig = snapshot_signature(snapshot)
        prev_sig = getattr(self, "_last_snapshot_signature", None)
        if sig:
            if prev_sig is not None and sig != prev_sig:
                invalidate = getattr(bridge, "invalidate_executor", None)
                if callable(invalidate):
                    invalidate()
            self._last_snapshot_signature = sig
        observation = getattr(self, "last_observation", None)
        trusted = bool(observation is not None and observation.trusted)
        obs_mode = (str(getattr(observation, "mode", "") or "")
                    if observation is not None else "")
        reason = observation.reason_text if observation is not None else ""
        grace_left = float(getattr(observation, "grace_left", 0.0) or 0.0)
        # AUTO 需要识别目标网卡。已确认只有 Wi-Fi 的电脑仅执行无线恢复。
        if trusted and bridge.mode is FailoverMode.AUTO:
            ok, auto_reason = is_auto_executable_snapshot(snapshot)
            if not ok:
                trusted = False
                obs_mode = MODE_REFUSED
                reason = "AUTO 快照契约不满足：%s" % auto_reason
                self.log.warning(reason)
        # 阶段 C：DEGRADED 必须同时满足「显式开关 + LKG 可定位目标接口 +
        # 宽限未耗尽」才登记；任一不满足立即退回严格 fail-closed。
        if obs_mode == MODE_DEGRADED:
            usable = getattr(observation, "usable_snapshot", None)
            ok, auto_reason = is_auto_executable_snapshot(usable)
            if not self.config.get("graded_recovery_enabled", True):
                obs_mode = MODE_REFUSED
                reason = "DEGRADED 降级恢复已被配置关闭"
            elif not ok or grace_left <= 0:
                obs_mode = MODE_REFUSED
                reason = "DEGRADED LKG 不满足 AUTO 契约或宽限耗尽：%s" % auto_reason
        epoch = int(getattr(getattr(self, "dual_path", None),
                            "network_epoch", 0) or 0)
        # 可信度门禁（P7.5-1 / 阶段 C）：不可信时按观测模式选择拒绝或白名单执行器。
        bridge.set_snapshot_trust(trusted, reason, mode=obs_mode,
                                  grace_left=grace_left, epoch=epoch, now=now)
        if not trusted:
            if bridge.graded_active:
                self.log.info(
                    "三轴快照不可信（%s）：DEGRADED 有界降级，仅放行白名单动作"
                    "（剩余宽限 %.0fs，epoch=%d）", reason, grace_left, epoch)
            else:
                self.log.info("三轴快照不可信（%s）：本轮不执行任何网络副作用",
                              reason)
        elif self.config.get("remote_restart_enabled", True):
            with self._uu_state_lock():
                already_outage = bool(getattr(self, "_v06_had_outage", False))
            if (not already_outage
                    and getattr(getattr(snapshot, "ethernet", None), "state", None) is not HealthState.HEALTHY
                    and getattr(getattr(snapshot, "wifi", None), "state", None) in (
                        HealthState.CAPTIVE_PORTAL, HealthState.INTERNET_UNREACHABLE, HealthState.DNS_FAILURE)):
                # 系统 TCP 探测仍可能显示在线。用绑定 Wi-Fi 的证据登记掉线。
                self._note_outage_for_uu()
        result = bridge.tick(now, snapshot)
        self.failover_status = bridge.status()
        if result is not None and result.executed:
            self.log.info("故障切换已执行动作：%s",
                          ", ".join(o.kind.value for o in result.executed))
        # V0.5-4：整合层仍收到 trusted=False —— 不安排验证、不切换、不重启 UU。
        self._dual_path_step(now, snapshot, trusted=trusted, result=result)
        # V0.5-6：把本轮观测记入网络事件时间线（只记录，不判定；零 I/O）。
        timeline_detail = reason
        if obs_mode == MODE_DEGRADED:
            timeline_detail = "%s；观测模式 DEGRADED（LKG 剩余宽限 %.0fs）" % (
                reason, grace_left)
        self._timeline_observe(now, online, trusted=trusted, snapshot=snapshot,
                               result=result, detail=timeline_detail)
        return result

    # ---------- V0.5-4：双链路恢复整合（路径验证 + 恢复协调器 + UU 恢复）----------
    def _dual_path_step(self, now, snapshot, *, trusted, result):
        """本轮整合判定（纯逻辑）：把状态迁移翻译成恢复事件与验证安排。

        快照不可信时整合层**什么都不做**（fail-closed）：不安排验证、不产生 UU 重启
        请求；此时桥接的单一副作用门也已换成拒绝执行器（P7.5-1），双保险。
        """
        controller = getattr(self, "dual_path", None)
        if controller is None or result is None:
            return None
        try:
            tick = controller.tick(result, snapshot, trusted=bool(trusted), now=now)
        except Exception as exc:                     # 判定故障不得影响监测主流程
            self.log.warning("恢复整合层判定异常：%s", type(exc).__name__)
            return None
        self.dual_path_tick = tick
        if tick.verify_requests:
            self._verify_paths_async(tick.verify_requests)
        return tick

    def _verify_paths_async(self, requests):
        """在独立短命线程里**依次**做本轮要求的接口受限验证，并交回整合层（V0.5-4）。

        同一时刻只允许一轮在途验证（``busy``）；某个接口的验证失败/异常一律如实记
        日志，**不**影响监测与状态机主流程，也不影响同一轮里另一条链路的验证。
        """
        busy = getattr(self, "_verify_path_busy", None)
        if busy is None:
            busy = self._verify_path_busy = threading.Event()
        if busy.is_set():
            TrayApp._log_repeated(self, "verify-busy", logging.INFO,
                               "[恢复] 已有接口受限验证在途：本次跳过（下一轮重试）")
            self.dual_path.cancel_verifications(requests)
            return
        busy.set()
        controller = self.dual_path

        def _run():
            try:
                verifier = self._build_path_verifier()
                for request in requests:
                    result = verifier.verify(request)
                    if result.allows_recovery:
                        TrayApp._log_repeated(self,
                            "verify-ok-%s" % request.role, logging.INFO,
                            "[恢复] %s 接口受限验证通过：%s"
                            % (request.role, result.reason))
                    else:
                        TrayApp._log_repeated(self,
                            "verify-fail-%s" % request.role, logging.WARNING,
                            "[恢复] %s 接口受限验证未通过：%s"
                            % (request.role, result.reason))
                    follow = controller.on_verification(
                        result, now=time.monotonic(), request_epoch=request.network_generation)
                    self._uu_recovery_after_verification(follow, result)
            except Exception as exc:   # 验证不得影响监测主流程（防御性边界）
                self.log.warning("[恢复] 接口受限验证异常：%s", type(exc).__name__)
                controller.cancel_verifications(requests)
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-path-verify").start()
        except Exception as exc:
            self.log.warning("[恢复] 接口受限验证线程启动失败：%s", type(exc).__name__)
            controller.cancel_verifications(requests)
            busy.clear()

    def _uu_recovery_after_verification(self, follow, verification):
        """恢复流水线的**最后一步**：验证通过 ⇒ 无清退唤起 UU 远程（默认关闭）。"""
        if self.get_config().get("lifeline_enabled", False):
            return  # online guard owns recovery; interface checks only supply evidence
        request = getattr(follow, "uu_request", None)
        if request is None:
            return
        with self._uu_state_lock():
            had_outage = bool(getattr(self, "_v06_had_outage", False))
            was_running = bool(getattr(self, "_v06_uu_was_running", False))
            if not had_outage or not was_running:
                self._v06_had_outage = False
                self._v06_uu_was_running = False
        if (had_outage and was_running
                and getattr(verification, "allows_recovery", False)
                and getattr(self, "_uu_health_armed_epoch", None)
                != request.network_epoch):
            # 恢复事件已确认：武装 UU 健康检查（独立开关、默认开，
            # 不依赖 remote_restart_enabled 的无清退唤起；同世代只武装一次）。
            self._uu_health_armed_epoch = request.network_epoch
            self._schedule_uu_service_health()
        if not getattr(follow, "schedules_uu_restart", False):
            self.log.info("[恢复] 已满足恢复条件，但 UU 自动恢复未开启"
                          "（remote_restart_enabled=False）：不清退")
            return
        # V0.6：恢复事件触发条件（断网再恢复 + 恢复前 UU 在运行 + 验证通过）。
        try:
            _cooldown_ok, _ = self._get_restart_guard().allow()
        except Exception:
            _cooldown_ok = False
        _decision = uu_decide(
            had_outage=had_outage,
            was_running_before_outage=was_running,
            verified_recovery=bool(getattr(verification, "allows_recovery", False)),
            remote_restart_enabled=True,
            cooldown_ok=bool(_cooldown_ok),
            epoch_already_restarted=self._uu_recovery_ledger().seen(
                request.network_epoch))
        if not _decision.should_restart:
            self.log.info("[UU V0.6] 不重启：%s", _decision.reason)
            return
        with self._uu_state_lock():
            if not getattr(self, "_v06_had_outage", False) or not getattr(self, "_v06_uu_was_running", False):
                return
            self._v06_had_outage = False
            self._v06_uu_was_running = False
        self._uu_recovery_async(request, verification)

    def _uu_recovery_async(self, request, verification):
        """后台执行一次「验证通过后的 UU 恢复」（仅唤起）。"""
        busy = getattr(self, "_uu_recovery_busy", None)
        if busy is None:
            busy = self._uu_recovery_busy = threading.Event()
        if busy.is_set():
            self.log.info("[恢复] 已有 UU 恢复在途：本次跳过")
            return
        busy.set()
        controller = self.dual_path
        verify_gate = controller.build_recheck(request.active_path)

        def recheck():
            current = controller.status()
            if (not self.config.get("remote_restart_enabled", True)
                    or current.network_epoch != request.network_epoch
                    or current.active_path != request.active_path):
                return False, "UU 恢复开关或活动网络已变化"
            return verify_gate()

        def _run():
            try:
                self._timeline_uu_started(request)
                sent = (verification.allows_recovery and
                        self._wake_policy().attempt(self, recheck, sustained=False))
                if sent:
                    self._uu_recovery_ledger().consume(request.network_epoch)
                detail = "已请求唤起，外连待确认" if sent else "未唤起，保留现有进程"
                self._timeline_uu_outcome(restarted=False, ok=sent,
                                          action="wake", detail=detail)
                controller.note_uu_outcome(False, detail=detail)
            except Exception as exc:       # 清退不得影响监测主流程（防御性边界）
                self.log.warning("[恢复] UU 远程恢复异常：%s", type(exc).__name__)
                controller.note_uu_outcome(
                    False, detail="异常：%s" % type(exc).__name__)
                self._timeline_uu_outcome(restarted=False, ok=False,
                                          action="exception",
                                          detail="异常：%s" % type(exc).__name__)
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-uu-recovery").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("[恢复] UU 恢复线程启动失败：%s", type(exc).__name__)

    def _schedule_uu_tier2_check(self, ops, status) -> None:
        """Tier1 重启后 60 秒再确认一次，未回来则升 Tier2（同一事件升级）。"""
        if not bool(self.config.get("uu_escalation_enabled", True)):
            return

        def _check():
            try:
                if self.stop_event.is_set() or self._cancelled():
                    return
                from campus_remote_app import discover as _discover3

                after = _discover3(ops)
                names = {proc.name for proc in after.user_processes}
                try:
                    _sess = engine.direct_session()
                    try:
                        _ok, _detail = engine.internet_ok(_sess)
                    finally:
                        _close = getattr(_sess, "close", None)
                        if callable(_close):
                            _close()
                except Exception:
                    _ok = False
                confirmed = uu_confirm_back(
                    names, {proc.name for proc in status.user_processes}, bool(_ok))
                decision = uu_should_escalate(confirmed, 60.0, confirmed)
                if not decision.escalate:
                    self.log.info("[UU] %s", decision.reason)
                    return
                self.log.warning("[UU] %s", decision.reason)
                self._uu_tier2_last_direct_ok = bool(_ok)
                try:
                    self._uu_tier2_restart(ops, status)
                finally:
                    self._uu_tier2_last_direct_ok = None
            except Exception as exc:  # noqa: BLE001
                self.log.warning("[UU] Tier2 检查异常：%s", type(exc).__name__)

        timer = threading.Timer(60.0, _check)
        timer.daemon = True
        timer.start()

    def _uu_recovery_ledger(self):
        """UU 恢复的**世代去重**台账（进程内；与冷却守卫正交，方案 §31）。"""
        ledger = getattr(self, "_uu_restart_ledger", None)
        if ledger is None:
            from campus_remote_app import RecoveryRestartLedger

            ledger = self._uu_restart_ledger = RecoveryRestartLedger()
        return ledger

    # ---------- V0.5-6：网络事件时间线（只记录，不判定；零 I/O）----------
    def _emit_timeline_event(self, text: str, level: str = "info") -> None:
        """时间线的**唯一日志出口**（级别随事件；绝不写入凭据/Cookie）。"""
        line = "[时间线] %s" % text
        if level == "error":
            self.log.error(line)
        elif level == "warning":
            self.log.warning(line)
        else:
            self.log.info(line)

    def _path_roles(self):
        """当前 ``(主链路, 备用链路)``：整合层优先，其次状态机展示状态；未知为 ``None``。"""
        active = standby = None
        controller = getattr(self, "dual_path", None)
        if controller is not None:
            try:
                status = controller.status()
            except Exception:                    # 状态读取失败不得让调用方崩溃
                status = None
            if status is not None:
                active, standby = status.active_path, status.standby_path
        fs = getattr(self, "failover_status", None)
        if active is None:
            active = getattr(fs, "primary", None)
        if standby is None:
            standby = getattr(fs, "backup", None)
        return active, standby

    def _timeline_observe(self, now, online, *, trusted=None, detail="",
                          snapshot=None, result=None):
        """把本轮**只读**观测写进时间线（判定仍在真实探测 + 状态机里）。

        ``online`` 传 ``None`` 表示"本次不更新断网/恢复状态"（只补里程碑）。
        """
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return None
        try:
            observation = getattr(self, "last_observation", None)
            if snapshot is None:
                snapshot = getattr(observation, "snapshot", None)
            if trusted is None:
                trusted = getattr(observation, "trusted", None)
                detail = detail or getattr(observation, "reason_text", "") or ""
            verification = {}
            status = None
            if self.dual_path is not None:
                try:
                    status = self.dual_path.status(now=now)
                except Exception as exc:      # 整合层异常不得阻断时间线记录
                    self.log.warning("时间线读取整合层状态异常：%s", type(exc).__name__)
            if status is not None:
                verification = {"ethernet": status.ethernet, "wifi": status.wifi}
            active_path, standby_path = self._path_roles()
            fs = getattr(self, "failover_status", None)
            tick = getattr(self, "dual_path_tick", None)
            return timeline.observe(
                now=now,
                offline=(None if online is None else (not bool(online))),
                failover_state=getattr(fs, "state", None),
                ethernet_state=getattr(getattr(snapshot, "ethernet", None),
                                       "state", None),
                wifi_state=getattr(getattr(snapshot, "wifi", None), "state", None),
                active_path=active_path, standby_path=standby_path,
                verification=verification,
                op_plan=getattr(result, "plan", ()) or (),
                op_outcomes=getattr(result, "executed", ()) or (),
                recovery_event=getattr(tick, "event", None),
                recovery_steps=getattr(tick, "steps", ()) or (),
                trusted=trusted, detail=detail,
                final_state=str(getattr(getattr(fs, "state", None), "value", "") or ""))
        except Exception as exc:      # 时间线记录不得影响监测主流程（防御性边界）
            self.log.warning("时间线记录异常：%s", type(exc).__name__)
            return None

    def _timeline_paused(self, now) -> None:
        """监测被暂停：时间线一并停记（**不**伪造恢复时刻，方案 §5.6）。"""
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return
        try:
            timeline.note_paused(now=now)
        except Exception as exc:
            self.log.warning("时间线暂停记录异常：%s", type(exc).__name__)

    def _timeline_reconnect(self, ok, detail, elapsed=None) -> None:
        """一次重连尝试的结局入时间线（``ok`` 只代表 Portal 认证完成，见方案 §1）。"""
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return
        try:
            timeline.note_reconnect(bool(ok), detail=detail or "", elapsed=elapsed)
        except Exception as exc:
            self.log.warning("时间线重连记录异常：%s", type(exc).__name__)

    def _timeline_uu_started(self, request=None, *, active_path=None,
                             network_epoch=None, reason=None) -> None:
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return
        try:
            timeline.note_uu_started(request, active_path=active_path,
                                     network_epoch=network_epoch, reason=reason)
        except Exception as exc:
            self.log.warning("时间线 UU 记录异常：%s", type(exc).__name__)

    def _timeline_uu_outcome(self, outcome=None, **kwargs) -> None:
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return
        try:
            timeline.note_uu_outcome(outcome, **kwargs)
        except Exception as exc:
            self.log.warning("时间线 UU 记录异常：%s", type(exc).__name__)

    def timeline_report_lines(self, limit: int = 1):
        """最近故障事件的**复盘时间线**（诊断页 / 日志用；不含凭据/Cookie）。"""
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return ["时间线未接线"]
        try:
            return list(timeline.report_lines(limit=limit))
        except Exception:
            return ["时间线读取失败：\n%s" % traceback.format_exc()]

    def timeline_status_lines(self, limit: int = 3):
        """仪表盘用短摘要（最近一次断网结论 + 最近事件）；失败时返回空表。"""
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return []
        try:
            return list(timeline.status_lines(limit=limit))
        except Exception:
            self.log.warning("时间线摘要读取异常")
            return []

    # ---------- V0.5-5：UI 状态映射 + 主界面 + 手动操作 ----------
    def ui_state(self, *, now: Optional[float] = None):
        """把当前只读状态映射成仪表盘视图模型（**零 I/O**，方案 §5.5）。

        只读 ``last_observation`` / ``failover_status`` / ``dual_path_tick`` /
        整合层 ``status()``；**不**发起探测、**不**碰 Tk、**不**清退进程 ——
        因此可以在 Tk 主线程与 pystray 菜单线程里安全调用。
        """
        from campus_ui_state import build_ui_state

        moment = time.monotonic() if now is None else float(now)
        controller = getattr(self, "dual_path", None)
        status = None
        if controller is not None:
            try:
                status = controller.status(now=moment)
            except Exception as exc:                 # 状态映射不得让 UI 崩溃
                self.log.warning("整合层状态读取异常：%s", type(exc).__name__)
                status = None
        verification = {}
        uu_enabled = False
        uu_last_ok = None
        network_epoch = 0
        events = []
        max_age = None
        if status is not None:
            verification = {"ethernet": status.ethernet, "wifi": status.wifi}
            uu_enabled = bool(status.uu_enabled)
            uu_last_ok = status.last_uu_ok
            network_epoch = int(status.network_epoch)
            event = getattr(status, "event", None)
            if event is not None:
                events.append("最近恢复事件：%s" % getattr(event, "value", event))
            steps = getattr(status, "steps", ()) or ()
            if steps:
                events.append("恢复阶段：%s"
                              % " → ".join(str(getattr(s, "value", s)) for s in steps))
            gate = getattr(controller, "gate", None)
            max_age = getattr(gate, "max_age", None)
        observation = getattr(self, "last_observation", None)
        snapshot = observation.snapshot if observation is not None and observation.trusted else None
        fs = getattr(self, "failover_status", None)
        failover_state = getattr(fs, "state", None)
        observation_note = ""
        windows_egress_alias = None
        if snapshot is None:
            active_path = standby_path = failover_state = None
            observation_note = observation.reason_text if observation is not None else "等待网络采集"
        else:
            egress = getattr(getattr(snapshot, "system", None), "egress", None)
            egress_index = getattr(egress, "if_index", None)
            observed = {axis.if_index: role for role in ("ethernet", "wifi")
                        if (axis := getattr(snapshot, role, None)) is not None and axis.if_index}
            active_path = observed.get(egress_index)
            if egress_index and not getattr(egress, "error", None):
                windows_egress_alias = getattr(egress, "interface_alias", None)
            standby_path = (next((role for role in observed.values() if role != active_path), None)
                            if active_path is not None else None)
        tick = getattr(self, "dual_path_tick", None)
        verify_roles = tuple(getattr(status, "pending_roles", ()) or ())
        uu_request = getattr(tick, "uu_request", None) if tick is not None else None
        recovery_event = None
        if tick is not None:
            event = getattr(tick, "event", None)
            if event is not None:
                recovery_event = str(getattr(event, "value", event))
        warnings = list(getattr(fs, "warnings", ()) or ()) if fs is not None else []
        events.extend(str(item) for item in (getattr(fs, "remote_warnings", ()) or ()))
        worker = self.worker_status()
        kwargs = {}
        if max_age is not None:
            kwargs["max_age"] = float(max_age)
        model = build_ui_state(
            now=moment, ethernet=getattr(snapshot, "ethernet", None),
            wifi=getattr(snapshot, "wifi", None), verification=verification,
            active_path=active_path, standby_path=standby_path,
            windows_egress_alias=windows_egress_alias,
            failover_state=failover_state,
            mode_label=tray_mode_label(self._current_mode()),
            monitor_label=str(worker.get("label") or ""),
            monitor_alive=bool(worker.get("alive")),
            paused=bool(self.config.get("paused")),
            observation_note=observation_note,
            recovery_event=recovery_event, verify_roles=verify_roles,
            uu_enabled=uu_enabled, uu_last_ok=uu_last_ok,
            uu_pending=uu_request is not None, events=events,
            warnings=warnings, network_epoch=network_epoch,
            ssid=self.config.get("ssid") or "SNNU",
            manual=getattr(self, "manual_verification", None) or {}, **kwargs)
        lifeline = self._lifeline
        if (lifeline is not None and self.config.get("lifeline_enabled")
                and not self.config.get("paused")
                and 0 <= moment - getattr(self, "_lifeline_observed_at", -100) < 45):
            from dataclasses import replace
            from campus_ui_state import StepView, UuView
            available = getattr(self, "_uu_available", None)
            healthy = lifeline.last_network is True and (lifeline.last_uu is True or available is False)
            overall = "HEALTHY" if healthy else "RECOVERING"
            if lifeline.last_network is None or (lifeline.last_uu is None and available is not False):
                overall = "UNKNOWN"
            uu_detail = getattr(self, "_uu_detail", "") if lifeline.last_network is True else ""
            model = replace(model, overall=overall,
                            mode_label="在线守护",
                            headline=("网络连接正常，正在持续守护" if healthy else
                                      "公网正常，UU " + uu_detail if uu_detail else "正在检查并恢复网络或 UU 连接"),
                            pipeline=(StepView("detect", "检查连接", "done" if lifeline.last_network is not None else "active"),
                                      StepView("internet", "保持网络在线", "done" if lifeline.last_network is True else "active"),
                                      StepView("uu", "保持 UU 在线", "disabled" if available is False
                                               else "done" if lifeline.last_uu is True else "active")),
                            uu=UuView(enabled=available is not False,
                                      label=("未检测到 UU" if available is False else
                                             "状态待确认" if lifeline.last_uu is None else
                                             "已建立连接" if lifeline.last_uu else "正在恢复"),
                                      tone=("unknown" if lifeline.last_uu is None else
                                            "ok" if lifeline.last_uu else "busy"),
                                      last_ok=lifeline.last_uu,
                                      detail="未检测到 UU，当前仅守护网络" if available is False else uu_detail))
        return model

    def ui_state_lines(self) -> List[str]:
        """仪表盘状态的可日志化摘要（诊断用；**不**含凭据/Cookie）。"""
        try:
            return self.ui_state().lines()
        except Exception:
            return ["UI 状态映射失败：\n%s" % traceback.format_exc()]

    def _link_text(self, item=None):
        """菜单：主链路 / 备用链路（只读）。"""
        try:
            state = self.ui_state()
        except Exception:
            return "主/备链路：未知"
        return "主链路：%s · 备用：%s" % (
            PATH_LABEL.get(state.active_path, "未知"),
            PATH_LABEL.get(state.standby_path, "未知"))

    def _internet_text(self, item=None):
        """菜单：Internet 是否**真正**可用（真值来自接口受限验证）。"""
        try:
            state = self.ui_state()
        except Exception:
            return "Internet：未知"
        card = state.card(state.active_path) if state.active_path else None
        return "Internet：%s" % (card.field("Internet") if card is not None else "未验证")

    def _uu_text(self, item=None):
        """菜单：UU 远程自动恢复状态。"""
        try:
            state = self.ui_state()
        except Exception:
            return "UU 远程：未知"
        return "UU 远程：%s" % state.uu.label

    def _active_role_hint(self) -> str:
        """当前活动路径（用于手动验证 / 手动清退选目标；fail-closed 回退 ethernet）。"""
        controller = getattr(self, "dual_path", None)
        if controller is not None:
            try:
                active = controller.status().active_path
            except Exception:
                active = None
            if active in PATH_LABEL:
                return active
        primary = getattr(getattr(self, "failover_status", None), "primary", None)
        if primary in PATH_LABEL:
            return primary
        return "ethernet"

    # ---- 主界面（仪表盘） ---- #
    def on_dashboard(self, icon=None, item=None):
        """打开主界面：只把动作投递到界面线程（网络线程不直接碰界面）。

        签名保持 pystray 的 (icon, item) 两参，页面跳转走 open_page。
        """
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            self._ui_post(lambda: controller.show_page("overview"))
            return
        if self.root is None:
            self.log.info("无界面根窗口：忽略“打开主界面”请求")
            return
        self._ui_post(self._open_dashboard)

    def _open_dashboard(self):
        """构建主窗口仪表盘（顶部状态灯 + 双网卡卡片 + 恢复流水线 + 操作按钮）。"""
        if self.root is None:
            return
        if ui_backend() == "customtkinter":
            try:
                return self._open_dashboard_ctk()
            except Exception as exc:  # noqa: BLE001 - 回退原生 ttk
                self.log.warning("CustomTkinter 仪表盘打开失败，回退 ttk：%s",
                                 type(exc).__name__)
        win = self.dashboard_win
        if win is not None:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
                    win.focus_force()
                    return
            except tk.TclError:
                pass
        from campus_ui_state import CARD_ROWS, PIPELINE_LABELS

        win = tk.Toplevel(self.root)
        self.dashboard_win = win
        win.title("%s · 双链路监控" % APP_NAME)
        win.geometry("%dx%d" % (DASHBOARD_WIDTH, DASHBOARD_HEIGHT))
        win.minsize(DASHBOARD_MIN_WIDTH, DASHBOARD_MIN_HEIGHT)
        win.protocol("WM_DELETE_WINDOW", self._close_dashboard)
        outer = ttk.Frame(win, padding=12)
        outer.grid(sticky="nsew")
        win.rowconfigure(0, weight=1)
        win.columnconfigure(0, weight=1)

        header = ttk.Frame(outer)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)
        ttk.Label(header, text=APP_NAME,
                  font=("Microsoft YaHei", 13, "bold")).grid(row=0, column=0, sticky="w")
        self._dash_light = tk.Canvas(header, width=18, height=18, highlightthickness=0)
        self._dash_light.grid(row=0, column=2, sticky="e", padx=(8, 4))
        self._dash_overall = tk.StringVar(value="未知")
        ttk.Label(header, textvariable=self._dash_overall,
                  font=("Microsoft YaHei", 11, "bold")).grid(row=0, column=3, sticky="e")
        self._dash_headline = tk.StringVar(value="正在读取状态…")
        ttk.Label(header, textvariable=self._dash_headline, foreground="#8b949e").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(2, 8))

        cards = ttk.Frame(outer)
        cards.grid(row=1, column=0, sticky="ew")
        cards.columnconfigure(0, weight=1)
        cards.columnconfigure(1, weight=1)
        refs = {}
        for column, role in enumerate(("ethernet", "wifi")):
            frame = ttk.LabelFrame(
                cards, text=("以太网" if role == "ethernet" else "SNNU Wi-Fi"), padding=8)
            frame.grid(row=0, column=column, sticky="nsew",
                       padx=(0, 6) if column == 0 else (6, 0))
            title = ttk.Label(frame, text="—", font=("Microsoft YaHei", 10, "bold"))
            title.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
            rows, link_label = {}, None
            for index, label in enumerate(CARD_ROWS, start=1):
                name = ttk.Label(frame, text=("Wi-Fi" if label == "链路" else label),
                                 foreground="#8b949e")
                name.grid(row=index, column=0, sticky="e", padx=(0, 6), pady=1)
                var = tk.StringVar(value="—")
                ttk.Label(frame, textvariable=var).grid(row=index, column=1, sticky="w", pady=1)
                rows[label] = var
                if label == "链路":
                    link_label = name
            refs[role] = {"title": title, "rows": rows, "link_label": link_label}

        pipeline = ttk.LabelFrame(outer, text="恢复流水线", padding=8)
        pipeline.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        step_widgets = {}
        for index, (key, label) in enumerate(PIPELINE_LABELS):
            widget = ttk.Label(pipeline, text="%s\n—" % label, justify="center")
            widget.grid(row=0, column=index * 2, padx=4)
            step_widgets[key] = widget
            if index < len(PIPELINE_LABELS) - 1:
                ttk.Label(pipeline, text="→", foreground="#8b949e").grid(
                    row=0, column=index * 2 + 1)
        refs["steps"] = step_widgets

        self._dash_uu = tk.StringVar(value="UU 远程自动恢复：—")
        ttk.Label(outer, textvariable=self._dash_uu).grid(row=3, column=0, sticky="w",
                                                          pady=(8, 0))
        self._dash_monitor = tk.StringVar(value="监测：—")
        ttk.Label(outer, textvariable=self._dash_monitor, foreground="#8b949e").grid(
            row=4, column=0, sticky="w")
        self._dash_events = tk.StringVar(value="")
        ttk.Label(outer, textvariable=self._dash_events, foreground="#8b949e",
                  justify="left").grid(row=5, column=0, sticky="w")
        # V0.5-6：网络事件时间线（什么时候断的网 / 什么时候恢复 / 花了多久）。
        ttk.Label(outer, text="网络时间线（断网 / 恢复）", foreground="#8b949e").grid(
            row=6, column=0, sticky="w", pady=(6, 0))
        self._dash_timeline = tk.StringVar(value="—")
        ttk.Label(outer, textvariable=self._dash_timeline, foreground="#8b949e",
                  justify="left", wraplength=DASHBOARD_WIDTH - 60).grid(
                      row=7, column=0, sticky="w")
        ttk.Label(outer, text="最近手动验证（逐站）", foreground="#8b949e").grid(
            row=8, column=0, sticky="w", pady=(6, 0))
        self._dash_manual = tk.StringVar(value="—")
        ttk.Label(outer, textvariable=self._dash_manual, foreground="#8b949e",
                  justify="left").grid(row=9, column=0, sticky="w")

        buttons = ttk.Frame(outer)
        buttons.grid(row=10, column=0, sticky="ew", pady=(12, 0))
        ttk.Button(buttons, text="立即检测", command=self.on_detect_now).grid(
            row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text="立即验证以太网",
                   command=lambda: self.on_verify_now("ethernet")).grid(
                       row=0, column=1, padx=6)
        ttk.Button(buttons, text="立即验证 SNNU Wi-Fi",
                   command=lambda: self.on_verify_now("wifi")).grid(
                       row=0, column=2, padx=6)
        ttk.Button(buttons, text="手动重连", command=self.on_reconnect).grid(
            row=0, column=3, padx=6)
        ttk.Button(buttons, text="重启 UU Remote",
                   command=self.on_restart_uu_remote).grid(row=0, column=4, padx=6)
        ttk.Button(buttons, text="设置", command=self.on_settings).grid(
            row=0, column=5, padx=6)
        ttk.Button(buttons, text="打开日志", command=self.on_open_log).grid(
            row=0, column=6, padx=6)
        ttk.Button(buttons, text="关闭", command=self._close_dashboard).grid(
            row=0, column=7, padx=6)

        self._dash_widgets = refs
        self._refresh_dashboard()

    def _open_dashboard_ctk(self):
        """Open the shared light desktop shell; state rendering remains read-only."""
        if self.root is None:
            return
        if self.dashboard_win is not None:
            try:
                if self.dashboard_win.winfo_exists():
                    self.dashboard_win.deiconify()
                    self.dashboard_win.lift()
                    self.dashboard_win.focus_force()
                    return
            except tk.TclError:
                pass
        from campus_desktop_ui import build_dashboard
        build_dashboard(self)

    def _dashboard_timeline_lines(self, limit: int = 5):
        """仪表盘时间线：真实事件（断网/假死/切换/恢复/UU 重启），最新在上。

        用 ``timeline.recent``（时间正序）再倒序；无时间线或无事件返回空表，
        渲染时显示占位文案。只读，不写日志、不触发动作。
        """
        timeline = getattr(self, "timeline", None)
        if timeline is None:
            return []
        try:
            events = timeline.recent(limit)
        except Exception:
            return []
        return [event.line() for event in reversed(events)]

    def _render_dashboard_ctk(self, state) -> None:
        if getattr(self, "_dash_ctk_widgets", None) is not None:
            from campus_desktop_ui import render_dashboard
            render_dashboard(self, state)

    def _close_dashboard(self):
        win = self.dashboard_win
        self.dashboard_win = None
        self._dash_widgets = None
        self._dash_ctk_widgets = None
        refresh = self._dash_refresh_id
        self._dash_refresh_id = None
        if refresh is not None and win is not None:
            try:
                win.after_cancel(refresh)
            except Exception:
                pass
        if win is not None:
            try:
                win.destroy()
            except tk.TclError:
                pass

    def _refresh_dashboard(self):
        """按周期把状态映射渲染到主界面（**只读**：不做任何网络操作）。"""
        win = self.dashboard_win
        if win is None or self.stop_event.is_set():
            return
        try:
            if not win.winfo_exists():
                self._close_dashboard()
                return
        except tk.TclError:
            self._close_dashboard()
            return
        if getattr(self, "_dash_ctk_widgets", None) is not None:
            try:
                self._render_dashboard_ctk(self.ui_state())
            except Exception:                # 渲染故障不得让托盘崩溃
                self.log.warning("主界面渲染异常：\n%s", traceback.format_exc())
            try:
                self._dash_refresh_id = win.after(
                    DASHBOARD_REFRESH_MS, self._refresh_dashboard)
            except tk.TclError:
                self._dash_refresh_id = None
            return
        try:
            self._render_dashboard(self.ui_state())
        except Exception:                    # 渲染故障不得让托盘崩溃
            self.log.warning("主界面渲染异常：\n%s", traceback.format_exc())
        try:
            self._dash_refresh_id = win.after(DASHBOARD_REFRESH_MS, self._refresh_dashboard)
        except tk.TclError:
            self._dash_refresh_id = None

    def _render_dashboard(self, state) -> None:
        """把 :class:`campus_ui_state.UiState` 写进已建好的控件（纯赋值）。"""
        refs = self._dash_widgets
        if refs is None:
            return
        try:
            self._dash_light.configure(bg=state.overall_color)
        except tk.TclError:
            pass
        self._dash_overall.set("%s · %s" % (state.overall_label, state.overall))
        self._dash_headline.set(state.headline or "—")
        for role in ("ethernet", "wifi"):
            card = state.card(role)
            card_refs = refs.get(role) or {}
            if card is None:
                continue
            title = card_refs.get("title")
            if title is not None:
                try:
                    title.configure(text="%s（%s）" % (card.title, card.assignment_label),
                                    foreground=card.color)
                except tk.TclError:
                    pass
            for label, var in (card_refs.get("rows") or {}).items():
                var.set(card.field(label))
            link_label = card_refs.get("link_label")
            if link_label is not None:
                try:
                    link_label.configure(text="Wi-Fi" if role == "wifi" else "网卡")
                except tk.TclError:
                    pass
        for step in state.pipeline:
            widget = (refs.get("steps") or {}).get(step.key)
            if widget is None:
                continue
            try:
                widget.configure(text=step.display, foreground=step.color)
            except tk.TclError:
                pass
        self._dash_uu.set("UU 远程自动恢复：%s%s"
                          % (state.uu.label,
                             ("（%s）" % state.uu.detail) if state.uu.detail else ""))
        notes = [state.monitor_label or "监测状态未知"]
        if state.network_epoch:
            notes.append("epoch=%d" % state.network_epoch)
        if state.mode_label:
            notes.append("模式：%s" % state.mode_label)
        self._dash_monitor.set(" · ".join(notes))
        lines = list(state.events) + ["告警：%s" % w for w in state.warnings]
        self._dash_events.set("\n".join(lines))
        timeline = self.timeline_status_lines(limit=3)
        self._dash_timeline.set("\n".join(timeline) if timeline
                                else "尚无网络故障事件记录")
        manual = []
        for role in ("ethernet", "wifi"):
            card = state.card(role)
            if card is not None and card.manual:
                manual.extend(card.manual)
        self._dash_manual.set("\n".join(manual) if manual else "—")

    # ---- 手动操作（全部在后台线程；UI 线程不发起网络 I/O） ---- #
    def on_detect_now(self, icon=None, item=None):
        """立即检测：请求工作线程**立刻**跑一轮探测（不等待下一个周期）。"""
        if self.config.get("paused"):
            self.notify("监测已暂停", "监测处于暂停状态；请先恢复监测再检测")
            return
        if not self._ensure_worker():
            self.notify("无法启动", "网络工作线程启动失败")
            return
        self._commands.put(("detect", None))
        self.notify("正在检测", "已请求一次即时网络检测")

    def on_verify_now(self, role: str, icon=None, item=None):
        """立即验证某条链路：构造接口受限请求并在**后台线程**执行（展示逐站结果）。"""
        controller = getattr(self, "dual_path", None)
        if controller is None:
            self.notify("无法验证", "恢复整合层未接线，无法做接口受限验证")
            return
        try:
            request = controller.verification_request(role)
        except Exception as exc:
            self.log.warning("构造接口受限验证请求异常：%s", type(exc).__name__)
            request = None
        # A request built from the controller is only usable when it still
        # refers to the current trusted observation. DHCP/source changes must
        # force a fresh read instead of putting stale evidence in the ledger.
        fresh = False
        try:
            observation = self.snapshot_source().observe()
            fresh = bool(getattr(observation, "trusted", False))
            fresh = fresh and getattr(observation, "snapshot", None) is controller.last_snapshot
            age = getattr(observation, "age", None)
            fresh = fresh and (age is None or age <= float(self.config.get(
                "snapshot_max_age", SNAPSHOT_MAX_AGE)))
        except Exception as exc:
            self.log.info("读取手动验证新鲜度失败：%s", type(exc).__name__)
        if request is None or not fresh:
            self.notify("暂时无法验证",
                        "正在读取 %s 的最新连接信息，随后自动验证；"
                        "如果仍缺少接口信息，助手会继续后台监测。"
                        % PATH_LABEL.get(role, role))
            self._refresh_then_verify_async(role)
            return
        self._manual_verify_async(role, request)
        self.notify("正在验证",
                    "已请求 %s 的接口受限验证（后台线程，只看真实上网结果）"
                    % PATH_LABEL.get(role, role))

    def _refresh_then_verify_async(self, role: str) -> None:
        """手动验证缺少快照时先做一次只读刷新，再决定是否探测。

        旧实现直接把「尚未完成后台采集」显示成缺少接口，用户只能重复点击。
        刷新在短命后台线程执行；仍缺事实时给出具体缺项，继续严格 fail-closed。
        """
        busy = getattr(self, "_manual_verify_refresh_busy", None)
        if busy is None:
            busy = self._manual_verify_refresh_busy = threading.Event()
        if busy.is_set():
            return
        busy.set()

        def _run():
            try:
                source = self.snapshot_source()
                source.collect_now()
                observation = source.observe()
                snapshot = (observation.snapshot
                            if getattr(observation, "trusted", False)
                            else None)
                request = path_request_from_snapshot(
                    snapshot, role,
                    generation=int(getattr(self.dual_path, "network_epoch", 0)))
                if request is None:
                    reason = path_request_failure_reason(snapshot, role)
                    self.notify(
                        "暂时无法验证",
                        "%s；已保留安全限制，不会猜测接口或使用以太网代替 Wi-Fi。"
                        % (reason or "Wi-Fi 信息尚未完整采集"))
                    return
                self._manual_verify_async(role, request)
                self.notify("正在验证",
                            "已读取最新 %s 接口信息，开始后台验证。"
                            % PATH_LABEL.get(role, role))
            except Exception as exc:
                self.log.warning("刷新 %s 接口信息失败：%s",
                                 role, type(exc).__name__)
                self.notify("暂时无法验证", "网络信息读取失败，助手会在后台继续监测。")
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-manual-verify-refresh").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("刷新 %s 接口信息线程启动失败：%s", role, type(exc).__name__)

    def _manual_verify_async(self, role: str, request) -> None:
        """在独立短命线程里执行一次**手动**接口受限验证，并把证据交回整合层。"""
        controller = self.dual_path

        def _run():
            try:
                verifier = self._build_path_verifier()
                result = verifier.verify(request)
            except Exception as exc:              # 验证不得影响监测主流程
                self.log.warning("手动接口受限验证异常：%s", type(exc).__name__)
                return
            self._remember_manual_verification(role, result)
            if result.allows_recovery:
                self.log.info("手动验证 %s 通过：%s", role, result.reason)
            else:
                self.log.warning("手动验证 %s 未通过：%s", role, result.reason)
            try:
                follow = controller.on_verification(
                    result, now=time.monotonic(),
                    request_epoch=getattr(request, "network_generation", None))
            except Exception as exc:
                self.log.warning("手动验证结果回灌异常：%s", type(exc).__name__)
                return
            self._uu_recovery_after_verification(follow, result)

        threading.Thread(target=_run, daemon=True,
                         name="campus-manual-verify").start()

    def _remember_manual_verification(self, role: str, result) -> None:
        store = getattr(self, "manual_verification", None)
        if store is None:
            store = self.manual_verification = {}
        store[role] = result

    def on_restart_uu_remote(self, icon=None, item=None):
        """手动「重启 UU Remote」：**先确认 + 先验证 + 清退前再确认**（方案 §5.4）。

        这是唯一允许用户显式触发的清退入口；即便配置默认关闭
        （``remote_restart_enabled=False``），用户当面确认即视为本次授权，但仍
        **必须**先通过接口受限验证与轻量再确认（fail-closed），且只动用户态进程。
        """
        busy = getattr(self, "_manual_uu_confirm_busy", None)
        if busy is None:
            busy = self._manual_uu_confirm_busy = threading.Event()
        if busy.is_set():
            self.notify("正在确认", "请先完成当前的 UU 重启确认")
            return
        busy.set()

        def _confirm_and_restart():
            try:
                answer = self._ui_ask(
                    "重启 UU 远程",
                    "将清退并重启 UU 远程（网易 GameViewer）的**用户态**进程。\n"
                    "只会处理当前用户的 GameViewer / GameViewerLauncher，"
                    "不动 GameViewerService，也不会断开远程会话服务。\n\n"
                    "继续前会先做一次接口受限上网验证；验证不过则不清退。\n\n是否继续？")
                if answer:
                    self._manual_uu_restart_async()
                else:
                    self.notify("已取消", "未清退任何 UU 进程")
            except Exception as exc:
                self.log.warning("UU 重启确认异常：%s", type(exc).__name__)
                self.notify("无法确认", "未清退任何 UU 进程")
            finally:
                busy.clear()

        try:
            threading.Thread(target=_confirm_and_restart, daemon=True,
                             name="campus-manual-uu-confirm").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("UU 重启确认线程启动失败：%s", type(exc).__name__)

    def _manual_uu_restart_async(self) -> None:
        busy = getattr(self, "_manual_uu_busy", None)
        if busy is None:
            busy = self._manual_uu_busy = threading.Event()
        if busy.is_set():
            self.notify("正在处理", "已有一次 UU 重启在进行，请稍候…")
            return
        busy.set()

        def _run():
            try:
                self._manual_uu_restart_run()
            except Exception as exc:              # 清退不得影响监测主流程
                self.log.warning("手动 UU 重启异常：%s", type(exc).__name__)
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-manual-uu").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("手动 UU 重启线程启动失败：%s", type(exc).__name__)

    def _manual_uu_restart_run(self) -> None:
        from campus_remote_app import restart_after_verified_recovery

        controller = getattr(self, "dual_path", None)
        role = self._active_role_hint()
        if controller is None:
            self.notify("未重启 UU", "恢复整合层未接线，无法做接口受限验证")
            return
        request = controller.verification_request(role)
        if request is None:
            self.notify("未重启 UU",
                        "缺少活动路径（%s）的接口事实：按 fail-closed 不动作"
                        % PATH_LABEL.get(role, role))
            self._timeline_uu_outcome(
                restarted=False, ok=False, action="fail-closed",
                detail="缺少 %s 的接口事实（ifIndex / 源地址 / 该接口 DNS）"
                       % PATH_LABEL.get(role, role))
            return
        try:
            ops = self._get_remote_app_ops()
            guard = self._get_restart_guard()
            verifier = self._build_path_verifier()
        except Exception as exc:
            self.log.warning("UU 清退能力不可用：%s", type(exc).__name__)
            self.notify("未重启 UU", "UU 清退能力不可用")
            return
        verification = verifier.verify(request)
        self._remember_manual_verification(role, verification)
        if not verification.allows_recovery:
            self.log.warning("手动重启 UU 前验证未通过：%s", verification.reason)
            self.notify("未重启 UU",
                        "活动路径未通过接口受限验证（%s）：不清退" % (
                            verification.reason or "未验证"))
            self._timeline_uu_outcome(
                restarted=False, ok=False, action="verification-failed",
                detail="活动路径未通过接口受限验证：%s"
                       % (verification.reason or "未验证"))
            return
        outcome = restart_after_verified_recovery(
            ops, active_path=role, network_epoch=int(controller.network_epoch),
            verification=verification, reason="手动重启 UU 远程",
            enabled=True, guard=guard,
            recheck=controller.build_recheck(role))
        if outcome.restarted:
            self.log.info("手动 UU 远程已清退重启：%s", outcome.detail)
            self.notify("UU 远程已重启", outcome.detail)
        elif outcome.ok:
            self.log.info("手动 UU 远程无需重启：%s（%s）", outcome.detail, outcome.action)
            self.notify("UU 远程无需重启", outcome.detail)
        else:
            self.log.warning("手动 UU 远程未重启：%s（%s）", outcome.detail, outcome.action)
            self.notify("UU 远程未重启", outcome.detail)
        # V0.5-6：手动清退同样入时间线（STARTED 由调用方在验证通过后登记）。
        self._timeline_uu_started(active_path=role,
                                  network_epoch=int(controller.network_epoch),
                                  reason="手动重启 UU 远程")
        self._timeline_uu_outcome(outcome)

    # ---------- 远程保障（V0.3 P7）----------
    def enable_remote_guard(self, ops=None) -> Optional[RemoteSafetyGuard]:
        """接线远程保障（生产入口；``ops`` 可注入假件用于测试）。

        构造守卫**不做任何 I/O**；真正的远控探测发生在 :meth:`_remote_poll`
        （按 ``remote_probe_interval`` 节流）。未调用本方法时（例如单元测试
        直接构造 ``TrayApp``），``_remote_ops`` 为 ``None``，托盘**零子进程**。
        """
        if ops is None:
            from tools import netdiag

            ops = build_windows_remote_ops(netdiag.PowerShellRunner(timeout=20))
        self._remote_ops = ops
        cfg = self.get_config()
        self.remote = RemoteSafetyGuard(
            ops=ops,
            probe_interval=float(cfg.get("remote_probe_interval", 30)),
            defer_failback=bool(cfg.get("remote_defer_failback", True)),
            log=lambda message: self.log.info("[remote] %s", message))
        bridge = getattr(self, "failover", None)
        if bridge is not None:
            bridge.set_remote_guard(
                self.remote, bool(cfg.get("remote_defer_failback", True)))
        self.log.info("远程保障已接线：探测间隔 %.0fs，敏感期推迟切回=%s",
                      self.remote.probe_interval, self.remote.defer_failback)
        return self.remote

    def _remote_poll(self, now: float) -> None:
        """独立刷新远控状态，避免端口枚举阻塞网络观察。"""
        guard = self.remote
        if self._remote_ops is None or guard is None:
            return
        if (not self.config.get("remote_guard", True) or self._remote_probe_busy.is_set()
                or not guard.probe_due(now)):
            return
        self._remote_probe_busy.set()

        def poll():
            try:
                guard.poll(now)
            except Exception as exc:
                self.log.warning("远控探测异常：%s", type(exc).__name__)
            finally:
                self._remote_probe_busy.clear()

        try:
            threading.Thread(target=poll, name="campus-remote-probe", daemon=True).start()
        except Exception as exc:
            self._remote_probe_busy.clear()
            self.log.warning("远控探测线程启动失败：%s", type(exc).__name__)

    def apply_remote_guard(self, enabled: bool) -> bool:
        """开关远控探测（方案 §7.3；关闭后不再探测，也不推迟切回）。"""
        value = bool(enabled)
        self.update_config({"remote_guard": value})
        if not save_config(self.config):
            self.notify("保存失败", "远程保障设置未能写入配置（已保留原文件）")
        self.notify("远控探测已%s" % ("开启" if value else "关闭"),
                    "关闭后不再检测远程会话，也不会因敏感期推迟切回")
        if self.icon is not None:
            self.icon.update_menu()
        return value

    def on_toggle_remote_guard(self, icon=None, item=None):
        self.apply_remote_guard(not bool(self.config.get("remote_guard", True)))

    def apply_defer_failback(self, enabled: bool) -> bool:
        """开关「远程会话敏感期推迟自动切回」（方案 §4.3）。"""
        value = bool(enabled)
        self.update_config({"remote_defer_failback": value})
        if not save_config(self.config):
            self.notify("保存失败", "延迟切回设置未能写入配置（已保留原文件）")
        bridge = getattr(self, "failover", None)
        if bridge is not None:
            bridge.set_remote_guard(getattr(self, "remote", None), value)
        self.notify("远程会话敏感期推迟切回已%s" % ("开启" if value else "关闭"),
                    "远程会话进行中时%s自动切回有线"
                    % ("推迟" if value else "不再推迟"))
        if self.icon is not None:
            self.icon.update_menu()
        return value

    def on_toggle_defer_failback(self, icon=None, item=None):
        self.apply_defer_failback(
            not bool(self.config.get("remote_defer_failback", True)))

    # ---------- V0.4-3：确认在线后唤起 UU 远程 ----------
    def apply_remote_restart(self, enabled: bool) -> bool:
        """开关「确认在线后唤起 UU 远程后台」（方案 §3.3，**默认关闭**）。"""
        value = bool(enabled)
        self.update_config({"remote_restart_enabled": value})
        if not save_config(self.config):
            self.notify("保存失败", "UU 远程唤起设置未能写入配置（已保留原文件）")
        self.notify("连上后唤起 UU 远程已%s" % ("开启" if value else "关闭"),
                    "公网验证通过且客户端无外连时，仅尝试唤起，不关闭现有进程"
                    if value else "不再自动唤起 UU 远程后台")
        if self.icon is not None:
            self.icon.update_menu()
        return value

    def on_toggle_remote_restart(self, icon=None, item=None):
        self.apply_remote_restart(
            not bool(self.config.get("remote_restart_enabled", True)))

    def _get_remote_app_ops(self):
        """惰性构建真实清退能力（**默认关闭时不构建、不探测**）。

        注意：方法名刻意**不**叫 ``_remote_app_ops`` —— 实例属性 ``_remote_app_ops``
        才是可注入的能力对象，同名会在类方法/实例属性之间互相遮蔽。
        """
        ops = getattr(self, "_remote_app_ops", None)
        if ops is None:
            from campus_remote_app import build_windows_remote_app_ops

            ops = self._remote_app_ops = build_windows_remote_app_ops()
        return ops

    def _get_restart_guard(self):
        """清退冷却守卫（进程内保存；冷却值每次按最新配置刷新）。"""
        guard = getattr(self, "_remote_restart_guard", None)
        if guard is None:
            from campus_remote_app import RestartGuard

            guard = self._remote_restart_guard = RestartGuard()
        from campus_remote_app import DEFAULT_RESTART_COOLDOWN

        guard.cooldown = float(self.config.get("remote_restart_cooldown",
                                               DEFAULT_RESTART_COOLDOWN))
        return guard

    def _remote_text(self, item=None):
        """菜单中的远程保障摘要（只读）。"""
        status = getattr(self, "remote", None)
        if status is None or self._remote_ops is None:
            return "远程保障：未接线"
        if not bool(self.config.get("remote_guard", True)):
            return "远程保障：已关闭"
        current = status.status()
        suffix = "（远程会话中，推迟切回）" if current.sensitive else ""
        return "远程保障：%s · 远控 %s%s" % (
            "探测中", current.activity, suffix)

    # ---------- 崩溃恢复看门狗（V0.3 P7）----------
    def _route_transaction_pending(self) -> bool:
        """是否存在未完成的路由变更事务（只读检查；无日志文件即无）。"""
        try:
            return bool(engine._route_journal_pending())
        except Exception:
            return False

    def _build_recovery_guard(self):
        """构造路由卫士用于**崩溃恢复**（授权 ``False``；``recover()`` 不受其限制）。

        与 :meth:`_build_auto_executor` 复用同一套构件；构造过程含一次只读观察
        （解析网卡角色），属只读、无副作用。
        """
        from types import SimpleNamespace
        from tools import netdiag
        from campus_network import NetworkObserver, resolve_roles

        cfg = self.get_config()
        runner = netdiag.PowerShellRunner()
        observer = NetworkObserver(runner)
        ssid = cfg.get("ssid") or "SNNU"
        report = observer.observe(target_ssid=ssid)
        roles = resolve_roles(report, engine._load_adapters_config())
        args = SimpleNamespace(ssid=ssid, interval=int(self._interval()),
                               threshold=int(self._threshold()),
                               auth_cooldown=int(self._failover_auth_cooldown()),
                               switch_min_interval=300, yes=False)
        from campus_metric_tasks import TaskWriter
        if roles.get("ethernet") and roles.get("wifi"):
            args.metric_writer = TaskWriter(roles)
            from campus_physical_route import PhysicalObserver
            observer = PhysicalObserver(observer, runner)
            observer.physical = {adapter.if_index for adapter in roles.values()}
        return engine._build_route_guard(observer, runner, roles.get("ethernet"),
                                         roles.get("wifi"), args, self.log,
                                         timers=self._timers)

    def _recover_route_transaction(self):
        """路由崩溃恢复（独立于主监控线程；仅回滚日志中已记录的变更）。"""
        guard = self._build_recovery_guard()
        record = guard.recover()
        if record is not None:
            self.log.warning("路由崩溃恢复：状态=%s，说明=%s",
                             record.status.value, record.detail)
            self.notify("已恢复未完成的路由变更", record.detail)
        return record

    def _watchdog_check(self, now: float, status=None):
        """巡检一次看门狗并按决策执行恢复动作（纯逻辑 + 注入回调）。"""
        status = status or self.worker_status()
        decision = self._watchdog.check(
            now, alive=bool(status["alive"]),
            heartbeat_age=status.get("heartbeat_age"),
            pending_transaction=self._route_transaction_pending)
        self.last_watchdog = decision
        if decision.action == "OK":
            return decision
        if decision.action == "RESUME_RECHECK":
            self.log.info("看门狗：%s；立即重新检测路径", decision.reason)
            self._commands.put(("probe", None))
            return decision
        if decision.action == "MANUAL_REQUIRED":
            self._report_worker_error("监测线程反复退出", RuntimeError(decision.reason))
            self.notify("监测需人工处理", decision.reason)
            return decision
        result = apply_watchdog_decision(
            decision, restart=self._restart_worker_if_needed,
            recover=self._recover_route_transaction, watchdog=self._watchdog,
            now=now, log=lambda message: self.log.info("[watchdog] %s", message))
        self.log.warning("看门狗恢复：%s", result)
        return decision

    def _restart_worker_if_needed(self) -> bool:
        self.stop_event.clear()
        self._cancel.clear()
        return bool(self._ensure_worker())

    def start_supervisor(self) -> None:
        """启动独立巡检线程（方案 §7.2：独立于主监控线程的恢复机制）。"""
        if self._supervisor_thread is None or not self._supervisor_thread.is_alive():
            self._supervisor_thread = threading.Thread(
                target=self._supervisor_loop, name="campus-watchdog", daemon=True)
            self._supervisor_thread.start()
        publisher = getattr(self, "_heartbeat_publisher_thread", None)
        if publisher is None or not publisher.is_alive():
            self._heartbeat_publisher_thread = threading.Thread(
                target=self._heartbeat_publisher_loop,
                name="campus-heartbeat-publisher", daemon=True)
            self._heartbeat_publisher_thread.start()

    def _heartbeat_publish_once(self, now_monotonic: float | None = None) -> bool:
        """工作线程近期有进展时续写外部心跳，返回是否已发布。

        工作线程心跳只在每轮循环开头刷新；一轮长采集/恢复期间由本方法
        代为续写，避免守护误判。工作线程超过容忍窗口无进展则停发，
        保留守护对真正卡死的发现能力。
        """
        if self.stop_event.is_set() or not self._heartbeat:
            return False
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        if now - self._heartbeat > HEARTBEAT_PUBLISH_MAX_WORKER_AGE:
            return False
        self._write_external_heartbeat()
        return True

    def _heartbeat_publisher_loop(self) -> None:
        while not self.stop_event.wait(HEARTBEAT_PUBLISH_INTERVAL):
            try:
                self._heartbeat_publish_once()
            except Exception:
                pass

    def _supervisor_loop(self) -> None:
        while not self.stop_event.wait(WATCHDOG_INTERVAL):
            try:
                self._watchdog_check(time.monotonic())
            except Exception as exc:
                self.log.warning("看门狗巡检异常：%s", type(exc).__name__)

    def startup_route_recovery(self):
        """启动时的路由崩溃恢复（方案 §7.2：Windows 重启/崩溃后的安全兜底）。

        **仅在**路由变更日志存在未完成事务时才构造卫士；无待恢复项时零写入、
        零重型观察。构造与恢复过程可能耗时数十秒，调用方应在后台线程执行。
        """
        if not self._route_transaction_pending():
            self.log.info("启动检查：无未完成的路由变更事务（零写入）")
            return None
        try:
            return self._recover_route_transaction()
        except Exception as exc:
            self.log.warning("启动路由恢复失败：%s: %s", type(exc).__name__, exc)
            return None

    def startup_readiness_check(self):
        """启动时的无人值守就绪自检（只读；结果同时提供给界面）。"""
        guard = getattr(self, "remote", None)
        if guard is None or self._remote_ops is None:
            return None
        if not bool(self.config.get("remote_guard", True)):
            return None
        try:
            report = guard.readiness()
        except Exception as exc:
            self.log.warning("就绪自检失败：%s", type(exc).__name__)
            return None
        self.readiness_report = report
        self._maybe_prompt_autologon(report)
        for warning in report.warnings:
            self.log.warning("无人值守需要处理：%s", warning)
        for note in report.manual_notes:
            self.log.info("无人值守待确认：%s", note)
        warning_signature = tuple(report.warnings)
        should_notify = warning_signature != self._last_readiness_warning_signature
        self._last_readiness_warning_signature = warning_signature
        if report.warnings and should_notify:
            sleep_needs_action = any(
                item.key == "sleep" and item.status == "ACTION"
                for item in report.items)
            self.notify("在线保护需要处理",
                        "；".join(report.warnings[:2])
                        + ("。点击此通知立即应用电源保护。" if sleep_needs_action
                           else "。打开主界面 > 在线守护查看处理入口。"),
                        on_click=(self.on_apply_power_guard
                                  if sleep_needs_action else None))
        elif not report.warnings:
            self.log.info("无人值守自动检查通过；人工确认项已单独列出")
        return report

    def _maybe_prompt_autologon(self, report) -> None:
        """首次交互式打包启动时引导用户完成官方自动登录设置一次。"""
        if not (getattr(sys, "frozen", False) and self._interactive_start):
            return
        if self.get_config().get("autologon_prompted", False):
            return
        item = next((entry for entry in report.items if entry.key == "auto_logon"), None)
        if item is None or item.status != "ACTION":
            return
        self.update_config({"autologon_prompted": True})
        cfg = self.get_config()
        if not save_config(cfg):
            self.log.warning("自动登录引导状态保存失败，本次仍只引导一次")
        self.log.info("Windows 自动登录尚未配置，启动微软官方 Autologon 设置向导")
        self._ui_post(self._configure_boot_recovery)

    def readiness_loop(self):
        """Refresh system/UU readiness without blocking the network worker."""
        while not self.stop_event.wait(300):
            try:
                self.startup_readiness_check()
            except Exception as exc:
                self.log.warning("就绪状态刷新失败：%s", type(exc).__name__)

    def on_apply_power_guard(self):
        """Apply the reversible sleep/hibernate guard off the UI thread."""
        if self._power_guard_busy.is_set():
            return
        self._power_guard_busy.set()

        def _run():
            try:
                from campus_install import data_directory
                from campus_windows_guard import configure_power

                result = configure_power(
                    backup_path=data_directory() / "power-guard-backup.json")
                if not result.power:
                    self.notify("电源保护未完成", result.detail)
                    return
                report = self.startup_readiness_check()
                sleep_item = next((item for item in report.items
                                   if item.key == "sleep"), None) if report else None
                if sleep_item is None or sleep_item.status == "PASS":
                    self.notify("睡眠保护已应用",
                                "当前电源计划已关闭睡眠/休眠超时，原设置已备份。")
                else:
                    self.notify("电源保护待确认",
                                "已尝试修改，但复查仍发现睡眠设置未关闭。" +
                                "可以打开 Windows 电源设置检查。")
            except Exception as exc:
                self.log.warning("应用电源保护失败：%s", type(exc).__name__)
                self.notify("电源保护未完成",
                            "本次没有确认修改成功，请打开 Windows 电源设置检查。")
            finally:
                self._power_guard_busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-power-guard").start()
        except Exception as exc:
            self._power_guard_busy.clear()
            self.log.warning("电源保护线程启动失败：%s", type(exc).__name__)

    def on_open_power_settings(self):
        """Open the Windows power settings page for the actionable sleep item."""
        try:
            opened = bool(self._update_opener("ms-settings:powersleep"))
        except Exception as exc:
            self.log.warning("打开电源设置失败：%s", type(exc).__name__)
            opened = False
        if not opened:
            self.notify("无法打开设置", "请从 Windows 设置中打开“电源和睡眠”")

    # ---------- 图标与通知 ----------
    def make_image(self):
        color = MODE_COLOR.get(self.state["mode"], (139, 148, 158))
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse([6, 6, 58, 58], fill=color + (255,))
        d.ellipse([22, 22, 42, 42], fill=(255, 255, 255, 235))
        return img

    def tooltip(self):
        return "%s · %s · 模式 %s" % (APP_NAME,
                                     MODE_TEXT.get(self.state["mode"], "?"),
                                     tray_mode_label(self._current_mode()))

    def _touch_progress(self) -> None:
        """Record worker progress inside a long round.

        The external heartbeat publisher only republishes while the worker
        heartbeat is within HEARTBEAT_PUBLISH_MAX_WORKER_AGE; a degraded
        round (collection + several 25s PowerShell timeouts + recovery)
        can exceed that window, so sub-steps must refresh progress or the
        guard kills a live process (2026-12-26 soak).
        """
        self._heartbeat = time.monotonic()

    def set_state(self, mode, detail="", notify=None):
        self._touch_progress()
        prev = self.state["mode"]
        self.state["mode"] = mode
        self.state["detail"] = detail
        if self.icon is not None:
            try:
                self.icon.icon = self.make_image()
                self.icon.title = self.tooltip()
            except Exception:
                pass
        self.log.info("状态 -> %s（%s）", mode, detail)
        if notify and prev != mode:
            self.notify(*notify)

    def notify(self, title, body, *, on_click=None):
        """发送气泡通知。注意 pystray 签名是 notify(message, title)。

        Qt 模式下未指定点击动作的通知，点击打开对应页面（代理/账号到
        设置，守护/UU 到在线守护，备用 Wi-Fi 到网络优先级，其余概览）。
        """
        controller = getattr(self, "_qt_controller", None)
        if on_click is None and controller is not None:
            page = _notification_page(title, body)

            def on_click(page=page, controller=controller):
                self._ui_post(lambda: controller.show_page(page))
        self._notification_action = on_click
        if self.icon is None:
            return
        message = (body or "")[:255]
        head = (title or "")[:63]
        try:
            set_action = getattr(self.icon, "set_notification_action", None)
            if set_action is not None:
                set_action(on_click)
            self.icon.notify(message, head)
        except Exception:
            self.log.warning("通知发送失败:\n%s", traceback.format_exc())

    # ---------- 配置访问（带版本，F01）----------
    def get_config(self) -> dict:
        """返回当前配置的**不可变快照**（dict 副本）。"""
        with self._config_lock:
            return dict(self.config)

    def update_config(self, changes: dict) -> int:
        """应用配置变更并提升配置版本（使在途任务的旧结果失效）。"""
        standby_to_clear = None
        with self._config_lock:
            self.config.update(changes)
            self._config_version += 1
            if changes.get("paused") is True or changes.get("lifeline_enabled") is False:
                self._standby_detail = None
                standby_to_clear = getattr(self, "_hot_standby", None)
            if (changes.get("paused") is True or changes.get("lifeline_enabled") is False
                    or changes.get("lifeline_reboot_enabled") is False):
                controller = getattr(self, "_lifeline", None)
                if controller is not None:
                    try:
                        threading.Thread(target=controller.cancel_pending, daemon=True,
                                         name="campus-cancel-reboot").start()
                    except Exception as exc:
                        self.log.warning("取消重启任务线程启动失败：%s", type(exc).__name__)
            version = self._config_version
        if standby_to_clear is not None:
            try:
                standby_to_clear.clear()
            except Exception as exc:
                self.log.warning("清理无线热备状态失败：%s", type(exc).__name__)
        return version

    def config_version(self) -> int:
        return self._config_version

    def _new_op_id(self) -> str:
        with self._config_lock:
            self._op_seq += 1
            seq = self._op_seq
        return "op-%s-%03d" % (uuid.uuid4().hex[:6], seq)

    # ---------- 取消令牌（F10）----------
    def _cancelled(self) -> bool:
        if self.stop_event.is_set() or self._cancel.is_set():
            return True
        return bool(self.config.get("paused")) and not self._repair_override

    # ---------- Tk 事件队列（F10：网络线程不直接调用 Tk）----------
    def _ui_post(self, action) -> None:
        self._ui_actions.put(action)

    def _drain_ui_actions(self):
        """排空界面动作队列（Tk after 与 Qt QTimer 共用同一消费逻辑）。"""
        try:
            while True:
                action = self._ui_actions.get_nowait()
                try:
                    action()
                except Exception:
                    self.log.warning("UI 动作异常:\n%s", traceback.format_exc())
        except queue.Empty:
            pass

    def _pump_ui(self):
        if self.root is None:
            return
        self._drain_ui_actions()
        if not self.stop_event.is_set():
            try:
                self._ui_pump_id = self.root.after(UI_POLL_MS, self._pump_ui)
            except tk.TclError:
                self._ui_pump_id = None

    def _start_ui_pump(self) -> None:
        if self.root is None:
            return
        try:
            self._ui_pump_id = self.root.after(UI_POLL_MS, self._pump_ui)
        except tk.TclError:
            self._ui_pump_id = None

    def _ui_ask(self, title, body, timeout=60.0):
        """在界面主线程弹一个是/否对话框并同步等待（有界，不永久等待）。"""
        controller = getattr(self, "_qt_controller", None)
        if self.root is None and controller is None:
            return None
        holder = {"value": None}
        done = threading.Event()

        def action():
            try:
                if controller is not None:
                    holder["value"] = bool(controller.ask_yes_no(title, body))
                else:
                    holder["value"] = bool(messagebox.askyesno(title, body))
            except Exception:
                holder["value"] = None
            finally:
                done.set()

        self._ui_post(action)
        if not done.wait(timeout):
            self.log.warning("授权询问超时（%.0f 秒），本次不执行该操作", timeout)
            return None
        return holder["value"]

    # ---------- 重连核心（F01/F10/F14/F15）----------
    def _repair_adapters(self) -> RepairAdapters:
        """构造适配器集合：**在调用时**读取模块级函数，便于测试替换（F14）。

        Wi-Fi 重连按配置里的 ``profile`` / ``interface`` 分离指定（F17）：
        ``netsh wlan connect name=`` 实际按 profile 名操作，profile 未必等于 SSID。
        """
        cfg = self.get_config()
        return RepairAdapters(
            wifi_state=wifi_state,
            wifi_reconnect=lambda ssid: wifi_reconnect(
                ssid, self.log, profile=cfg.get("profile"),
                interface=cfg.get("interface")),
            resolve_port=resolve_port,
            portal_reachable=portal_reachable,
            probe_online=internet_ok,
            login=portal_login,
        )

    def repair_once(self):
        """执行一次完整重连, 返回 (成功?, 详情, 耗时秒)。

        - 入口即对配置做**不可变快照**（``RepairOptions``）：任务进行中修改运营商 /
          参数不影响本次请求（F01）；
        - 底层走 CLI/托盘共用的 ``repair_service``（F14），空运营商原样保留（F15）；
        - 取消令牌（退出 / 暂停）在任何副作用（POST / Edge / 代理写入）前重新校验（F10）。
        """
        cfg = self.get_config()
        if self.stop_event.is_set() or self._cancel.is_set():
            return False, "已退出或取消，未发起认证", 0.0
        if cfg.get("paused") and not self._repair_override:
            return False, "监测已暂停，未发起认证", 0.0
        if self.session is None:
            self.session = direct_session()
        try:
            iface = (cfg.get("interface") or "").strip() or None
            target_ssid = (cfg.get("ssid") or "SNNU").strip() or "SNNU"
            _ssid, _wstate = engine.wifi_state(iface)
            if _ssid != target_ssid:
                auto_ok = (bool(cfg.get("auto_switch_authorized", False))
                           and cfg.get("failover_mode") == "AUTO")
                disconnected = (not _ssid
                                and str(_wstate or "").strip().casefold() in DISCONNECTED_STATES)
                if auto_ok or (disconnected and (
                        bool(cfg.get("auto_wifi_radio_enabled", False))
                        or bool(getattr(self, "_repair_override", False)))):
                    self._wifi_bringup(target_ssid, interface=iface)
        except Exception:
            pass
        options = RepairOptions.from_mapping(cfg)
        result = repair_service(
            self.session, options, time.monotonic, self._repair_adapters(),
            get_credentials, cancelled=self._cancelled,
            sleep=self.stop_event.wait, log=self.log)
        result = self._recover_authenticated_degraded_wifi(result)
        self._last_result = result
        if result.port is not None:
            self.state["port"] = result.port
        return result.ok, result.detail, result.elapsed

    def _after_repair(self, ok, detail, elapsed, op_id=None, config_version=None):
        if config_version is not None and config_version != self._config_version:
            self.log.info("丢弃过期重连结果（配置版本 %s != 当前 %s）",
                          config_version, self._config_version)
            return
        cfg = self.get_config()
        if ok:
            self.state["last_ok"] = datetime.now().strftime("%H:%M:%S")
            self.set_state("online", detail)
            self._edge_opened_this_cycle = False   # 网络恢复 → 重置 Edge 限频周期
            # V0.4-1：重连成功即视为「刚连上」⇒ 做一次真实上网校验（不可只依赖探测跃迁）。
            self._maybe_verify_online()
            allow = cfg.get("clash_auto_proxy")
            if allow is None:
                token = self._consent_version
                answer = self._ask_proxy_consent()
                if (answer is not None and self._consent_version == token
                        and self.config.get("clash_auto_proxy") is None):
                    self._apply_consent(answer, save=True)
                allow = self.config.get("clash_auto_proxy")
            proxy_note = ""
            if allow:
                if self._cancelled():
                    proxy_note = "\n已取消，未改动系统代理"
                else:
                    endpoint = self.config.get("proxy_endpoint")
                    result = apply_system_proxy(True, endpoint)
                    if result.ok:
                        proxy_note = "\n已自动开启系统代理（%s）" % (result.endpoint or endpoint)
                    else:
                        proxy_note = "\n网络已恢复，但系统代理未开启：%s" % (
                            result.detail or "原因未知")
            self.notify("重连成功", "用时约 %.0f 秒 · %s%s" % (elapsed, detail, proxy_note))
            # V0.5-6：Portal 认证成功**不等于**能上网（方案 §1）⇒ 只记里程碑，
            # 故障事件仍由真实探测确认后结束（下一次探测 offline=False）。
            self._timeline_reconnect(True, detail, elapsed)
        else:
            self.set_state("offline", detail)
            extra = self._edge_note(cfg)
            self.notify("重连失败", "%s%s" % (detail, extra))
            self._timeline_reconnect(False, detail, elapsed)

    def _edge_note(self, cfg) -> str:
        """认证失败时给普通用户明确的人工登录提示（同周期限一次）。

        Portal 的不同实现可能只返回 ``E_AUTH_*``，也可能在 SNNU 专用链路
        中返回 ``E_SNNU_AUTH_FAILED``。两类都表示自动认证不能继续，不能把
        它们当成普通网络探测失败而静默重试。
        """
        result = self._last_result
        error_code = str(getattr(result, "error_code", "") or "").upper()
        detail = str(getattr(result, "detail", "") or "").upper()
        needs_user = bool(getattr(result, "needs_user", False))
        auth_failed = (error_code in (E_AUTH_REJECTED, E_AUTH_CAPTCHA,
                                      "E_SNNU_AUTH_FAILED")
                       or "E_SNNU_AUTH_FAILED" in detail)
        if not (needs_user or auth_failed):
            return ""   # 非人工处理类故障（如探测不可信）不打开浏览器
        if not cfg.get("browser_fallback"):
            return "\n校园网认证失败，请打开登录页手动登录：%s" % PORTAL_ROOT
        if self._cancelled():
            return "\n校园网认证失败，请打开登录页手动登录：%s" % PORTAL_ROOT
        if self._edge_opened_this_cycle:
            return ("\n本故障周期已打开过 Edge，未重复打开；"
                    "校园网认证失败，请完成手动登录")
        launch = edge_fallback(self.log)
        self._edge_opened_this_cycle = True
        if getattr(launch, "launched", False):
            return "\n校园网认证失败，已打开登录页，请完成手动登录"
        return "\n校园网认证失败，请手动打开登录页：%s" % PORTAL_ROOT

    def on_open_portal(self, icon=None, item=None):
        """显式打开校园网登录页；只由用户点击触发，不由后台监测调用。"""
        launch = edge_fallback(self.log, force=True)
        if getattr(launch, "launched", False):
            self.notify("校园网登录", "已打开登录页，请完成账号、密码和验证码填写")
        else:
            self.notify("校园网登录", "请手动打开登录页：%s" % PORTAL_ROOT)

    def _apply_consent(self, value, save=False):
        """用户显式改变代理授权：提升授权版本，使过期的询问结果失效（F12）。"""
        with self._config_lock:
            self._consent_version += 1
            self.config["clash_auto_proxy"] = value
            if save and not save_config(self.config):
                self.log.error("代理授权写入配置失败，本次改动可能不会持久化")
        return value

    def _ask_proxy_consent(self):
        """首次重连成功时询问是否同意联动开启系统代理（同一时刻只允许一个询问）。"""
        if not self._consent_lock.acquire(blocking=False):
            self.log.info("已有授权询问进行中，跳过重复询问")
            return None
        try:
            if self.root is None and getattr(self, "_qt_controller", None) is None:
                return None
            endpoint = self._observed_proxy_endpoint()
            if endpoint is None:
                self.log.info("未确认本机代理端点，跳过代理联动询问；可在设置中配置")
                return None
            version = self.config_version()
            body = ("校园网重连成功。\n\n是否同意：以后每次重连成功后，自动开启系统代理？\n"
                    "将启用端点：%s\n（可随时在托盘菜单或设置面板更改）" % endpoint)
            answer = self._ui_ask("系统代理联动", body, timeout=60.0)
            if self.config_version() != version or self.config.get("clash_auto_proxy") is not None:
                return None
            if answer is True:
                self.update_config({"proxy_endpoint": endpoint})
            return answer
        finally:
            self._consent_lock.release()

    # ---------- 网络工作线程（F01 / F02）----------
    def _ensure_worker(self) -> bool:
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return True
            if self.stop_event.is_set():
                return False
            try:
                self._worker = threading.Thread(target=self._worker_loop,
                                                name="campus-net", daemon=True)
                self._worker.start()
            except Exception as exc:
                self._report_worker_error("网络工作线程启动失败", exc)
                self._worker = None
                return False
            return True

    def worker_status(self) -> dict:
        """工作线程与心跳状态（供 UI 显示“监测已停止”并提供重启动作）。"""
        thread = self._worker
        alive = bool(thread is not None and thread.is_alive())
        age = (time.monotonic() - self._heartbeat) if self._heartbeat else None
        if alive:
            label = "监测运行中"
        elif self.stop_event.is_set():
            label = "监测已停止（已退出）"
        else:
            label = "监测已停止"
        return {"alive": alive, "heartbeat_age": age, "label": label,
                "last_error": self._last_error}

    def restart_monitor(self, icon=None, item=None):
        """线程意外退出后的显式重启动作（F02）。"""
        if self.worker_status()["alive"]:
            self.notify("监测运行中", "网络工作线程已在运行")
            return
        self.stop_event.clear()
        self._cancel.clear()
        self._last_error = None
        if self._ensure_worker():
            self.notify("监测已重启", "网络工作线程已重新启动")
        else:
            self.notify("重启失败", "无法启动网络工作线程")

    def _report_worker_error(self, context, exc, op_id=None):
        detail = "%s：%s" % (context, type(exc).__name__)
        if op_id:
            detail += "（%s）" % op_id
        self.log.error("%s\n%s", detail, traceback.format_exc())
        self._last_error = detail
        self.set_state("error", detail, notify=("监测异常", detail))

    def _interval(self) -> float:
        try:
            value = int(self.config.get("interval", 5))
        except (TypeError, ValueError):
            value = 5
        return float(_clamp_interval(value))

    def _cooldown(self) -> float:
        try:
            value = int(self.config.get("cooldown", 60))
        except (TypeError, ValueError):
            value = 60
        return float(_clamp_cooldown(value))

    def _failover_auth_cooldown(self) -> float:
        # The generic tray timer also serves manual requests (60 s minimum).
        return max(180.0, self._cooldown())

    def _threshold(self) -> int:
        try:
            value = int(self.config.get("threshold", 2))
        except (TypeError, ValueError):
            value = 2
        return _clamp_threshold(value)

    def _wait_timeout(self, next_probe: float) -> float:
        if self.config.get("paused") or not next_probe:
            return self._interval()
        return max(0.1, next_probe - time.monotonic())

    def _worker_loop(self):
        """单网络工作线程：独占 Session，串行消费命令（F01）。"""
        self._heartbeat = time.monotonic()
        self.log.info("网络工作线程启动")
        try:
            if self.session is None:
                self.session = direct_session()
        except Exception as exc:
            self._report_worker_error("初始化网络会话失败", exc)
            return
        if self.config.get("paused"):
            self.set_state("paused", "监测已暂停")
        else:
            self.set_state("boot", "正在检查网络状态")
        next_probe = 0.0
        try:
            while not self.stop_event.is_set():
                self._heartbeat = time.monotonic()
                self._write_external_heartbeat()
                try:
                    try:
                        cmd = self._commands.get(timeout=self._wait_timeout(next_probe))
                    except queue.Empty:
                        cmd = ("probe", None)
                    if self.stop_event.is_set():
                        break
                    next_probe = self._dispatch(cmd, next_probe)
                except Exception as exc:   # 工作单元整体异常边界（F02）
                    self._report_worker_error("工作单元异常", exc)
                    self._repair_busy.clear()
                    self._repair_pending.clear()
                    next_probe = time.monotonic() + self._interval()
        finally:
            if self.stop_event.is_set():
                self._write_external_heartbeat(active=False)
            self.log.info("网络工作线程已退出")

    def _write_external_heartbeat(self, *, active=True, force=False):
        """Publish a redacted heartbeat for the independent task guard."""
        if not bool(self.config.get("watchdog_enabled", True)) and active:
            return
        now = time.time()
        if not force and active and now - self._external_heartbeat_at < 10:
            return
        try:
            write_heartbeat(active=active, version=__version__, now=now)
            self._external_heartbeat_at = now
        except Exception as exc:
            self.log.warning("独立守护心跳写入失败：%s", type(exc).__name__)

    def _dispatch(self, cmd, next_probe: float) -> float:
        kind = cmd[0] if cmd else "probe"
        if kind == "reconnect":
            force = bool(cmd[1]) if len(cmd) > 1 else False
            # P7.5-1：手动重连携带**请求时的配置版本**。若期间模式/配置已变更，
            # 该请求即视为过期并丢弃 —— 旧任务不得在新模式下继续执行。
            version = cmd[2] if len(cmd) > 2 else None
            if version is not None and version != self._config_version:
                self.log.info("丢弃过期手动重连请求（版本 %s != 当前 %s）",
                              version, self._config_version)
                self._repair_pending.clear()
                return time.monotonic() + self._interval()
            self._run_repair(force=force)
            # 手动/强制重连已完成一次认证 → 登记**认证冷却**；但**不**推迟探测（P2）。
            self._timers.note_auth(time.monotonic(), self._cooldown())
            return time.monotonic() + self._interval()
        if kind == "test_saved_wifi":
            self._test_saved_wifi(cmd[1])
            return time.monotonic()
        if kind == "probe":
            return self._probe_tick(next_probe)
        if kind == "detect":
            # V0.5-5：手动“立即检测” —— 立刻跑一轮探测，不等下一个检测周期
            # （``next_probe=0.0`` 是假值，:meth:`_probe_tick` 的节流判断直接放行）。
            return self._probe_tick(0.0)
        if kind == "quit":
            self.stop_event.set()
            return 0.0
        return next_probe

    def _next_probe_time(self, now: float) -> float:
        """下一次**探测**时刻（V0.3 P2 三表分离）。

        探测节奏只由「网络检测计时器」决定，恒为 ``now + interval``；
        **认证冷却不得推迟探测** —— 修复 P0-T6 取证缺陷（旧实现取
        ``max(now + interval, _next_attempt_at)``，使 180s 认证冷却顺带暂停
        公网探测）。认证冷却只影响 :meth:`_probe_tick` 中是否发起认证。
        """
        return self._timers.schedule_detection(now, self._interval())

    def _probe_tick(self, next_probe: float) -> float:
        self._touch_progress()
        self._automatic_setup_tick()
        self._touch_progress()
        now = time.monotonic()
        awake = bool(self.config.get("lifeline_enabled", False) and not self.config.get("paused"))
        if awake != getattr(self, "_sleep_prevention", False):
            from campus_resilience_windows import set_awake
            try:
                set_awake(awake)
            except OSError:
                self.log.warning("电源保护设置失败，继续网络守护，下轮重试")
            else:
                self._sleep_prevention = awake
        if self.config.get("paused"):
            if self.state["mode"] != "paused":
                self.set_state("paused", "监测已暂停")
            # V0.5-6：暂停期间不探测 ⇒ 时间线也停记（不伪造恢复时刻）。
            self._timeline_paused(now)
            return now + self._interval()
        if self.state["mode"] == "paused":
            self.set_state("boot", "监测恢复，正在检查网络")
        if next_probe and now < next_probe:
            return next_probe
        if self.config.get("lifeline_enabled", False):
            self._lifeline_was_enabled = True
            observation = self._observe_snapshot()
            self._touch_progress()
            if observation is not None and observation.trusted:
                # 在线守护走独立恢复调度，但两条物理链路仍要独立验证。
                # 不推进 failover、不执行路由/认证计划，UU 仍由守护链路负责。
                from campus_failover import TickResult
                self._dual_path_step(
                    now, observation.snapshot, trusted=True,
                    result=TickResult(at=now, mode=FailoverMode.MONITOR,
                                      state=self.failover.manager.state))
            self._touch_progress()
            self._remote_poll(now)
            self._touch_progress()
            self._lifeline_tick()
            self._touch_progress()
            next_tick = self._next_probe_time(now)
            window = getattr(self, "_campus_window", None)
            if window and window.expires_at and now < window.expires_at:
                return min(next_tick, window.expires_at)
            return next_tick
        if self._lifeline_busy.is_set():
            return self._next_probe_time(now)
        if self._lifeline_was_enabled:
            self.failover = self._build_failover_bridge()
            self._lifeline_was_enabled = False
        try:
            online, detail = internet_ok(self.session)
            self._last_system_probe = (online, detail)
        except Exception as exc:
            self.log.warning("探测异常: %s", type(exc).__name__)
            online = False
            self._last_system_probe = None
        # V0.3 P6：把本轮只读观测喂给故障切换状态机（默认仅监测，零动作）。
        self._failover_tick(now, online)
        if online:
            if self.state["mode"] != "online":
                self.set_state("online", "网络正常")
            # V0.4-1：每个「在线段」做一次真实上网校验（防「连着 Wi-Fi 却打不开网页」）。
            self._maybe_verify_online()
            self.state["failures"] = 0
            self._edge_opened_this_cycle = False
            return self._next_probe_time(now)
        # V0.4-1：判为离线即结束本在线段 ⇒ 下次连上重新校验。
        self._online_verified = False
        self.state["failures"] += 1
        threshold = self._threshold()
        if self.state["failures"] < threshold:
            if self.state["mode"] != "offline":
                self.set_state("offline", "公网探测失败（%d/%d）"
                               % (self.state["failures"], threshold))
            return self._next_probe_time(now)
        if self.config.get("remote_restart_enabled", True):
            with self._uu_state_lock():
                already_outage = bool(getattr(self, "_v06_had_outage", False))
            if not already_outage:
                self._note_outage_for_uu()
        # ---- P7.5-1（F75-02）：后台**永不**自动认证 ----
        # 旧实现在此调用 V0.2 的 ``_run_repair()``（Portal POST + Wi-Fi 重连），
        # 于是 MONITOR / LOCKED 下也会出现第二个副作用源。修复后：自动副作用
        # 只可能来自 P3 单一副作用门（AUTO 且已授权且快照可信）；其余模式
        # 只如实显示故障并等待，或在菜单/设置面板由用户**显式**手动重连。
        detail = self._offline_detail()
        if self.state["mode"] != "offline" or self.state["detail"] != detail:
            self.set_state("offline", detail)
        return self._next_probe_time(now)

    def _maybe_verify_online(self):
        """一个「在线段」内只做一次连接后校验（V0.4-1）。

        ``_after_repair`` 成功时会**直接**把状态置为 online（不经过 ``_probe_tick`` 的
        状态跃迁），因此重连成功必须**单独**调用本方法，否则「重连成功」这一需求核心
        场景会被漏掉。离线时由 :meth:`_probe_tick` 重置标记。
        """
        if getattr(self, "_online_verified", False):
            return
        self._online_verified = True
        self._verify_online_async()

    def _verify_online_async(self):
        """连接后真实上网校验（V0.4-1）——独立短命线程，绝不阻塞监测/重连循环。

        用**专用** :func:`direct_session`（不与工作线程共享 Session，避免并发复用连接池）；
        结果只记日志/气泡，**不影响**状态机、不触发重认证与路由切换（V0.4 边界）。
        """
        busy = getattr(self, "_verify_busy", None)
        if busy is None:
            busy = self._verify_busy = threading.Event()
        if busy.is_set():
            return
        busy.set()

        def _run():
            ok = None
            try:
                ok, detail = verify_internet(direct_session())
                if ok:
                    self.log.info("连接后上网校验通过：%s", detail)
                else:
                    # V0.7.1 阶段 D：域名通道失败后用免 DNS 的 IP 级通道复核，
                    # 把「疑似假死」进一步分类为 DNS_DEGRADED / OFFLINE。
                    # 只改分类与告警，不改变任何门禁 / 状态机 / UU 行为。
                    if ip_channel_ok():
                        self.log.warning(
                            "连接后上网校验未通过：%s（IP 通道可达，非假死）：%s",
                            VERIFY_DNS_DEGRADED, detail)
                        self.notify("网络校验未通过",
                                    "已连上校园网，但域名访问失败而 IP 通道可达"
                                    "（%s，非假死）：\n%s"
                                    % (VERIFY_DNS_DEGRADED, detail))
                    else:
                        self.log.warning("连接后上网校验未通过，疑似「假死」：%s", detail)
                        self.notify("网络校验未通过",
                                    "已连上校园网，但真实网页访问失败（疑似假死）：\n%s"
                                    % detail)
            except Exception as exc:   # 校验不得影响工作线程（防御性边界）
                self.log.warning("连接后上网校验异常: %s", type(exc).__name__)
            finally:
                busy.clear()
                # V0.6.1：双轴 Clash 检查放后台线程（见 _start_clash_check_async）。
                # V0.6 曾在这里同步做代理轴探测（每站 3 秒超时，最多约 9 秒，
                # 自愈还要等 taskkill + 2 秒），校验通过后的 UU 重启与失败提示
                # 都被它拖后，Windows CI 上 3 秒等待上限内收不到结果。
                if ok is not None:
                    self._start_clash_check_async(ok)

        threading.Thread(target=_run, daemon=True, name="campus-verify").start()

    def _start_clash_check_async(self, direct_ok: bool) -> None:
        """双轴 Clash 检查放独立短命线程（V0.6.1）。

        校验线程只负责结果处理（UU 重启 / 失败提示），不再等代理轴；
        自愈仍在后台完成，行为不变。已有一路检查在跑时不再叠加。
        """
        if not bool(self.config.get("clash_heal_enabled", True)):
            return
        if self._cancelled() or self._repair_busy.is_set() or self.config.get("lifeline_enabled", False):
            return
        busy = getattr(self, "_clash_check_busy", None)
        if busy is None:
            busy = self._clash_check_busy = threading.Event()
        if busy.is_set():
            return
        busy.set()

        def _run():
            try:
                self._dual_axis_clash_check(direct_ok)
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-clash-check").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("[Clash] 双轴检查线程启动失败：%s", type(exc).__name__)


    # ---------- V0.6：双轴 Clash 自愈 / Wi-Fi 自启 / UU 两档 ----------
    def _observed_proxy_endpoint(self):
        from campus_proxy_compat import local_proxy_endpoint
        explicit = self.config.get("proxy_endpoint")
        if explicit:
            return local_proxy_endpoint({}, explicit)
        try:
            from campus_resilience_windows import proxy_snapshot
            return local_proxy_endpoint(proxy_snapshot())
        except (OSError, ImportError, ValueError):
            return None

    def _note_outage_for_uu(self) -> None:
        """断网段开始时记一笔：UU 恢复前是否在运行（V0.6 触发条件）。

        只读探测（进程列表），失败时如实记 ``was_running=False``，不抛异常；
        假死诊断行（PID + TCP 状态）一并记入日志，绝不含凭据。
        """
        was_running = False
        try:
            ops = self._get_remote_app_ops()
            from campus_remote_app import AppProcess

            processes = [proc for row in ops.list_processes() or ()
                         if (proc := AppProcess.from_mapping(row)) is not None
                         and proc.in_restart_scope]
            was_running = bool(processes)
            try:
                rows = uu_diagnose(
                    [{"pid": p.pid, "name": p.name} for p in processes],
                    [])
                for row in rows:
                    self.log.info("[UU 诊断] %s", row)
            except Exception:
                pass
        except Exception as exc:
            self.log.warning("[UU 诊断] 断网时读取 UU 进程失败：%s",
                             type(exc).__name__)
        with self._uu_state_lock():
            self._v06_had_outage = True
            self._v06_uu_was_running = was_running
        self.log.info("[UU] 断网段开始：UU 恢复前在运行=%s", was_running)

    def _dual_axis_clash_check(self, direct_ok: bool) -> None:
        """直连轴结果出来后补测代理轴；Clash 假死时按计划自愈。

        只在 ``clash_heal_enabled`` 时动作；任何异常都只记日志，绝不影响
        监测主流程。代理轴用显式 proxies 的会话（不走环境变量猜测）。
        """
        if not bool(self.config.get("clash_heal_enabled", True)):
            return
        try:
            endpoint = self._observed_proxy_endpoint()
            if endpoint is None:
                return
            from campus_windows import parse_endpoint
            host, port = parse_endpoint(endpoint)
            session = engine.direct_session()
            session.proxies.update({
                "http": "http://%s" % endpoint,
                "https": "http://%s" % endpoint})
            try:
                proxy_result = probe_via_proxy(session, engine.DEFAULT_PROBES)
            finally:
                close = getattr(session, "close", None)
                if close:
                    close()
            health = assess_dual_axis(bool(direct_ok), proxy_result)
            if health.verdict == "healthy":
                self._clash_heal_attempts = 0
                return
            self.log.warning("[Clash] 双轴判定：%s", health.reason)
            # V0.7.1 阶段 D：「直连不通但代理通」结论矛盾时补充证据——
            # 若免 DNS 的 IP 通道可达，则直连轴失败更可能是本机 DNS 降级
            # （代理轴域名由代理远端解析，故代理通）。verdict 保持 unknown
            # 不变，只记证据日志、不做任何自动操作（2026-11-12 用户确认）。
            if (health.verdict == "unknown" and not direct_ok
                    and bool(getattr(health, "proxy_ok", False))):
                try:
                    ip_ok = bool(ip_channel_ok())
                except Exception:
                    ip_ok = False
                if ip_ok:
                    self.log.warning(
                        "[Clash] 证据补充：直连轴域名失败但 IP 通道可达（免 DNS），"
                        "疑似本机 DNS 降级——代理轴域名由代理远端解析，故代理通。")
            if health.verdict != "clash_fake_dead":
                return
            try:
                endpoint_ok = bool(check_endpoint(
                    host, port, engine.tcp_probe))
            except Exception:
                endpoint_ok = False
            attempts = int(getattr(self, "_clash_heal_attempts", 0) or 0)
            plan = heal_plan(health, endpoint_ok, attempts)
            self.log.warning("[Clash] 自愈计划（第 %d 次）：%s",
                             attempts, plan.reason)
            if (plan.actions and self.config.get("clash_auto_proxy") is True and not self._cancelled()
                    and not self._repair_busy.is_set() and not self.config.get("lifeline_enabled", False)):
                self._clash_last_endpoint_ok = bool(endpoint_ok)
                applied = self._clash_heal_execute(plan)
                self._clash_heal_attempts = attempts + 1
                if applied:
                    self.notify("代理恢复", "已按本机原有配置恢复系统代理，请确认联网状态。")
                else:
                    self.notify("代理仍不可用", "请检查代理客户端，助手保留原有配置。")
        except Exception as exc:  # noqa: BLE001 - 自愈不得影响监测
            self.log.warning("[Clash] 双轴自愈异常：%s", type(exc).__name__)

    def _clash_heal_execute(self, plan, *, endpoint_ok: Optional[bool] = None) -> bool:
        """执行一次 Clash 自愈计划（toggle / restart_verge）。

        注入点 ``_clash_heal_ops``（须有 ``execute(plan) -> bool``）供离线
        测试替换；真实执行只在 Windows 上做，失败如实记日志、不谎报成功。
        """
        ops = getattr(self, "_clash_heal_ops", None)
        if ops is not None:
            return bool(ops.execute(plan))
        if os.name != "nt":
            self.log.warning("[Clash] 非 Windows：跳过自愈执行 %s", plan.actions)
            return False
        cfg = self.get_config()
        if cfg.get("clash_auto_proxy") is not True:
            return False
        if self._cancelled() or self._repair_busy.is_set() or cfg.get("lifeline_enabled", False):
            return False
        ep_ok = bool(getattr(self, "_clash_last_endpoint_ok", False)
                     if endpoint_ok is None else endpoint_ok)
        ok = True
        for action in plan.actions:
            if action == "toggle_system_proxy":
                if cfg.get("allow_manual_proxy_recovery") is not True or not ep_ok:
                    self.log.info("[Clash] 跳过系统代理开关（需授权且代理端点可达）")
                    ok = False
                    continue
                lock = getattr(self, "_clash_heal_lock", None)
                if lock is None:
                    lock = self.__dict__.setdefault("_clash_heal_lock", threading.Lock())
                if not lock.acquire(blocking=False):
                    ok = False
                    continue
                try:
                    now = time.monotonic()
                    if self._repair_busy.is_set() or now < getattr(self, "_clash_heal_next_at", 0.0):
                        ok = False
                        continue
                    self._clash_heal_next_at = now + 300.0
                    self._repair_busy.set()
                    try:
                        from campus_resilience_windows import cycle_system_proxy
                        ok = cycle_system_proxy(data_directory() / "recovery.json", pause=_REAL_SLEEP)
                        self.log.info("[Clash] 系统代理开关一次：%s",
                                      "成功" if ok else "失败")
                    finally:
                        self._repair_busy.clear()
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("[Clash] 开关系统代理失败：%s",
                                     type(exc).__name__)
                    ok = False
                finally:
                    lock.release()
            elif action == "restart_verge":
                self.log.warning("[Clash] 需要在客户端检查代理；未自动停止代理进程")
                ok = False
        return ok

    def _wifi_bringup(self, ssid: str, interface: Optional[str] = None):
        """V0.6 Wi-Fi 自启链：网卡启用 → 射频开 → profile → 连接 → 等 IP。

        只在 Windows 上执行；返回 :class:`BringupResult` 或 ``None``
        （非 Windows / 异常时返回 None，调用方继续走旧的 ``wifi_reconnect``）。
        profile XML 先写进临时文件再执行 ``add profile``（模块本身不写文件）。
        """
        if os.name != "nt":
            return None
        try:
            import subprocess
            from campus_saved_wifi import saved_wifi
            from campus_wifi_bringup import (
                BringupResult, STEP_CONNECT, STEP_ENSURE_PROFILE, STEP_RADIO_ON,
                adapter_state_from_netsh_text, add_profile_command,
                connect_command, plan as _plan,
            )

            iface = (interface or self.get_config().get("interface") or "").strip() or None
            code, text = engine._run_console(
                ["netsh", "wlan", "show", "interfaces"])
            state = adapter_state_from_netsh_text(text, ssid, interface=iface)
            if state is not None and not iface:
                iface = (state.name or "").strip() or None

            profiles = saved_wifi(engine._run_console, iface)
            if profiles is None:
                self.log.warning("[Wi-Fi 自启] 无法枚举已保存配置，已中止（避免覆盖现有 profile）")
                return BringupResult(ok=False, failed_step=STEP_ENSURE_PROFILE,
                                     detail="无法读取已保存 Wi-Fi 配置，已中止自启")
            has_profile = ssid in profiles
            bringup_plan = _plan(state, has_profile, ssid)
            if any(step.kind == STEP_RADIO_ON for step in bringup_plan.steps):
                from campus_network import resolve_roles
                from campus_wifi_radio import ensure_radio
                from tools import netdiag
                try:
                    report = netdiag.collect_wifi_binding(netdiag.PowerShellRunner(timeout=10))
                    wifi_adapter = resolve_roles(report, engine._load_adapters_config()).get("wifi")
                    if wifi_adapter is None or not ensure_radio(self, wifi_adapter):
                        return BringupResult(ok=False, failed_step=STEP_RADIO_ON,
                                             detail="无线射频未打开或未授权，已中止自启")
                except Exception as exc:
                    return BringupResult(ok=False, failed_step=STEP_RADIO_ON,
                                         detail="无线射频开启失败：%s" % (exc or type(exc).__name__))
            steps = []
            for step in bringup_plan.steps:
                if step.kind == STEP_RADIO_ON:
                    continue
                if step.kind == STEP_ENSURE_PROFILE:
                    steps.append(dataclasses.replace(
                        step, command=tuple(add_profile_command(ssid, interface=iface))))
                elif step.kind == STEP_CONNECT:
                    steps.append(dataclasses.replace(
                        step, command=tuple(connect_command(ssid, interface=iface))))
                else:
                    steps.append(step)
            bringup_plan = dataclasses.replace(bringup_plan, steps=tuple(steps))

            class _Ops:
                def __init__(self, owner, target_iface):
                    self.owner = owner
                    self.iface = target_iface

                def run(self, cmd):
                    cmd = list(cmd)
                    temp_xml = None
                    try:
                        if "add" in cmd and "profile" in cmd:
                            fd_xml = tempfile.NamedTemporaryFile(
                                mode="w", encoding="utf-8", suffix=".xml", delete=False)
                            temp_xml = Path(fd_xml.name)
                            with fd_xml as stream:
                                stream.write(build_snnu_open_profile_xml(ssid))
                            cmd = [
                                ("filename=%s" % temp_xml) if c == "filename=%s.xml" % ssid else c
                                for c in cmd
                            ]
                        done = subprocess.run(
                            cmd, capture_output=True, timeout=20,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        output = engine._decode_console(
                            (done.stdout or b"") + (done.stderr or b""))
                        return done.returncode, output
                    finally:
                        if temp_xml is not None:
                            temp_xml.unlink(missing_ok=True)

                def wait_ip(self):
                    for _ in range(10):
                        if self.owner._cancelled() or self.owner.stop_event.is_set():
                            return False
                        try:
                            current, _state = engine.wifi_state(self.iface)
                            if current == ssid and engine._ipv4_ready(self.iface):
                                return True
                        except Exception:
                            pass
                        if self.owner.stop_event.wait(2.0):
                            return False
                    return False

            result = wifi_run_bringup(bringup_plan, _Ops(self, iface))
            self.log.info("[Wi-Fi 自启] %s（步骤：%s）",
                          result.detail, ",".join(result.steps_done) or "无")
            return result
        except Exception as exc:  # noqa: BLE001 - 自启失败不阻断旧路径
            self.log.warning("[Wi-Fi 自启] 异常：%s", type(exc).__name__)
            return None

    def _uu_tier2_restart(self, ops, status, *, direct_ok: Optional[bool] = None) -> bool:
        """UU Tier2 升级清退：Tier1 + GameViewerServer/Healthd 一起清退。

        同一恢复事件的升级，不另计一次、不重置冷却；服务
        ``GameViewerService`` 永远不动。成功 = Tier2 进程清退后按自启项
        重启，且 10 秒内确认用户态进程回来。
        """
        try:
            from campus_remote_app import _norm, launch_command

            wanted = {_norm(name) for name in uu_tier2_processes()}
            present = [p for p in status.user_processes + status.service_processes
                       if _norm(p.name) in wanted]
            if not present:
                self.log.info("[UU Tier2] 无 Tier2 进程在运行，不清退")
                return False
            command = launch_command(status)
            if not command:
                self.log.warning("[UU Tier2] 未找到重启命令：未做任何改动")
                return False
            killed = []
            for proc in present:
                if not bool(ops.kill(proc.pid)):
                    self.log.warning("[UU Tier2] 清退 %s（PID %d）失败，已中止",
                                     proc.name, proc.pid)
                    if killed:
                        self.log.warning("[UU Tier2] 已清退 %d 个进程，尝试拉起原有启动命令", len(killed))
                        try:
                            ops.launch(command)
                        except Exception as exc:  # noqa: BLE001
                            self.log.warning("[UU Tier2] 回滚拉起失败：%s", type(exc).__name__)
                    return False
                killed.append(proc.pid)
            if not bool(ops.launch(command)):
                self.log.warning("[UU Tier2] 重启命令执行失败")
                return False
            _REAL_SLEEP(10.0)
            from campus_remote_app import discover

            after = discover(ops)
            names = {p.name for p in after.user_processes}
            if direct_ok is None:
                last = getattr(self, "_uu_tier2_last_direct_ok", None)
                if last is None:
                    probe = getattr(self, "_last_system_probe", None)
                    last = bool(probe[0]) if isinstance(probe, tuple) and probe else None
                verified_direct = True if last is None else bool(last)
            else:
                verified_direct = bool(direct_ok)
            ok = uu_confirm_back(names, {p.name for p in status.user_processes},
                                 verified_direct)
            self.log.info("[UU Tier2] 清退 %d 个进程，确认回来：%s",
                          len(killed), ok)
            return bool(ok)
        except Exception as exc:  # noqa: BLE001
            self.log.warning("[UU Tier2] 异常：%s", type(exc).__name__)
            return False

    def _prompt_auto_switch_once(self) -> None:
        """V0.6 首次启动弹一次智能自动确认（只弹一次，拒绝也记下）。"""
        cfg = self.get_config()
        if self.stop_event.is_set() or cfg.get("lifeline_enabled", False):
            return
        if not should_prompt_auto_switch(cfg):
            return
        answer = self._ui_ask(
            "开启智能自动切换？",
            "检测到你还在「仅监测」模式：有线坏了不会自动切 Wi-Fi。\n"
            "同意后，有线故障时自动开 Wi-Fi 连 SNNU，稳定后切回有线。\n"
            "不同意就保持仅监测，以后可以在设置里再改。")
        if answer is None or self.stop_event.is_set():
            return
        current = self.get_config()
        if current.get("lifeline_enabled", False) or not should_prompt_auto_switch(current):
            return
        updated = apply_auto_switch_consent(current, bool(answer))
        changes = {k: v for k, v in updated.items() if current.get(k) != v}
        if changes:
            self.update_config(changes)
            try:
                save_config(self.get_config())
            except Exception as exc:  # noqa: BLE001
                self.log.warning("智能自动确认保存失败：%s", type(exc).__name__)
            self._sync_failover_from_config()
        self.log.info("[V0.6] 智能自动确认：%s",
                      "已开启 AUTO" if answer else "保持仅监测")

    # ---------- V0.6.2：自动更新提醒（只提醒，不下载、不安装）----------

    def _maybe_check_update(self, now: float = None) -> None:
        """工作循环每轮调用：到点才触发一次检查，其余时间直接返回。

        兼容旧调用方的定时门；生产启动流程使用独立调度器。
        检查本身走独立短命线程，不阻塞探测循环。
        """
        if self.stop_event.is_set():
            return
        now = time.monotonic() if now is None else now
        if now < self._update_next_check_at:
            return
        self._update_next_check_at = now + UPDATE_CHECK_INTERVAL_S
        if not bool(self.config.get("update_check_enabled", True)):
            return
        self._check_update_async()

    def _check_update_async(self) -> None:
        """在独立短命线程里查一次 GitHub 最新 Release（不阻塞工作循环）。

        会话用专用直连会话（不与工作线程共享 Session，避免并发复用
        连接池；与 :meth:`_verify_online_async` 同一做法）；测试可经
        ``_update_session_factory`` 注入假 session。结果经
        :meth:`_on_update_checked` 处理，该方法不直接碰 Tk 控件，
        横幅由 1 秒渲染周期读取 ``_update_info`` 后决定是否显示。
        """
        if self._update_busy.is_set():
            self.log.debug("[更新] 已有检查在途，本次请求合并")
            return
        self._update_busy.set()
        self.log.info("[更新] 开始检查最新版本")

        def _run():
            session = None
            try:
                factory = getattr(self, "_update_session_factory", None)
                if factory is not None:
                    session = factory()
                else:
                    import requests
                    session = requests.Session()
                info, reason = check_latest(session)
                if info is None and factory is None:
                    with direct_session() as fallback:
                        info, reason = check_latest(fallback)
                self._on_update_checked(info, reason)
            except Exception as exc:  # noqa: BLE001 - 检查不得影响工作线程
                self._on_update_checked(None, "检查异常：%s" % type(exc).__name__)
            finally:
                close = getattr(session, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass
                self._update_busy.clear()

        thread = threading.Thread(target=_run, daemon=True,
                                  name="campus-update")
        self._update_thread = thread
        try:
            thread.start()
        except Exception as exc:
            self._update_thread = None
            self._update_busy.clear()
            self.log.warning("[更新] 检查线程启动失败：%s", type(exc).__name__)

    def _start_update_scheduler(self) -> None:
        """启动不依赖网络工作线程的更新检查调度器。

        旧版本把检查挂在探测循环尾部；探测线程被长时间 I/O、恢复任务或
        观测异常占住时，更新检查可能永远没有机会运行。调度器只负责等待、
        发起短命检查线程和按结果选择下次间隔，不触碰 Tk 控件。
        """
        current = getattr(self, "_update_scheduler_thread", None)
        if current is not None and current.is_alive():
            return

        def run():
            if self.stop_event.wait(UPDATE_FIRST_CHECK_DELAY_S):
                return
            while not self.stop_event.is_set():
                cfg = self.get_config() if hasattr(self, "get_config") else self.config
                if not bool(cfg.get("update_check_enabled", True)):
                    if self.stop_event.wait(UPDATE_CHECK_INTERVAL_S):
                        return
                    continue
                self._check_update_async()
                # 等待本轮完成，避免失败重试和上一轮请求重叠。
                while self._update_busy.is_set() and not self.stop_event.wait(0.25):
                    pass
                delay = (UPDATE_CHECK_INTERVAL_S
                         if self._update_last_check_ok
                         else UPDATE_RETRY_INTERVAL_S)
                if self.stop_event.wait(delay):
                    return

        thread = threading.Thread(target=run, daemon=True,
                                  name="campus-update-scheduler")
        self._update_scheduler_thread = thread
        thread.start()

    def _on_update_checked(self, info, reason: str) -> None:
        """一次检查的结果处理（后台线程调用；不直接碰 Tk）。

        失败 → 只写日志，不弹窗、不报错、不影响主流程。
        查到新版本 → 记下 ``_update_info``（仪表盘横幅与设置页读取它）；
        同一版本只弹一次气泡（``update_notified_tag`` 已记在配置里时
        不再弹）。是否显示横幅另由 ``update_dismissed_tag`` 决定。
        """
        if info is None:
            self._update_last_check_ok = False
            self._update_last_reason = reason or "未知错误"
            self._update_last_checked_at = time.monotonic()
            self.log.info("[更新] 检查失败：%s", reason)
            return
        self._update_last_check_ok = True
        self._update_last_reason = ""
        self._update_last_checked_at = time.monotonic()
        self._update_info = info
        if not should_notify(info, __version__,
                             self.config.get("update_notified_tag")):
            state = update_status(info, __version__,
                                  self.config.get("update_notified_tag"))
            if state == "available_already_notified":
                self.log.info("[更新] 检查完成：线上版本 %s 可用，本机仍为 v%s（已提醒过）",
                              info.tag, __version__)
            else:
                self.log.info("[更新] 检查完成：本机已是 %s", info.tag)
            return
        self.log.info("[更新] 发现新版本 %s（当前 v%s）",
                      info.tag, __version__)
        self.notify("发现新版本 %s" % info.tag,
                    "校园网助手有新版本可用：%s\n"
                    "点仪表盘顶部的横幅或设置页查看并下载。" % info.name)
        cfg = self.get_config()
        cfg["update_notified_tag"] = info.tag
        try:
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001 - 保存失败只记日志
            self.log.warning("[更新] 已提醒版本保存失败：%s",
                             type(exc).__name__)
        self.update_config({"update_notified_tag": info.tag})

    def _update_mark_dismissed(self, tag: str) -> None:
        """用户点过“以后再说 / 下载更新”：记下该版本，横幅不再出现。"""
        cfg = self.get_config()
        cfg["update_dismissed_tag"] = tag
        try:
            save_config(cfg)
        except Exception as exc:  # noqa: BLE001 - 保存失败只记日志
            self.log.warning("[更新] 已处理版本保存失败：%s",
                             type(exc).__name__)
        self.update_config({"update_dismissed_tag": tag})

    def _update_banner_should_show(self) -> bool:
        """仪表盘更新横幅是否显示：有新版本，且用户没点过“以后再说”。"""
        info = getattr(self, "_update_info", None)
        if info is None:
            return False
        tag = (getattr(info, "tag", None)
               or (info.get("tag") if isinstance(info, dict) else None))
        if not tag or not is_newer(str(tag), __version__):
            return False
        cfg = self.get_config() if hasattr(self, "get_config") else self.config
        return str(tag) != (cfg.get("update_dismissed_tag") or "")

    def _configure_metric_permissions(self):
        def install():
            from campus_metric_tasks import local_roles, register
            try:
                ok = register(local_roles())
            except (ValueError, OSError, RuntimeError):
                ok = False
            self._metric_blocked = not ok
            self.notify("网络优先级授权", "授权已验证，未切换网络" if ok else
                        "授权未完成，请确认两张物理网卡和 Windows 管理员权限")
        threading.Thread(target=install, daemon=True, name="metric-permissions").start()

    def _configure_boot_recovery(self):
        import ctypes
        import subprocess
        arguments = ["--configure-autologon"]
        if not getattr(sys, "frozen", False):
            arguments.insert(0, str(SCRIPT_DIR / "campus_reconnect_tray.py"))
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, subprocess.list2cmdline(arguments), None, 1)
        if result <= 32:
            self.notify("重启恢复设置未启动", "需要在本机接受 Windows 管理员权限提示。")

    def enable_automatic_setup(self, *, first_install=False):
        """Arm only in the real entry point; constructors and startup self-tests stay offline."""
        self._automatic_setup_armed = True
        # A packaged install is the real user entry point.  Every launch repairs
        # reversible guard settings so an upgrade cannot silently lose the
        # user's online protection.  Unit-test construction stays side-effect free.
        if not getattr(sys, "frozen", False):
            if first_install:
                cfg = self.get_config()
                cfg.update(lifeline_enabled=True, automatic_proxy_enabled=True,
                           remote_restart_enabled=True, watchdog_enabled=True,
                           v06_auto_prompted=True)
                if save_config(cfg):
                    self.update_config(cfg)
                if not get_autostart() and not set_autostart(True):
                    self.log.warning("首次启动未能设置开机运行")
            return
        cfg = self.get_config()
        cfg.update(lifeline_enabled=True, automatic_proxy_enabled=True,
                   v06_auto_prompted=True)
        if first_install:
            cfg.update(remote_restart_enabled=True, watchdog_enabled=True)
        if save_config(cfg):
            self.update_config(cfg)
        try:
            from campus_windows_guard import configure_startup_guard
            result = configure_startup_guard(
                get_autostart=get_autostart, set_autostart=set_autostart,
                backup_path=data_directory() / "power-guard-backup.json")
            self._autostart_enabled = result.autostart
            self._automatic_setup_message = result.detail
            if not result.autostart:
                self.log.warning("助手登录后自启未完成：%s", result.detail)
            else:
                self.log.info("启动保护检查：%s", result.detail)
            if self.config.get("watchdog_enabled", True):
                guard = register_task(executable=Path(sys.executable), frozen=True)
                self._guard_status = guard.detail
                if not guard.ok:
                    self.log.warning("独立任务计划守护未启用：%s", guard.detail)
                else:
                    self.log.info("独立任务计划守护：%s", guard.detail)
        except Exception as exc:
            self._automatic_setup_message = "启动保护检查未完成，将在后台重试"
            self.log.warning("启动保护配置失败：%s", type(exc).__name__)

    def on_toggle_online_guard(self):
        enabled = not bool(self.get_config().get("lifeline_enabled"))
        cfg = self.get_config()
        cfg.update(lifeline_enabled=enabled, automatic_proxy_enabled=enabled,
                   paused=False, v06_auto_prompted=True)
        if not save_config(cfg):
            messagebox.showerror("设置未保存", "请检查当前用户文件夹的写入权限后重试。", parent=self.root)
            return
        self.update_config(cfg)
        self._automatic_setup_next = 0
        self._lifeline_next = 0
        self.notify("在线守护已开启" if enabled else "在线守护已关闭",
                    "将自动检查网络、恢复 UU，并保留联网软件原有设置。" if enabled else "后台自动恢复已停止。")

    def on_check_connection(self):
        self._automatic_setup_next = 0
        self.on_detect_now()

    def _automatic_setup_tick(self):
        if not self._automatic_setup_armed or self._cancelled():
            return
        # The lifeline owns runtime proxy recovery, while this setup owns the
        # persistent Portal direct rules. They are independent transactions.
        # Skipping setup whenever lifeline is enabled left TUN without the
        # campus route exclusion after a reboot, which made first login depend
        # on manually disabling TUN.
        if not self.get_config().get("automatic_proxy_enabled", True):
            return
        if self._repair_busy.is_set() or self._lifeline_busy.is_set():
            return
        clash_busy = getattr(self, "_clash_check_busy", None)
        if clash_busy and clash_busy.is_set():
            return
        now = time.monotonic()
        if now < self._automatic_setup_next:
            return
        self._automatic_setup_next = now + 300
        self._repair_busy.set()
        self._automatic_setup_message = "正在准备联网保护"
        keeper = TrayApp._heartbeat_keeper_start(self)
        try:
            if self._automatic_setup is None:
                from campus_auto_setup import windows_setup
                self._automatic_setup = windows_setup(cancelled=lambda: self._cancelled()
                    or not self.get_config().get("automatic_proxy_enabled", True))
            result = self._automatic_setup.run()
            self._automatic_setup_message = result.message
            # R10：按永久/瞬时分类排下轮（旧假件无 retry_after 时
            # 保持 300 秒）；手动“检查连接”仍可立即重跑。
            try:
                retry_after = float(getattr(result, "retry_after", 300) or 300)
            except (TypeError, ValueError):
                retry_after = 300.0
            self._automatic_setup_next = time.monotonic() + max(
                30.0, min(3600.0, retry_after))
            self.log.info("[自动准备] %s", result.message)
        except Exception as exc:
            # 异常多为瞬时（超时/文件占用）：60 秒后重试，不等满 300。
            self._automatic_setup_next = time.monotonic() + 60
            self._automatic_setup_message = "联网保护准备未完成，将在后台重试"
            self.log.warning("[自动准备] 本轮未完成：%s：%s",
                             type(exc).__name__, str(exc)[:200])
        finally:
            keeper.set()
            self._repair_busy.clear()

    def _guard_proxy_health(self):
        cfg = self.get_config()
        allowed = cfg.get("allow_manual_proxy_recovery") is True
        if allowed or (data_directory() / "manual-proxy-recovery.json").is_file():
            return self._manual_proxy_health(allowed and not self._cancelled())
        endpoint = self._observed_proxy_endpoint()
        if endpoint is None or not self.get_config().get("automatic_proxy_enabled", True):
            return True
        with direct_session() as session:
            session.proxies.update({"http": "http://" + endpoint, "https": "http://" + endpoint})
            result = probe_via_proxy(session, engine.DEFAULT_PROBES)
        if result.proxy_ok:
            self._proxy_failure_count = 0
            return True
        self._proxy_failure_count += 1
        now = time.monotonic()
        if self._proxy_failure_count >= 3 and now - self._proxy_restart_at >= 300:
            self._proxy_restart_at = now
            self._proxy_failure_count = 0
            self._automatic_setup_message = "联网软件连接异常，已保留客户端及原有配置"
            self.log.warning("[代理守护] 连续三次代理探测失败：保留客户端，不自动停止或拉起窗口")
        return False

    def _manual_proxy_health(self, allowed):
        from campus_manual_proxy_guard import ManualProxyGuard
        from campus_resilience_windows import proxy_snapshot, set_manual_proxy_enabled

        def probe(endpoint):
            if not endpoint:
                return False
            with direct_session() as session:
                session.proxies.update({"http": "http://" + endpoint, "https": "http://" + endpoint})
                online, _ = verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)
                return online

        def application_online():
            with engine.requests.Session() as session:
                online, _ = verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)
                return online

        guard = getattr(self, "_manual_proxy_guard", None)
        if guard is None:
            guard = self._manual_proxy_guard = ManualProxyGuard(
                data_directory() / "manual-proxy-recovery.json", proxy_snapshot,
                set_manual_proxy_enabled, probe, application_online, self.log.info)
        try:
            state = guard.tick(allowed=allowed)
        except (ValueError, OSError, KeyError, TypeError) as exc:
            self.log.warning("[代理守护] 无法确认代理设置：%s", type(exc).__name__)
            state = "unknown"
        self._lifeline_proxy_state = state
        return state in {"healthy", "inactive", "restored", "temporarily_disabled"}

    def _repair_standby_wifi(self, wifi, *, standby=True, reconnect_wifi=True, force_login=False,
                             post_guard=None):
        from campus_network import NetworkObserver
        from campus_snnu import BackupLinkResult, SnnuBackupLink
        from tools.netdiag import PowerShellRunner

        cfg = self.get_config()
        from campus_resilience import read_device_limit
        if self.get_config().get("lifeline_enabled") and not hasattr(self, "_device_limit_retry_at"):
            self._device_limit_retry_at = read_device_limit(data_directory() / "device-limit.json")
        if time.monotonic() < getattr(self, "_device_limit_retry_at", 0):
            detail = "Portal 报告在线设备数已达上限，等待设备名额释放"
            return BackupLinkResult(error=E_AUTH_DEVICE_LIMIT, detail=detail,
                                    repair=RepairResult(error_code=E_AUTH_DEVICE_LIMIT,
                                                        detail=detail, needs_user=True))
        from campus_recovery_deadline import bounded_wait, expired

        def cancelled():
            return self._cancelled() or expired()

        def wait(seconds):
            return bounded_wait(self.stop_event.wait, seconds)

        observer = NetworkObserver(PowerShellRunner(timeout=10))
        with direct_session() as session:
            if post_guard is not None:
                session.portal_post_guard = post_guard
                session.portal_post_guard_reason = lambda: getattr(
                    self, "_portal_post_guard_reason", "")
            if not standby and cfg.get("auto_wifi_radio_enabled") is True:
                session.hooks["response"].append(self._note_portal_post)
            def run_link():
                link = SnnuBackupLink(
                    ops=engine._snnu_ops(session, observer, self.log, wifi.interface,
                                         require_web=True, force_login=force_login,
                                         captcha_max_attempts=cfg.get("captcha_max_attempts", 3),
                                         cancelled=cancelled,
                                         sleep=wait), session=session,
                    target_ssid=cfg.get("ssid") or "SNNU", interface=wifi.interface,
                    if_index=wifi.if_index, source_ip=wifi.source_ip,
                    allow_auth=True, reconnect_wifi=reconnect_wifi, port=cfg.get("port"),
                    operator=cfg.get("yys", "mobile"),
                    account_format=cfg.get("account_format", "plain"),
                    sleep=wait, log=self.log.info)
                return link.run()

            result = run_link()
            repair = getattr(result, "repair", None)
            diagnostic = str(getattr(repair, "diagnostic", "") or "")
            retryable_path = diagnostic in {"PORTAL_RESPONSE_UNKNOWN",
                                            "PORTAL_REDIRECT_UNTRUSTED",
                                            "PORTAL_REDIRECT_LOOP",
                                            "CAPTCHA_FORM_INVALID"}
            if (retryable_path and getattr(repair, "no_login_sent", False)
                    and cfg.get("automatic_proxy_enabled", True) and not cancelled()):
                try:
                    from campus_auto_setup import windows_setup
                    setup = getattr(self, "_automatic_setup", None)
                    if setup is None:
                        setup = self._automatic_setup = windows_setup(cancelled=cancelled)
                    prepared = setup.run()
                    self.log.info("[Portal路径复查] %s，重试认证路径", prepared.message)
                    if not cancelled():
                        result = run_link()
                except Exception as exc:
                    self.log.warning("[Portal路径复查] 未完成（%s），保留首次结果",
                                     type(exc).__name__)
        if getattr(getattr(result, "repair", None), "error_code", None) == E_AUTH_DEVICE_LIMIT:
            self._device_limit_retry_at = time.monotonic() + 900
            from campus_install import atomic_json
            try:
                atomic_json(data_directory() / "device-limit.json", {"retry_at": time.time() + 900})
            except OSError:
                self.log.warning("设备数限制等待时间未能写入，继续使用本次运行内的等待时间")
        if result.ok:
            from campus_session_reset import finish_interrupted_login
            try:
                if finish_interrupted_login(
                        data_directory() / "wireless-session-reset.json", if_index=wifi.if_index):
                    self.log.info("已补完上次中断的无线会话登录")
            except OSError as exc:
                self.log.warning("无法更新无线会话恢复记录：%s", type(exc).__name__)
            if standby:
                self._standby_auth_notified = False
            label = "备用" if standby else "活动"
            self.snapshot_source().invalidate("%s Wi-Fi 认证完成，重新采集并验证" % label)
        elif (standby and not cfg.get("standby_session_reset_enabled", False)
              and not getattr(self, "_standby_auth_notified", False)):
            self._standby_auth_notified = True
            self.notify("无线备用连接待恢复", result.detail or "校园认证未完成，请检查账号或打开登录页")
        return result

    def _note_portal_post(self, response, **kwargs):
        from urllib.parse import urlsplit

        request = response.request
        if request.method == "POST" and urlsplit(request.url).hostname == "202.117.144.205":
            self.log.info("[无线恢复] 校园认证 POST 收到 HTTP %s，等待认证及公网验证",
                          response.status_code)

    def _repair_active_wifi(self, wifi, *, force_login=False):
        return self._repair_standby_wifi(wifi, standby=False, force_login=force_login)

    def _repair_lifeline_wifi(self, *, wifi_only=False):
        from campus_network import resolve_roles
        from campus_snnu import SnnuAuthError
        from tools import netdiag

        config = self.get_config()
        try:
            report = netdiag.collect_wifi_binding(netdiag.PowerShellRunner(timeout=10))
        except (OSError, RuntimeError) as exc:
            raise RepairDeferred("无线网卡信息暂不可用（%s）" % exc) from exc
        wifi = resolve_roles(report, engine._load_adapters_config())["wifi"]
        if (wifi is None or wifi.virtual is True or wifi.media != "wifi"
                or (config.get("interface") and config["interface"] != wifi.name)):
            raise RepairDeferred("尚未确认目标无线网卡")
        if config.get("auto_wifi_radio_enabled") is True and config.get("lifeline_enabled"):
            from campus_wifi_radio import restore_link
            if restore_link(self, wifi):
                try:
                    report = netdiag.collect_wifi_binding(netdiag.PowerShellRunner(timeout=10))
                except (OSError, RuntimeError) as exc:
                    raise RepairDeferred("打开 Wi-Fi 后无法刷新网卡信息") from exc
                fresh = resolve_roles(report, engine._load_adapters_config())["wifi"]
                if (fresh is None or fresh.guid != wifi.guid or fresh.if_index != wifi.if_index
                        or fresh.name != wifi.name or fresh.virtual is not False
                        or self._cancelled()):
                    raise RepairDeferred("打开 Wi-Fi 后网卡标识变化，未提交认证")
                wifi_only = True
        from types import SimpleNamespace
        binding = SimpleNamespace(interface=wifi.name, if_index=wifi.if_index,
                                  source_ip=engine._wifi_source_ip(report, wifi.if_index))
        self._last_auth_binding = (binding.if_index, binding.source_ip, binding.interface)
        if wifi_only:
            ssid, state = wifi_state(wifi.name)
            target = (config.get("ssid") or "SNNU").strip()
            if not ssid and state.strip().casefold() in DISCONNECTED_STATES:
                self.log.info("[校园 Wi-Fi] 尚未关联，尝试连接保存的 %s 配置", target)
                ok = wifi_reconnect(target, self.log, profile=config.get("profile"),
                                    interface=wifi.name)
                raise RepairDeferred("Wi-Fi 已关联，等待复查地址" if ok else "校园 Wi-Fi 关联未完成")
            if ssid != target:
                raise RepairDeferred("目标校园 Wi-Fi 未确认，保留当前连接")
            if not engine._valid_source_ipv4(binding.source_ip):
                self.log.info("[校园 Wi-Fi] 已关联但缺少有效 IPv4，尝试 DHCP 续租")
                wifi_renew(wifi.name, self.log)
                raise RepairDeferred("已请求更新无线 IPv4，等待复查")
            self.log.info("[校园 Wi-Fi] 已确认无线接口和 IPv4，开始检查校园认证页")
            result = self._repair_standby_wifi(binding, standby=False, reconnect_wifi=False)
        else:
            result = self._repair_active_wifi(binding)
        if config.get("auto_wifi_radio_enabled") is True and result.repair is not None:
            self.log.info("[无线恢复] 校园检查结束，未提交登录=%s，认证确认=%s，公网确认=%s",
                          result.repair.no_login_sent, result.repair.auth_ok, result.repair.network_ok)
        if result.repair is None and result.error in (
                SnnuAuthError.AUTH_PATH_UNCONFIRMED.value, SnnuAuthError.NO_IP.value,
                SnnuAuthError.LINK_NOT_ASSOCIATED.value, SnnuAuthError.WIFI_RECONNECT_FAILED.value,
                SnnuAuthError.PORTAL_UNREACHABLE.value):
            raise RepairDeferred(result.detail)
        return result.repair or RepairResult(error_code=result.error, detail=result.detail,
                                            retryable=True)

    def _maintain_hot_standby(self):
        from campus_hot_standby import HotStandby
        guard = getattr(self, "_hot_standby", None)
        if guard is None:
            guard = self._hot_standby = HotStandby(self)
        guard.tick(*getattr(self, "_standby_paths", (None, None, None)))

    def _renew_lifeline_session(self, window, result, disconnect=False):
        from campus_session_reset import is_confirmed_degraded_auth

        if not is_confirmed_degraded_auth(result) or getattr(result, "needs_user", False):
            return result
        with window.renewal_scope(self.get_config()):
            if window.extended:
                self.log.info("[无线会话恢复] 无可用自动备用网络，本轮含核验和重登共限 180 秒")
            if disconnect:
                return self._recover_authenticated_degraded_wifi(
                    result, disconnect=True)
            return self._recover_authenticated_degraded_wifi(result)

    def _recover_authenticated_degraded_wifi(self, result, disconnect=False):
        from campus_session_reset import is_confirmed_degraded_auth

        if not is_confirmed_degraded_auth(result):
            self._session_reset_disabled_logged = False
            return result
        if self._cancelled():
            return result
        if not self.get_config().get("standby_session_reset_enabled", False):
            if not getattr(self, "_session_reset_disabled_logged", False):
                self.log.info("[无线会话恢复] 本机旧会话重建未启用，保留现有会话；"
                              "可在设置 > 恢复中开启")
                self._session_reset_disabled_logged = True
            return result
        if disconnect and not self.get_config().get(
                "portal_disconnect_relogin_enabled", True):
            self.log.info("[无线会话恢复] 第二档断开重登未启用，保留现有会话；"
                          "可在设置 > 恢复中开启")
            return result
        self._session_reset_disabled_logged = False
        if disconnect:
            reset = self._reset_degraded_wifi_session(result, disconnect=True)
        else:
            reset = self._reset_degraded_wifi_session(result)
        if reset is None:
            return result
        repaired = getattr(reset, "repair", None)
        if repaired is not None:
            return repaired
        from dataclasses import replace
        detail = getattr(reset, "detail", "") or "本机无线会话重建未能完成"
        if getattr(reset, "error", None) in ("E_POST_GUARD_BLOCKED",
                                            "E_COLLECT_NOT_READY",
                                            "E_SESSION_RESET_COOLDOWN"):
            # POST 未发出：如实标记。门控挡回按分级重试；采集未就绪
            # 短退避不计惩罚（v0.13.25）。两者都不得记为第一档已
            # 执行、不得据此升级第二档。
            return replace(result, no_login_sent=True,
                           error_code=reset.error,
                           detail="%s；无线会话重建：%s" % (result.detail, detail))
        return replace(result, no_login_sent=False, detail="%s；无线会话重建：%s" % (result.detail, detail))

    def _reset_degraded_wifi_session(self, repair_result, disconnect=False):
        from campus_network import NetworkObserver, WindowsProbeEngine, _interface_dns
        from campus_session_reset import (has_confirmed_internet_failure,
                                          is_confirmed_degraded_auth,
                                          reset_wireless_session)
        from campus_dual_path import path_request_from_snapshot
        from tools import netdiag

        if not is_confirmed_degraded_auth(repair_result):
            return None

        def allowed():
            cfg = self.get_config()
            return (not self._cancelled()
                    and cfg.get("standby_session_reset_enabled", False)
                    and (not disconnect or cfg.get(
                        "portal_disconnect_relogin_enabled", True)))

        if not allowed():
            return None
        # 清除上一轮子原因，避免把旧挡回原因误记到本轮（留痕准确性）。
        self._portal_post_guard_reason = ""
        self._wifi_gate_reason = ""

        def observe_fresh():
            # v0.13.25 guard 有界等待刷新：快照不可信时不再立刻挡回，
            # 而是 singleflight 等待一轮采集完成（上限 GUARD_WAIT_MAX
            # 秒，多等待者共享同一轮）。第一档接受收紧窗口内的
            # DEGRADED LKG；第二档 accept_degraded=False，维持
            # trusted 硬门，只等新鲜可信快照。超期由调用方记
            # 「采集未就绪」短退避、不计惩罚。
            source_fn = getattr(self, "snapshot_source", None)
            source = source_fn() if callable(source_fn) else None
            wait_fresh = getattr(source, "wait_fresh", None)
            if callable(wait_fresh):
                observation = wait_fresh(
                    GUARD_WAIT_MAX, accept_degraded=not disconnect)
                self.last_observation = observation
                return observation
            observe = getattr(self, "_observe_snapshot", None)
            if callable(observe):
                return observe(time.monotonic())
            return source.observe(time.monotonic())

        def snapshot_reason(observation):
            bits = [str(getattr(observation, "reason", "") or ""),
                    str(getattr(observation, "detail", "") or ""),
                    str(getattr(observation, "mode", "") or "")]
            return "/".join(bit for bit in bits if bit) or "原因未记录"

        _SOFT_REASONS = {"STALE", "COLLECTING", "COLLECT_ERROR",
                         "COLLECT_TIMEOUT", "PARTIAL", "NO_DATA"}

        def collect_not_ready(observation):
            """等待超期后仍不可信且属采集链路软失败 ⇒ 采集未就绪。

            硬失败（结构不完整/代次真失效/外部快照）不算采集未就绪，
            仍走门控挡回分级，避免无限短退避掩盖真问题。
            """
            if getattr(observation, "trusted", False):
                return False
            if (not disconnect
                    and getattr(observation, "mode", "") == MODE_DEGRADED
                    and getattr(observation, "stale_for", 0.0)
                    <= TIER1_DEGRADED_MAX_STALE):
                return False
            return str(getattr(observation, "reason", "")).upper() \
                in _SOFT_REASONS

        def blocked_result(observation, where):
            from campus_snnu import BackupLinkResult
            reason = snapshot_reason(observation)
            if collect_not_ready(observation):
                self.log.info("[无线会话恢复] %s采集未就绪（%s），等待 "
                              "%.0fs 后仍未刷新，短退避重试、不计惩罚"
                              % (where, reason, GUARD_WAIT_MAX))
                return BackupLinkResult(
                    error="E_COLLECT_NOT_READY",
                    detail="采集未就绪（%s）：%s" % (where, reason))
            self.log.info("[无线会话恢复] %s快照不可信（%s），保留现有会话"
                          % (where, reason))
            return BackupLinkResult(
                error="E_POST_GUARD_BLOCKED",
                detail="网络快照不可信（%s）：%s" % (where, reason))

        target_ssid = (self.get_config().get("ssid") or "SNNU").strip()
        runner = netdiag.PowerShellRunner(timeout=12)
        observer = NetworkObserver(runner)
        _report_cache = {"report": None, "at": 0.0}

        def is_collect_not_ready_reason(reason):
            text = str(reason or "")
            if text.startswith("采集未就绪"):
                return True
            if "网络快照不可信" in text and any(
                    token in text.upper() for token in (
                        "STALE", "COLLECTING", "COLLECT_ERROR",
                        "COLLECT_TIMEOUT", "PARTIAL", "NO_DATA")):
                return True
            return any(token in text for token in (
                "网络采集查询失败", "批量查询", "查询超时", "TimeoutExpired"))

        def is_collect_exception(exc):
            if isinstance(exc, TimeoutError):
                return True
            if isinstance(exc, (RuntimeError, OSError)):
                text = str(exc)
                return any(token in text for token in (
                    "网络采集查询失败", "批量查询", "查询超时", "TimeoutExpired"))
            return False

        def collect_report(*, force=False):
            """带极短 TTL（3s）的实时网卡采集：消除 preflight→relogin 毫秒级重复冷启动。"""
            now_mono = time.monotonic()
            cached = _report_cache["report"]
            if (not force and cached is not None
                    and now_mono - _report_cache["at"] <= 3.0):
                return cached
            fresh_report = netdiag.collect_health(
                netdiag.PowerShellRunner(timeout=12))
            _report_cache["report"] = fresh_report
            _report_cache["at"] = time.monotonic()
            return fresh_report

        def check_target_ssid(interface_name):
            """实时复核 SSID；区分 netsh 查询异常与确认为异 SSID/已断开。"""
            actual_ssid, wifi_st = engine.wifi_state(interface_name)
            state_norm = str(wifi_st or "").strip().lower()
            if actual_ssid == target_ssid:
                return True, ""
            if actual_ssid is None and state_norm in (
                    "", "error", "unknown", "no-wireless"):
                # 瞬时 netsh 超时或空输出：短重试一次再定性。
                actual_ssid, wifi_st = engine.wifi_state(interface_name)
                state_norm = str(wifi_st or "").strip().lower()
                if actual_ssid == target_ssid:
                    return True, ""
                if actual_ssid is None and state_norm in ("", "error", "unknown"):
                    return False, (
                        "采集未就绪：SSID 查询失败"
                        "（接口=%s，状态=%s，期望=%s）"
                        % (interface_name or "默认",
                           wifi_st or "空", target_ssid))
            return False, (
                "当前 SSID 不是目标校园网"
                "（实测=%s，状态=%s，接口=%s，期望=%s）"
                % (actual_ssid or "无", wifi_st or "未知",
                   interface_name or "默认", target_ssid))

        def current_wifi(observation, expected, report, *, tier1=False):
            # Gate grading (2026-12-27 20:50 deadlock ruling): identity
            # facts (trusted snapshot, Wi-Fi index/IP, SSID, healthy
            # Ethernet carrying traffic, Portal route via another
            # physical interface) stay hard for both tiers.  Only the
            # no-logout first tier softens unclassifiable route /
            # egress mismatch / physical-route mismatch, because every
            # Portal request is interface-bound and L1 identity-checked
            # downstream; the disconnect tier keeps them hard.  Every
            # rejection records its specific sub-condition.
            def fail(reason):
                self._wifi_gate_reason = reason
                return None

            self._wifi_gate_reason = ""
            degraded = False
            if not getattr(observation, "trusted", False):
                # v0.13.25 第一档 DEGRADED LKG 强护栏：仅无注销第一档
                # 可凭 LKG 继续，且窗口收紧（stale_for ≤30s，即 LKG
                # 年龄 ≤60s）；实时 collect_health/源IP/SSID/适配器/
                # 代理-TUN 零变化在下方逐项硬复核，LKG 旧值只读比较、
                # 禁止回写。第二档维持 trusted 硬门，不进此分支。
                lkg = getattr(observation, "lkg_snapshot", None)
                if not tier1 or getattr(observation, "mode", "") != MODE_DEGRADED \
                        or lkg is None:
                    return fail("网络快照不可信（%s）"
                                % snapshot_reason(observation))
                if getattr(observation, "stale_for", 0.0) \
                        > TIER1_DEGRADED_MAX_STALE:
                    return fail("采集未就绪：DEGRADED LKG 超收紧窗口"
                                "（stale_for=%.0fs>%.0fs，%s）"
                                % (observation.stale_for,
                                   TIER1_DEGRADED_MAX_STALE,
                                   snapshot_reason(observation)))
                snapshot = lkg
                degraded = True
            else:
                snapshot = getattr(observation, "snapshot", None)
            wifi = getattr(snapshot, "wifi", None)
            egress = getattr(getattr(snapshot, "system", None), "egress", None)
            eth = getattr(snapshot, "ethernet", None)
            egress_index = getattr(egress, "if_index", None)
            tunnel_egress = any(item.if_index == egress_index and item.virtual is True
                                for item in report.adapters)
            portal_route = observer.route_lookup("202.117.144.205")
            from campus_physical_route import portal_route_kind
            route_kind = portal_route_kind(
                getattr(portal_route, "if_index", None),
                getattr(wifi, "if_index", None), report.adapters)
            eth_healthy = eth is not None and eth.state is HealthState.HEALTHY
            if wifi is None:
                return fail("快照缺少 Wi-Fi 接口")
            if wifi.if_index != expected.if_index or wifi.source_ip != expected.source_ip:
                return fail("Wi-Fi 接口或地址已变化（快照 %s/%s，期望 %s/%s）"
                            % (wifi.if_index, wifi.source_ip,
                               expected.if_index, expected.source_ip))
            if degraded:
                # 实时硬复核（不信 LKG 旧值）：源IP/物理适配器/代理-TUN
                # 签名必须与当前 collect_health 报告逐项一致。SSID 在
                # 函数末尾实时复核。任一不一致即挡回并记录子原因。
                realtime_ip = engine._wifi_source_ip(report, wifi.if_index)
                if realtime_ip != wifi.source_ip:
                    return fail("DEGRADED 实时源IP不一致（LKG %s，实时 %s）"
                                % (wifi.source_ip, realtime_ip or "无"))
                realtime_adapter = next(
                    (item for item in report.adapters
                     if item.if_index == wifi.if_index
                     and item.name == wifi.interface), None)
                if (realtime_adapter is None
                        or realtime_adapter.media != "wifi"
                        or realtime_adapter.virtual is True):
                    return fail("DEGRADED 实时物理 Wi-Fi 适配器无法确认"
                                "（ifIndex=%s 接口=%s）"
                                % (wifi.if_index, wifi.interface))
                from campus_network import proxy_tun_signature
                lkg_signature = tuple(
                    getattr(snapshot, "proxy_signature", ()) or ())
                if not lkg_signature:
                    return fail("DEGRADED LKG 无代理/TUN 签名，无法零变化核对")
                realtime_signature = proxy_tun_signature(report) + (
                    _system_proxy_signature(),)
                if realtime_signature != lkg_signature:
                    changed = sorted(
                        set(realtime_signature) ^ set(lkg_signature))
                    return fail("DEGRADED 代理/TUN 相对 LKG 已变化（%s），"
                                "禁止凭旧快照放行"
                                % ("；".join(changed) or "签名顺序/构成变化"))
                self.log.info("[无线会话恢复] 第一档 DEGRADED LKG 放行"
                              "（stale_for=%.0fs，实时源IP/适配器/代理-TUN"
                              "零变化已核对，旧值未回写）"
                              % getattr(observation, "stale_for", 0.0))
            if route_kind == "other":
                return fail("Portal 路由走其他物理接口")
            if route_kind not in ("wifi", "tunnel"):
                if not tier1:
                    return fail("Portal 路由无法分类（%s）" % route_kind)
                self.log.info("[无线会话恢复] Portal 路由无法分类（%s），"
                              "第一档绑卡+身份核对后放行" % route_kind)
            if egress_index is not None and egress_index != wifi.if_index \
                    and not tunnel_egress:
                if eth_healthy:
                    return fail("有线健康承载公网，禁止自动重登")
                if not tier1:
                    return fail("系统出口不是当前 Wi-Fi")
                self.log.info("[无线会话恢复] 系统出口不是当前 Wi-Fi 且有线未健康，"
                              "第一档绑卡放行")
            if egress_index is None and eth_healthy:
                return fail("出口未知且有线健康承载公网，禁止自动重登")
            if tunnel_egress or route_kind == "tunnel":
                if not getattr(self, "_tunnel_suspect_logged", False):
                    self.log.info("[无线会话恢复] 检测到 TUN/代理出口，Portal 交互"
                                  "走 Wi-Fi 接口绑定路径绕过隧道")
                    self._tunnel_suspect_logged = True
                if eth_healthy:
                    return fail("TUN 出口下有线健康承载公网，禁止自动重登")
                from campus_physical_route import PhysicalObserver
                try:
                    phys_observer = PhysicalObserver(observer, runner)
                    phys_observer.physical = {
                        item.if_index for item in report.adapters
                        if getattr(item, "virtual", None) is False
                        and getattr(item, "media", None) in ("wifi", "ethernet")
                    }
                    phys_route = phys_observer.route_lookup("8.8.8.8")
                    phys_idx = getattr(phys_route, "if_index", None)
                except Exception:
                    phys_idx = None
                if phys_idx != wifi.if_index:
                    if not tier1:
                        return fail("剔除隧道后物理出口不是当前 Wi-Fi")
                    self.log.info("[无线会话恢复] 物理出口核对未确认 Wi-Fi，"
                                  "第一档绑卡+身份核对后放行")
            ssid_ok, ssid_reason = check_target_ssid(wifi.interface)
            if not ssid_ok:
                return fail(ssid_reason)
            return snapshot, wifi

        stage = "活动网卡核对"
        started = time.monotonic()
        try:
            initial = observe_fresh()
            if not getattr(initial, "trusted", False) and not (
                    not disconnect
                    and getattr(initial, "mode", "") == MODE_DEGRADED
                    and getattr(initial, "lkg_snapshot", None) is not None
                    and getattr(initial, "stale_for", 0.0)
                    <= TIER1_DEGRADED_MAX_STALE):
                return blocked_result(initial, "初始核对")
            snapshot = (getattr(initial, "snapshot", None)
                        if getattr(initial, "trusted", False)
                        else getattr(initial, "lkg_snapshot", None))
            wifi = getattr(snapshot, "wifi", None)
            if wifi is None:
                self.log.info("[无线会话恢复] 快照缺少 Wi-Fi 接口"
                              "（%s），保留现有会话"
                              % snapshot_reason(initial))
                return None
            original = getattr(self, "_last_auth_binding", None)
            if original is not None and original != (wifi.if_index, wifi.source_ip, wifi.interface):
                self.log.info("[无线会话恢复] 认证后无线地址已变化"
                              "（认证时 %r，当前 %r），等待新一轮认证"
                              % (original, (wifi.if_index, wifi.source_ip,
                                            wifi.interface)))
                return None
            report = collect_report(force=True)
            selected = current_wifi(initial, wifi, report, tier1=not disconnect)
            if selected is None:
                reason = (getattr(self, "_wifi_gate_reason", "")
                          or "原因未记录")
                self.log.info("[无线会话恢复] 活动出口核对未通过（%s），保留现有会话"
                              % reason)
                # 子原因传播：采集未就绪短退避不计惩罚，其余门控挡回
                # 分级退避；不再返回 None 让控制器无原因计挡回。
                from campus_snnu import BackupLinkResult
                soft = is_collect_not_ready_reason(reason)
                return BackupLinkResult(
                    error=("E_COLLECT_NOT_READY" if soft
                           else "E_POST_GUARD_BLOCKED"),
                    detail="活动出口核对未通过：%s" % reason)
            snapshot, wifi = selected
            request = path_request_from_snapshot(snapshot, "wifi")
            if request is None:
                self.log.info("[无线会话恢复] 缺少接口绑定所需信息，保留现有会话")
                return None
            stage = "首轮绑定公网验证"
            first = self._verify_fresh(request)
            if not has_confirmed_internet_failure(first):
                self.log.info("[无线会话恢复] 首轮多目标失败证据不足，保留现有会话")
                return None

            adapter = next((item for item in report.adapters
                            if item.if_index == wifi.if_index
                            and item.name == wifi.interface), None)
            if (adapter is None or adapter.media != "wifi" or adapter.virtual is True
                    or engine._wifi_source_ip(report, wifi.if_index) != wifi.source_ip):
                self.log.info("[无线会话恢复] 无法确认当前物理 Wi-Fi 与地址，保留现有会话")
                return None

            credentials = get_credentials()
            if not credentials:
                self.log.info("[无线会话恢复] 未取得保存的凭据，保留现有会话")
                return None
            account = credentials[0]
            del credentials

            def failure_still_confirmed():
                nonlocal stage
                stage = "二次网卡与路由核对"
                if not allowed():
                    self.log.info("[无线会话恢复] 二次核对时恢复未启用或已取消")
                    return False
                fresh = observe_fresh()
                try:
                    current_report = collect_report(force=True)
                except Exception as exc:  # noqa: BLE001 - 采集失败走软退避
                    msg = str(exc)[:160] or "无详情"
                    if is_collect_exception(exc):
                        self._wifi_gate_reason = (
                            "采集未就绪：二次核对采集失败（%s：%s）"
                            % (type(exc).__name__, msg))
                        self.log.info("[无线会话恢复] %s，短退避重试"
                                      % self._wifi_gate_reason)
                        return False
                    raise
                current = current_wifi(fresh, wifi, current_report, tier1=not disconnect)
                if current is None:
                    self.log.info("[无线会话恢复] 二次核对未通过（%s），保留原会话"
                                  % (getattr(self, "_wifi_gate_reason", "")
                                     or "原因未记录"))
                    return False
                fresh_snapshot, fresh_wifi = current
                if (fresh_wifi.if_index != wifi.if_index
                        or fresh_wifi.source_ip != wifi.source_ip
                        or engine._wifi_source_ip(current_report, wifi.if_index) != wifi.source_ip):
                    self.log.info("[无线会话恢复] 二次核对 Wi-Fi 身份/源IP"
                                  "已变化（%s/%s→%s/%s，实时源IP %s）"
                                  % (wifi.if_index, wifi.source_ip,
                                     fresh_wifi.if_index, fresh_wifi.source_ip,
                                     engine._wifi_source_ip(
                                         current_report, wifi.if_index) or "无"))
                    return False
                fresh_request = path_request_from_snapshot(fresh_snapshot, "wifi")
                if fresh_request is None:
                    self.log.info("[无线会话恢复] 二次核对缺少接口绑定信息"
                                  "（%s），保留原会话"
                                  % (path_request_failure_reason(
                                      fresh_snapshot, "wifi") or "原因未记录"))
                    return False
                stage = "第二轮绑定公网验证"
                second = self._verify_fresh(fresh_request)
                stage = "重建前登录时间预留"
                from campus_recovery_deadline import seconds_left
                remaining = seconds_left()
                if remaining is not None:
                    self.log.info(f"[无线会话恢复] 已完成第二轮绑定验证，剩余 {remaining:.1f} 秒")
                from campus_hot_standby import _check_safe_remote, _wifi_ipv6_addresses
                wifi_ipv6 = _wifi_ipv6_addresses(current_report, wifi.if_index)
                if not has_confirmed_internet_failure(second):
                    self.log.info("[无线会话恢复] 第二轮绑定验证失败证据不足，保留原会话")
                    return False
                if not _check_safe_remote(self, wifi.source_ip, wifi_ipv6):
                    if disconnect:
                        # v0.13.27 A: 不恢复远控必断，远控敏感只留痕不挡第二档
                        self.log.info("[无线会话恢复] 远控敏感，第二档仍放行断开重登（不恢复远控必断）")
                    # No-logout renewal does not kick the session, so a
                    # sensitive remote channel is a soft condition for
                    # tier one (2026-12-27 20:50:52 block).
                    self.log.info("[无线会话恢复] 远控敏感，第一档无注销重认证放行")
                return True

            def portal_post_guard(_request=None):
                # 每条挡回都记录子原因并留日志（2026-12-28 12:04
                # 只看到「安全复核未通过」无法定位）；原因同时挂到
                # self._portal_post_guard_reason 供 relogin/journal 用。
                def block(reason):
                    self._portal_post_guard_reason = reason
                    self.log.info("[无线会话恢复] portal_post_guard 挡回"
                                  "（POST 未发出）：%s" % reason)
                    return False

                self._portal_post_guard_reason = ""
                if not allowed():
                    return block("恢复未启用或已取消")
                try:
                    fresh = observe_fresh()
                    current_report = collect_report(force=False)
                    if current_wifi(fresh, wifi, current_report, tier1=not disconnect) is None:
                        return block(getattr(self, "_wifi_gate_reason", "")
                                     or "活动网卡核对未通过")
                    if engine._wifi_source_ip(current_report, wifi.if_index) != wifi.source_ip:
                        return block("Wi-Fi 源地址已变化")
                    current_adapter = next(
                        (item for item in current_report.adapters
                         if item.if_index == wifi.if_index and item.name == wifi.interface),
                        None)
                    if (current_adapter is None or current_adapter.media != "wifi"
                            or current_adapter.virtual is True):
                        return block("当前物理 Wi-Fi 适配器无法确认")
                    ssid_ok, ssid_reason = check_target_ssid(wifi.interface)
                    if not ssid_ok:
                        return block(ssid_reason)
                except Exception as exc:  # noqa: BLE001 - 异常即挡回并留子原因
                    msg = str(exc)[:160] or "无详情"
                    if is_collect_exception(exc):
                        return block("采集未就绪：安全复核采集失败（%s：%s）"
                                     % (type(exc).__name__, msg))
                    return block("安全复核异常（%s：%s）"
                                 % (type(exc).__name__, msg))
                if not disconnect:
                    return True
                from campus_hot_standby import _check_safe_remote, _wifi_ipv6_addresses
                wifi_ipv6 = _wifi_ipv6_addresses(current_report, wifi.if_index)
                if not _check_safe_remote(self, wifi.source_ip, wifi_ipv6):
                    self.log.info("[无线会话恢复] 远控敏感，portal_post_guard 仍放行第二档")
                return True

            def relogin():
                nonlocal stage
                stage = "绑定无线重新登录"
                if not portal_post_guard(None):
                    from campus_snnu import BackupLinkResult
                    reason = (getattr(self, "_portal_post_guard_reason", "")
                              or "原因未记录")
                    self.log.info("[无线会话恢复] 重新登录前安全复核未通过"
                                  "（%s），中止 POST，未消耗冷却" % reason)
                    # 采集未就绪单独标记：短退避不计惩罚（v0.13.25/v0.13.26）；
                    # 其余门控挡回维持分级退避/停放报警。
                    error = ("E_COLLECT_NOT_READY"
                             if is_collect_not_ready_reason(reason)
                             else "E_POST_GUARD_BLOCKED")
                    return BackupLinkResult(
                        error=error,
                        detail="重新登录前安全复核未通过：%s" % reason)
                kwargs = dict(standby=False, reconnect_wifi=False, force_login=True)
                try:
                    params = inspect.signature(self._repair_standby_wifi).parameters
                    if "post_guard" in params or any(
                            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                        kwargs["post_guard"] = portal_post_guard
                except (TypeError, ValueError):
                    pass
                outcome = self._repair_standby_wifi(wifi, **kwargs)
                repair = getattr(outcome, "repair", None)
                self.log.info(f"[无线会话恢复] 重新登录返回，认证确认={getattr(repair, 'auth_ok', None)}，"
                              f"公网确认={getattr(repair, 'network_ok', None)}")
                return outcome

            with direct_session() as session:
                transport = WindowsProbeEngine(timeout=3).for_interface(
                    wifi.if_index, wifi.source_ip,
                    _interface_dns(report, wifi.if_index))
                if (not transport.interface_bound
                        or not transport.bind_session(session)):
                    self.log.info("[无线会话恢复] Portal 会话未绑定到当前 Wi-Fi，保留现有会话")
                    return None
                stage = "校园身份核对"
                cfg_now = self.get_config()
                try:
                    raw_val = cfg_now.get("standby_session_reset_cooldown", 300)
                    raw_cooldown = 300 if isinstance(raw_val, bool) else int(raw_val)
                except (TypeError, ValueError):
                    raw_cooldown = 300
                # v0.13.28 存量冷却迁移上限 300（第二档独立 900 不受影响）。
                reset_interval = max(60, min(300, raw_cooldown))
                if disconnect:
                    # Separate journal/cooldown: the first tier just reserved
                    # its own journal minutes ago and must not block tier two.
                    journal = (data_directory()
                               / "wireless-session-disconnect.json")
                    reset_interval = 900
                else:
                    journal = data_directory() / "wireless-session-reset.json"
                outcome = reset_wireless_session(
                    session=session, wifi=wifi, mac=adapter.mac, account=account,
                    journal=journal,
                    primary_ready=failure_still_confirmed,
                    relogin=relogin, operator=cfg_now.get("yys"),
                    reset_interval=reset_interval,
                    enabled=allowed(), cancelled=lambda: not allowed(),
                    preflight=lambda: portal_post_guard(None),
                    log=self.log.info,
                    **({"disconnect_first": True} if disconnect else {}))
                if outcome is None:
                    # preflight/二次核对因采集未就绪中止时 reset 返回
                    # None；把子原因传播为 E_COLLECT_NOT_READY，短退避
                    # 不计惩罚，而不是让控制器按 renewed=None 计挡回。
                    reason = (getattr(self, "_portal_post_guard_reason", "")
                              or getattr(self, "_wifi_gate_reason", ""))
                    if is_collect_not_ready_reason(reason):
                        from campus_snnu import BackupLinkResult
                        return BackupLinkResult(
                            error="E_COLLECT_NOT_READY",
                            detail="采集未就绪（POST 未发出）：%s" % reason)
                return outcome
        except Exception as exc:
            msg = str(exc)[:160] or "无详情"
            self.log.warning(f"[无线会话恢复] {stage}未完成，已用 {time.monotonic() - started:.1f} 秒，"
                             f"原因 {type(exc).__name__}：{msg}")
            if is_collect_exception(exc):
                from campus_snnu import BackupLinkResult
                return BackupLinkResult(
                    error="E_COLLECT_NOT_READY",
                    detail="采集未就绪（%s）：%s" % (stage, msg))
            return None

    def _verify_lifeline_paths(self, primary, alternate, *, on_missing_evidence=None,
                               on_routes=None):
        """Confirm the Windows route separately from physical link evidence."""
        verifier = self._build_path_verifier() if primary is not None or alternate is not None else None
        failed = False
        partially_online = False
        verified_paths = {}
        failed_paths = {}
        from campus_session_reset import has_confirmed_internet_failure

        for request in (primary, alternate):
            if request is None or (hasattr(request, "source_ip")
                                   and not engine._valid_source_ipv4(request.source_ip)):
                continue
            try:
                result = verifier.verify(request)
            except Exception as exc:
                self.log.warning("[三层恢复] 接口验证异常：%s", type(exc).__name__)
                continue
            if result.reliability != engine.PATH_OK:
                self.log.info("[三层恢复] %s 接口探测不可信：%s", request.role, result.reason)
                continue
            if result.allows_recovery:
                verified_paths[request.role] = request
                partially_online = True
                continue
            gate_error = getattr(result.gate_result, "error", None)
            if (not result.captive_portal and gate_error in {"dns", "connection", "timeout", "fake-ip"}
                    and sum(item.ok is True for item in result.cross_results) >= 2):
                self.log.warning("[三层恢复] %s 的备用公网探测通过，等待主探测复核", request.role)
                partially_online = True
                continue
            TrayApp._log_repeated(self,
                "lifeline-verify-fail-%s" % request.role, logging.INFO,
                "[三层恢复] %s 接口验证未通过：%s" % (request.role, result.reason))
            if has_confirmed_internet_failure(result):
                failed = True
                failed_paths[request.role] = request
        with direct_session() as session:
            system_ok, system_detail = verify_internet(
                session, timeout=(2, 2), stop_on_failed_gate=True)
            if not system_ok and verified_paths:
                # A single gate site failing through TUN must not pin the
                # state at "collection failed" forever while an
                # interface-bound path is verified (laptop chronic
                # None, 2026-12-27).  Re-probe the unbound system route
                # with cross targets: only unbound evidence counts.
                system_ok, system_detail = verify_internet(
                    session, timeout=(2, 3), stop_on_failed_gate=False)
                self.log.info("[三层恢复] 系统出口复核（已验证接口 %s）：%s"
                              % (",".join(sorted(verified_paths)), system_detail))
        self._uu_verified_path = verified_paths.get(primary.role) if system_ok and primary else None
        if system_ok and primary is None and set(verified_paths) == {"wifi"}:
            # A missing Ethernet request can be a stale UI hint. Revalidate
            # this single candidate against the OS before any wake operation.
            self._uu_verified_path = verified_paths["wifi"]
        if system_ok and "ethernet" in verified_paths:
            self._standby_paths = (verified_paths["ethernet"], verified_paths.get("wifi"),
                                   failed_paths.get("wifi"))
        if on_routes is not None and on_routes(system_ok, verified_paths, failed_paths):
            self._uu_verified_path = None
            return True
        if not system_ok and "fake-ip" in (system_detail or "") and not failed:
            # 系统出口解析被 TUN fake-ip 劫持且接口路径无确认失败：
            # 探测不可信而非离线，不判失败、不触发重认证死循环。
            self.log.info("[三层恢复] 系统出口 fake-ip 劫持，探测不可信：%s"
                          % system_detail)
            return None
        if system_ok:
            if on_routes is not None and "ethernet" not in verified_paths:
                return_to_wifi = getattr(self, "_maybe_return_to_campus_wifi", None)
                if return_to_wifi is not None and return_to_wifi() is False:
                    return None
            if (self._automatic_setup_armed
                    or getattr(self, "config", {}).get("allow_manual_proxy_recovery")
                    or (data_directory() / "manual-proxy-recovery.json").is_file()):
                self._guard_proxy_health()
            return True
        manual_guard = getattr(self, "_manual_proxy_guard", None)
        if manual_guard is not None:
            manual_guard.interrupt()
        if not partially_online:
            if failed:
                return False
            if on_missing_evidence is not None:
                on_missing_evidence()
        return None

    def _lifeline_route_tick(self, system_online, verified, failed):
        from types import SimpleNamespace

        from campus_network import NetworkObserver, resolve_roles, _interface_dns
        from campus_saved_wifi import enabled_profiles
        from campus_resilience import LifelineRoutePolicy
        from campus_route_guard import RouteJournal
        from tools import netdiag

        def authorized():
            cfg = self.get_config()
            return (cfg.get("failover_mode") == "AUTO" and cfg.get("auto_switch_authorized")
                    and cfg.get("lifeline_enabled") and not self._cancelled())

        if not authorized():
            self._lifeline_route_policy = None
            return False
        policy = getattr(self, "_lifeline_route_policy", None)
        if policy is None:
            policy = self._lifeline_route_policy = LifelineRoutePolicy()
        runner = netdiag.PowerShellRunner(timeout=10)
        from campus_physical_route import PhysicalObserver
        observer = PhysicalObserver(NetworkObserver(runner), runner)
        observer.physical = {item.interface_index for item in (*verified.values(), *failed.values())}
        # A virtual result must never be passed to the metric writer.
        egress = None
        if failed or (system_online and "ethernet" in verified):
            route = observer.route_lookup("8.8.8.8")
            egress = getattr(route, "if_index", None)
        now = time.monotonic()
        path = policy.choose(now, egress, system_online, verified, failed)
        from campus_route_safety import safe_return
        voluntary = system_online is True
        quiet = safe_return(self) if voluntary and "ethernet" in verified and (
            verified["ethernet"].interface_index != egress) else False
        if path is None or getattr(self, "_metric_blocked", False):
            return False
        if voluntary and not quiet:
            self.log.info("[出口切换] 有线已稳定，等待远控空闲复核")
            return False
        if path.role == "wifi" and not voluntary and "ethernet" not in failed:
            return False
        try:
            if RouteJournal(engine.LOG_DIR / "route_journal.json").pending():
                return False
            report = netdiag.collect_health(runner)
        except (OSError, RuntimeError, ValueError) as exc:
            self.log.warning("[在线守护] 路由变更前的数据复查失败：%s", type(exc).__name__)
            policy.note_attempt(now)
            return False
        roles = resolve_roles(report, engine._load_adapters_config())
        if not all(roles.values()) or egress not in {item.if_index for item in roles.values() if item}:
            return False
        observer.physical = {item.if_index for item in roles.values()}
        if observer.tunneled:
            self.log.info("[出口切换] Meta 隧道保持不变，复核底层物理出口 %s", egress)
        adapter = roles.get(path.role)
        if (adapter is None or adapter.if_index != path.interface_index
                or engine._wifi_source_ip(report, adapter.if_index) != path.source_ip
                or set(_interface_dns(report, adapter.if_index)) != set(path.dns_servers)):
            return False

        from campus_metric_tasks import TaskWriter
        try:
            writer = TaskWriter(roles)
        except ValueError:
            self.log.warning("[出口切换] 物理网卡标识不明确，未写入")
            return False
        if not writer.ready():
            self._metric_blocked = True
            self.log.warning("[出口切换] 未验证切换权限，停止尝试，请到在线守护重新授权")
            self.notify("需授权网络优先级", "请打开在线守护，授权自动切换网络出口")
            return False

        def recheck():
            if not authorized():
                return False, "自动切换已暂停或关闭"
            if path.role == "wifi":
                ssid, _state = wifi_state(adapter.name)
                cfg = self.get_config()
                if ssid != (cfg.get("ssid") or "SNNU").strip():
                    profiles = enabled_profiles(cfg)
                    current = next((item for item in engine.wifi_interfaces()
                                    if item.name == adapter.name and item.ssid == ssid), None)
                    if current is None or current.profile not in profiles:
                        return False, "当前无线网络未获自动接管授权"
            if not self._build_path_verifier().verify(path).allows_recovery:
                return False, "目标网卡公网复核未通过"
            if not voluntary:
                from campus_session_reset import has_confirmed_internet_failure
                broken = next((p for p in failed.values() if p.interface_index == egress), None)
                if not broken or not has_confirmed_internet_failure(self._verify_fresh(broken)):
                    return False, "原出口故障未能再次确认"
                if check_public()[0] is not False:
                    return False, "系统公网已经恢复或状态未知"
            elif not safe_return(self):
                return False, "远控活跃或状态不明，保留当前连接"
            current = observer.route_lookup("8.8.8.8")
            return (getattr(current, "if_index", None) == egress and authorized(),
                    "系统出口或切换授权已变化")

        def check_public():
            with direct_session() as session:
                return verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)

        def verify_after_switch():
            if not self._build_path_verifier().verify(path).allows_recovery:
                return False, "切换后目标接口公网验证失败"
            return check_public()

        writer.can_commit = lambda: authorized() and (not voluntary or safe_return(self))
        guard = engine._build_route_guard(
            observer, runner, roles.get("ethernet"), roles.get("wifi"),
            SimpleNamespace(yes=authorized(), metric_writer=writer), self.log)
        policy.note_attempt(now)
        result = guard.apply(path.role, "在线守护验证物理线路后切换",
                             precheck=recheck, postcheck=verify_after_switch)
        if result.ok:
            self.log.info("[出口切换] 已验证出口及公网：%s，UU 待新出口复核后触发",
                          path.role)
            self.snapshot_source().invalidate("在线守护网络出口已切换")
        else:
            self.log.warning("[出口切换] 未接管：%s", result.detail)
            if result.error in ("E_ROUTE_PERMISSION_DENIED", "E_ROUTE_ROLLBACK_FAILED"):
                self._metric_blocked = True
                self.notify("网络切换未完成", "请检查网络优先级权限和回滚状态")
        return result.ok

    def _test_saved_wifi(self, name):
        from campus_network import NetworkObserver, _interface_dns
        from campus_recovery_deadline import campus_deadline
        from campus_saved_wifi import saved_wifi, visible_wifi, wifi_candidates
        from tools import netdiag

        if self._repair_busy.is_set() or self._cancelled():
            self.notify("备用 Wi-Fi 测试", "正在执行其他网络操作，请稍后测试。")
            return
        self._repair_busy.set()
        original = None
        connected = False
        restored = True
        result = "没有可还原的当前无线连接"
        try:
            cfg = self.get_config()
            active = [item for item in engine.wifi_interfaces()
                      if item.connected and item.profile and item.ssid
                      and (not cfg.get("interface") or cfg["interface"] == item.name)]
            if len(active) != 1:
                return
            original = active[0]
            iface = original.name
            profiles = saved_wifi(engine._run_console, iface)
            visible = visible_wifi(engine._run_console, iface)
            target = (cfg.get("ssid") or "SNNU").strip()
            item = next(wifi_candidates([name], profiles or [], visible,
                                        engine._run_console, iface, target), None)
            result = "备用 Wi-Fi 当前不可用"
            if item is None or self._cancelled():
                return
            with campus_deadline(time.monotonic() + 20):
                connected = original.ssid != item.ssid
                if connected and not wifi_reconnect(
                        item.ssid, self.log, profile=item.profile, interface=iface, timeout=12,
                        wait=lambda: (wifi_state(iface)[0] == item.ssid and engine._ipv4_ready(iface))):
                    return
                report = NetworkObserver(netdiag.PowerShellRunner(timeout=5)).observe_wifi_binding()
                adapter = next((nic for nic in report.adapters if nic.name == iface
                                and nic.media == "wifi" and nic.virtual is False), None)
                if adapter and wifi_state(iface)[0] == item.ssid:
                    request = engine.PathVerificationRequest(
                        "wifi", adapter.if_index, engine._wifi_source_ip(report, adapter.if_index) or "",
                        interface_alias=iface, dns_servers=tuple(_interface_dns(report, adapter.if_index)))
                    if self._build_path_verifier().verify(request).allows_recovery:
                        result = "备用 Wi-Fi 公网验证通过"
        except (OSError, RuntimeError, ValueError):
            result = "未能验证备用 Wi-Fi 公网"
        finally:
            try:
                if original is not None and connected and wifi_state(original.name)[0] != original.ssid:
                    restored = wifi_reconnect(
                        original.ssid, self.log, profile=original.profile, interface=original.name,
                        timeout=10, wait=lambda: (wifi_state(original.name)[0] == original.ssid
                                                  and engine._ipv4_ready(original.name)))
                    self.snapshot_source().invalidate("备用 Wi-Fi 手动测试结束")
            finally:
                self._repair_busy.clear()
                self.notify("备用 Wi-Fi 测试", result if restored else result + "，原连接未能还原")

    def _backup_gate(self):
        from campus_backup_network import BackupNetworkGate
        gate = getattr(self, "_backup_network_gate", None)
        if gate is None:
            gate = BackupNetworkGate()
            try:
                self._backup_network_gate = gate
            except Exception:
                pass
        return gate

    def _campus_parked(self):
        lifeline = getattr(self, "_lifeline", None)
        return bool(getattr(lifeline, "_degraded_parked", False))

    def _note_backup_failure(self, *, parked=False):
        from campus_backup_network import failure_threshold
        cfg = self.get_config()
        return self._backup_gate().note_failure(
            time.monotonic(), parked=parked,
            threshold=failure_threshold(cfg))

    def _try_backup_wifi(self):
        from campus_backup_network import backup_network_enabled
        from campus_network import NetworkObserver, resolve_roles, _interface_dns
        from campus_recovery_deadline import CampusDeadlineExpired, campus_deadline
        from campus_saved_wifi import enabled_profiles, saved_wifi, visible_wifi, wifi_candidates
        from tools import netdiag

        def enabled():
            cfg = self.get_config()
            return bool(cfg.get("auto_switch_authorized") and cfg.get("failover_mode") == "AUTO"
                        and cfg.get("lifeline_enabled") and backup_network_enabled(cfg)
                        and not self._cancelled())

        cfg = self.get_config()
        order = enabled_profiles(cfg)
        if not order or not enabled() or time.monotonic() < getattr(self, "_backup_retry_at", 0):
            return False
        with direct_session() as session:
            current_online, _ = verify_internet(session, timeout=(1, 1), stop_on_failed_gate=True)
        if current_online:
            self._backup_gate().note_recovered()
            return True
        # Debounce: consecutive-failure threshold (parked bypasses it) and
        # at most one backup transition episode per switch interval.
        gate = self._backup_gate()
        decision = gate.can_enter(cfg, time.monotonic(),
                                  parked=self._campus_parked())
        if not decision.allowed:
            self._backup_retry_at = decision.retry_at or time.monotonic() + 30
            TrayApp._log_repeated(self, "backup-network-gate", logging.INFO,
                                  "[备用网络] %s" % decision.reason)
            return False
        self.log.info("[备用网络] %s，尝试已保存备用 Wi-Fi", decision.reason)
        # Early exits below (no Wi-Fi role, scan failure) must not spin:
        # the final-failure path extends this to the full switch budget
        # when an SSID change was actually attempted.
        self._backup_retry_at = time.monotonic() + 30
        switched = False
        runner = netdiag.PowerShellRunner(timeout=5)
        observer = NetworkObserver(runner)
        try:
            report = observer.observe_wifi_binding()
            wifi = resolve_roles(report, engine._load_adapters_config())["wifi"]
        except (OSError, RuntimeError, ValueError):
            return False
        if wifi is None or wifi.virtual is not False:
            return False
        if cfg.get("auto_wifi_radio_enabled") and not wifi_state(wifi.name)[0]:
            from campus_wifi_radio import ensure_radio
            try:
                ensure_radio(self, wifi)
            except RepairDeferred as exc:
                self.log.info("[备用网络] %s", exc)
                return False
        iface = wifi.name
        original = next((item for item in engine.wifi_interfaces() if item.name == iface), None)
        profiles = saved_wifi(engine._run_console, iface)
        if profiles is None:
            return False
        visible = visible_wifi(engine._run_console, iface)
        target = (cfg.get("ssid") or "SNNU").strip()

        for item in wifi_candidates(order, profiles, visible, engine._run_console, iface, target):
            if not enabled() or item.profile not in enabled_profiles(self.get_config()):
                return False
            try:
                with campus_deadline(time.monotonic() + 20):
                    if wifi_state(iface)[0] != item.ssid:
                        with direct_session() as session:
                            if verify_internet(session, timeout=(1, 1), stop_on_failed_gate=True)[0]:
                                return True
                    if not enabled() or item.profile not in enabled_profiles(self.get_config()):
                        return False
                    if wifi_state(iface)[0] != item.ssid:
                        if not switched:
                            # First real SSID change consumes this
                            # episode's switch slot; further candidates
                            # in the same episode and the rollback to the
                            # original SSID are not new episodes.
                            gate.note_attempt(time.monotonic())
                            switched = True
                        if not wifi_reconnect(
                                item.ssid, self.log, profile=item.profile,
                                interface=iface, timeout=12,
                                wait=lambda: (wifi_state(iface)[0] == item.ssid
                                              and engine._ipv4_ready(iface))):
                            continue
                    report = observer.observe_wifi_binding()
                    address = engine._wifi_source_ip(report, wifi.if_index)
                    request = engine.PathVerificationRequest(
                        "wifi", wifi.if_index, address or "", interface_alias=iface,
                        dns_servers=tuple(_interface_dns(report, wifi.if_index)))
                    if (wifi_state(iface)[0] != item.ssid
                            or not self._build_path_verifier().verify(request).allows_recovery):
                        continue
                    from campus_physical_route import PhysicalObserver
                    routes = PhysicalObserver(observer, runner)
                    routes.physical = {wifi.if_index}
                    route = routes.route_lookup("8.8.8.8")
                    with direct_session() as session:
                        online, _ = verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)
                    if online and getattr(route, "if_index", None) == wifi.if_index:
                        self.log.info("[在线守护] 备用 Wi-Fi %s 已接管系统出口", item.ssid)
                        gate.note_active(item.profile,
                                         time.monotonic() if switched else None)
                        # UU trigger point: the verified backup egress is
                        # the path the UU wake check re-verifies, so UU
                        # recovery follows this exit in the same tick
                        # instead of waiting for a fresh path scan.
                        self._uu_verified_path = request
                        self.snapshot_source().invalidate("备用 Wi-Fi 接管")
                        return True
                    gate.note_active(item.profile,
                                     time.monotonic() if switched else None)
                    self.snapshot_source().invalidate("备用 Wi-Fi 已验证，等待系统出口复核")
                    # The connection itself is usable. Leave it up so the
                    # normal route transaction can validate the transition.
                    return False
            except (CampusDeadlineExpired, OSError, RuntimeError):
                self.log.info("[在线守护] 备用 Wi-Fi %s 未能在本轮验证", item.ssid)
        if (enabled() and original and original.ssid and original.profile in profiles
                and (original.profile in order or original.ssid == target)
                and wifi_state(iface)[0] != original.ssid):
            wifi_reconnect(original.ssid, self.log, profile=original.profile,
                           interface=iface, timeout=8,
                           wait=lambda: wifi_state(iface)[0] == original.ssid)
        from campus_backup_network import switch_interval
        self._backup_retry_at = (
            gate.last_switch_at + switch_interval(cfg) if switched
            else time.monotonic() + 30)
        self.log.info("[在线守护] 本轮没有可用的授权备用 Wi-Fi")
        return False

    def _maybe_return_to_campus_wifi(self):
        """Prefer SNNU again only when testing it will not cut an active session."""
        from campus_backup_network import backup_network_enabled
        from campus_recovery_deadline import campus_deadline
        from campus_route_safety import safe_return
        from campus_saved_wifi import visible_wifi

        cfg = self.get_config()
        guard = getattr(self, "remote", None)
        now = time.monotonic()
        if (not cfg.get("backup_wifi_profiles") or not cfg.get("auto_switch_authorized")
                or cfg.get("failover_mode") != "AUTO" or self._cancelled()
                or not backup_network_enabled(cfg)
                or guard is None or not cfg.get("remote_guard")):
            return
        if not safe_return(self):
            self._campus_visible_since = None
            return
        if now < getattr(self, "_campus_scan_at", 0):
            return
        self._campus_scan_at = now + 25
        if now < max(getattr(self, "_campus_failback_at", 0),
                     getattr(self, "_device_limit_retry_at", 0),
                     getattr(getattr(self, "_lifeline", None), "campus_retry_at", 0)):
            return

        target = (cfg.get("ssid") or "SNNU").strip()
        current = [item for item in engine.wifi_interfaces()
                   if item.connected and item.profile in cfg["backup_wifi_profiles"]
                   and item.ssid and item.ssid != target
                   and (not cfg.get("interface") or item.name == cfg["interface"])]
        if len(current) != 1:
            self._campus_visible_since = None
            return
        original = current[0]
        nearby = visible_wifi(engine._run_console, original.name)
        if nearby is None or target not in nearby:
            self._campus_visible_since = None
            return
        since = getattr(self, "_campus_visible_since", None)
        if since is None:
            self._campus_visible_since = now
            return
        if now - since < 120 or self.get_config() != cfg or self._cancelled():
            return
        if not safe_return(self):
            return
        # Same 15-minute transition budget as entering backup: a campus
        # return right after a backup switch waits instead of flapping.
        # Keep _campus_visible_since so the stability evidence is not lost.
        gate = TrayApp._backup_gate(self)
        decision = gate.can_return(cfg, now)
        if not decision.allowed:
            TrayApp._log_repeated(self, "backup-network-return", logging.INFO,
                                  "[备用网络] %s" % decision.reason)
            return
        gate.note_attempt(now)
        self._campus_failback_at = now + 300
        self._campus_visible_since = None
        ready = False
        try:
            with campus_deadline(now + 45):
                if wifi_reconnect(target, self.log, profile=cfg.get("profile"),
                                  interface=original.name, timeout=15,
                                  wait=lambda: (wifi_state(original.name)[0] == target
                                                and engine._ipv4_ready(original.name))):
                    result = self._repair_lifeline_wifi(wifi_only=True)
                    if result.network_ok is True:
                        with direct_session() as session:
                            ready, _ = verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)
        except (RepairDeferred, OSError):
            pass
        finally:
            if not ready and wifi_state(original.name)[0] != original.ssid:
                wifi_reconnect(original.ssid, self.log, profile=original.profile,
                               interface=original.name, timeout=10,
                               wait=lambda: wifi_state(original.name)[0] == original.ssid)
            self.snapshot_source().invalidate("SNNU 切回复核完成")
        if ready:
            gate.note_returned(now)
            # The backup-egress UU path is stale after the SSID change;
            # UU re-triggers once the campus egress is re-verified.
            self._uu_verified_path = None
            self.log.info("[在线守护] 远控空闲，已切回 SNNU")
            return True
        with direct_session() as session:
            online, _ = verify_internet(session, timeout=(2, 2), stop_on_failed_gate=True)
            return online

    def _observe_lifeline_uu(self, now=None):
        import campus_resilience_windows as native

        now = time.monotonic() if now is None else now
        available = getattr(self, "_uu_available", None)
        if available is not True and now >= getattr(self, "_uu_discovery_at", 0):
            available = self._uu_available = native.uu_available()
            self._uu_discovery_at = now + (15 if available is None else 60)
        if available is not True:
            if isinstance(self, TrayApp):
                policy = self._wake_policy()
                with policy.lock:
                    policy.monitor.reset()
                policy.observe(None, self)
                self._uu_detail = "进程状态待确认"
            return None
        if not isinstance(self, TrayApp):
            return native.uu_connected()
        wake = self._wake_policy()
        with wake.lock:
            connected = wake.monitor.refresh(self)
        wake.observe(connected, self)
        return connected

    def _wake_policy(self):
        from campus_uu_watch import Wake
        from campus_uu_session import SessionMonitor
        policy = Wake()
        policy.monitor = SessionMonitor()
        return self.__dict__.setdefault("_uu_watch", policy)

    def _uu_service_health_policy(self):
        from campus_uu_watch import ServiceHealth
        return self.__dict__.setdefault("_uu_service_health", ServiceHealth())

    def _schedule_uu_service_health(self):
        """本机恢复成功后武装 UU 健康检查（宽限期满、总外连 0 才重启服务）。

        纯本地触发：不依赖远控会话 / 远程指令。单飞线程等到到期后执行
        一次检查；开关在到期时再复核，等待期间关闭即不动作。
        """
        if self.get_config().get("uu_service_health_enabled", True) is False:
            return
        policy = self._uu_service_health_policy()
        policy.note_recovery()
        busy = self.__dict__.setdefault(
            "_uu_service_health_busy", threading.Event())
        if busy.is_set():
            return  # 已有线程在等到期；武装状态由 policy 持有，不丢失
        busy.set()

        def _run():
            try:
                while True:
                    wait = policy.seconds_until_due()
                    if wait is None:
                        return
                    if wait > 0:
                        _REAL_SLEEP(min(wait, 5.0))
                        continue
                    policy.run_due(self)
                    # 检查期间若有新的恢复事件重新武装，继续等下一次到期。
                    if policy.seconds_until_due() is None:
                        return
            except Exception as exc:  # 健康检查不得影响监测主流程
                self.log.warning("[UU健康] 健康检查异常：%s", type(exc).__name__)
            finally:
                busy.clear()

        try:
            threading.Thread(target=_run, daemon=True,
                             name="campus-uu-service-health").start()
        except Exception as exc:
            busy.clear()
            self.log.warning("[UU健康] 健康检查线程启动失败：%s",
                             type(exc).__name__)

    def _lifeline_tick(self):
        if self._lifeline_busy.is_set() or self._repair_busy.is_set():
            return
        now = time.monotonic()
        pending_campus = getattr(self, "_campus_window", None)
        fallback_due = (pending_campus is not None and pending_campus.exhausted
                        and pending_campus.backup_enabled(self.get_config())
                        and now >= getattr(self, "_backup_retry_at", 0))
        if now < self._lifeline_next and not fallback_due:
            return
        try:
            interval = max(5, min(120, int(
                self.get_config().get("recovery_probe_interval", 10))))
        except (TypeError, ValueError):
            interval = 10
        recovering = getattr(self, "_lifeline", None)
        if recovering is not None and recovering.last_network is False:
            interval = min(interval, 5)
        self._lifeline_next = now + interval
        self._lifeline_busy.set()
        self._repair_busy.set()

        def active(action):
            def run(*args):
                if self._cancelled() or not self.get_config().get("lifeline_enabled", False):
                    raise RuntimeError("三层恢复已暂停或关闭")
                return action(*args)
            return run

        from campus_recovery_deadline import CampusDeadlineExpired, operation_timeout
        from campus_resilience import CampusRecoveryWindow

        window = getattr(self, "_campus_window", None)
        if window is None:
            window = self._campus_window = CampusRecoveryWindow(clock=time.monotonic)

        def fallback():
            if not window.backup_enabled(self.get_config()):
                return False
            if TrayApp._campus_parked(self):
                TrayApp._note_backup_failure(self, parked=True)
            return TrayApp._try_backup_wifi(self)

        def campus(action):
            def run(*args):
                window.prepare_retry(self.get_config())
                try:
                    with window.scope():
                        operation_timeout(1)
                        result = action(*args)
                except (RepairDeferred, CampusDeadlineExpired) as exc:
                    if window.exhausted:
                        self.log.info("[在线守护] SNNU 恢复窗口已结束，检查备用网络")
                        if fallback():
                            window.clear()
                    raise RepairDeferred(str(exc)) from exc
                if (isinstance(result, RepairResult) and result.needs_user) or window.exhausted:
                    self.log.info("[在线守护] SNNU 无法继续本轮恢复，检查备用网络")
                    if fallback():
                        window.clear()
                return result
            return run

        wifi_only_needed = False

        def mark_missing_evidence():
            nonlocal wifi_only_needed
            wifi_only_needed = True

        def network_ok():
            nonlocal wifi_only_needed
            self._uu_verified_path = None
            self._standby_paths = (None, None, None)
            wifi_only_needed = False

            # Lifeline health must use the same interface-scoped verifier as
            # the dual-path recovery flow.  The old unbound probe could fail
            # on one public hostname (or use the wrong default route) and then
            # make the recovery controller reset Wi-Fi unnecessarily.
            controller = getattr(self, "dual_path", None)
            role = self._active_role_hint()
            other = "wifi" if role == "ethernet" else "ethernet"
            requests = {}
            if controller is not None:
                requests = {candidate: controller.verification_request(candidate)
                            for candidate in (role, other)}
            # A snapshot can be temporarily untrusted while its collector is
            # rebuilding after DHCP/interface changes.  Refresh the read-only
            # facts once and derive whichever physical path is actually
            # present; do not let a stale ``ethernet`` fallback suppress Wi-Fi
            # recovery on a Wi-Fi-only machine.
            if not requests.get(role) or not requests.get(other):
                try:
                    observation = self._observe_snapshot(time.monotonic())
                    snapshot = getattr(observation, "usable_snapshot", None)
                    if snapshot is None and getattr(observation, "trusted", False):
                        snapshot = getattr(observation, "snapshot", None)
                    if snapshot is not None:
                        for candidate in (role, other):
                            request = path_request_from_snapshot(
                                snapshot, candidate,
                                generation=(controller.network_epoch if controller else 0))
                            if request is not None:
                                requests[candidate] = request
                except Exception as exc:
                    self.log.info("[三层恢复] 活动接口快照暂不可用：%s", type(exc).__name__)
            online = self._verify_lifeline_paths(
                requests.get(role), requests.get(other), on_missing_evidence=mark_missing_evidence,
                on_routes=lambda online, verified, failed: TrayApp._lifeline_route_tick(
                    self, online, verified, failed))
            if online is True:
                TrayApp._backup_gate(self).note_recovered()
                window.clear()
            elif online is False:
                # One confirmed-failure observation per lifeline tick feeds
                # the backup threshold; unknown (None) never counts.
                TrayApp._note_backup_failure(
                    self, parked=TrayApp._campus_parked(self))
                if window.exhausted and fallback():
                    window.clear()
                    return True
            elif wifi_only_needed and window.exhausted and fallback():
                window.clear()
                return True
            return online

        def wifi_only_repair():
            if not wifi_only_needed:
                return None
            return campus(repair)(True)

        def recheck_degraded():
            # No repeat login POST during auth cooldown. Only the verified local
            # session renewal may log in again, after its own persisted guard.
            from campus_session_reset import is_confirmed_degraded_auth
            previous = getattr(self, "_last_result", None)
            if (is_confirmed_degraded_auth(previous) and getattr(self, "_last_auth_binding", None)
                    and not getattr(previous, "needs_user", False)):
                self._last_result = TrayApp._renew_lifeline_session(self, window, previous)
                if self._last_result is not previous:
                    return self._last_result

        def disconnect_relogin():
            # Second tier: only after the controller confirmed the ghost
            # session survived the no-logout renewal.  Identity checks,
            # interface binding, captcha relogin and the persisted
            # cooldown all live in the shared session-reset path.
            from campus_session_reset import is_confirmed_degraded_auth
            previous = getattr(self, "_last_result", None)
            if (is_confirmed_degraded_auth(previous)
                    and getattr(self, "_last_auth_binding", None)
                    and not getattr(previous, "needs_user", False)):
                self._last_result = TrayApp._renew_lifeline_session(
                    self, window, previous, disconnect=True)
                if self._last_result is not previous:
                    return self._last_result
            self.log.info("[三层恢复] 第二档断开重登未执行："
                          "缺少已确认的假在线结果或认证绑定")

        def repair(wifi_only=False):
            if wifi_only:
                result = self._repair_lifeline_wifi(wifi_only=True)
            else:
                result = self._repair_lifeline_wifi()
            result = TrayApp._renew_lifeline_session(self, window, result)
            self._last_result = result
            error_code = str(getattr(result, "error_code", "") or "").upper()
            detail_upper = str(getattr(result, "detail", "") or "").upper()
            if (getattr(result, "needs_user", False)
                    or error_code in (E_AUTH_REJECTED, E_AUTH_CAPTCHA, E_AUTH_DEVICE_LIMIT,
                                      "E_SNNU_AUTH_FAILED")
                    or "E_SNNU_AUTH_FAILED" in detail_upper):
                if not self._lifeline_auth_notified:
                    self._lifeline_auth_notified = True
                    self._ui_post(lambda: self.notify(
                        "校园网需要手动登录",
                        "自动登录未完成，请打开校园网登录页填写账号、密码和验证码：%s"
                        % PORTAL_ROOT))
            return result

        def network_repair():
            """Layer one: only ask Windows to reconnect SNNU Wi-Fi.

            Portal credentials and proxy changes belong to the second layer;
            keeping this action small makes a transient Wi-Fi drop cheap and
            prevents a healthy proxy configuration from being touched.
            """
            cfg = self.get_config()
            current_ssid, _state = wifi_state(cfg.get("interface"))
            target_ssid = (cfg.get("ssid") or "SNNU").strip()
            if current_ssid and current_ssid.strip() == target_ssid:
                if not engine._ipv4_ready(cfg.get("interface")):
                    renewed = wifi_renew(cfg.get("interface"), self.log)
                    if renewed:
                        return True, "Wi-Fi 已连接，DHCP 续租后地址已恢复"
                    self.log.warning("Wi-Fi 已关联但无可用 IPv4，DHCP 续租失败，暂不强制重连")
                    return False, "Wi-Fi 已关联但未获得可用 IPv4"
                # The link is already associated.  Do not issue ``netsh
                # wlan connect`` for a Portal/DNS problem: Windows may tear
                # down the adapter even though only authentication is stale.
                return None  # No adapter action, so no stabilization delay.
            if not current_ssid and cfg.get("auto_wifi_radio_enabled"):
                from campus_metric_tasks import local_roles
                from campus_wifi_radio import restore_link
                wifi = local_roles().get("wifi")
                if wifi and restore_link(self, wifi):
                    return True, "校园无线已连接，正在验证公网"
            from campus_saved_wifi import visible_wifi
            iface = cfg.get("interface")
            if not iface:
                available = engine.wifi_interfaces()
                if len(available) == 1:
                    iface = available[0].name
            nearby = visible_wifi(engine._run_console, iface) if iface else None
            if nearby is not None and target_ssid not in nearby:
                return RepairResult(needs_user=True, no_login_sent=True,
                                    detail="附近暂未找到 SNNU，转备用 Wi-Fi")
            ok = wifi_reconnect(cfg.get("ssid") or "SNNU", self.log,
                                profile=cfg.get("profile"),
                                interface=cfg.get("interface"))
            return bool(ok), "Wi-Fi 已重新连接" if ok else "Wi-Fi 常规重连未完成"

        def restart_uu_after_network():
            path = getattr(self, "_uu_verified_path", None)
            if path is None or self._uu_available is not True:
                self.log.info("[UU复核] 未唤起：%s", "无已验证出口" if path is None else "UU 未确认安装")
                return False
            try:
                from campus_uu_session import physical_path

                def verify():
                    if not physical_path(path):
                        self.log.info("[UU复核] 物理出口不匹配或网卡信息已变化")
                        return False
                    if not self._build_path_verifier().verify_gate(path).allows_recovery:
                        self.log.info("[UU复核] 绑定接口公网复核失败")
                        return False
                    return True
                return self._wake_policy().attempt(self, verify, sustained=True)
            except Exception as exc:
                self.log.warning("[UU复核] 数据不可用，保留进程：%s", type(exc).__name__)
                return False

        def reboot_ready():
            from campus_resilience_windows import session_locked
            if (not self.get_config().get("lifeline_reboot_enabled", False)
                    or not session_locked()):
                return False
            if _portal_result_blocks_computer_reboot(self._last_result):
                self.log.info("[三层恢复] 最近一次 Portal 结果表示需重新认证或人工处理，保留电脑并继续恢复")
                return False
            from campus_boot import autologon_ready
            return bool(get_autostart() and autologon_ready())

        def run():
            try:
                from campus_resilience import RecoveryController, RecoveryOps
                import campus_resilience_windows as native
                if self._lifeline is None:
                    ops = RecoveryOps(
                        network_ok=network_ok, uu_ok=lambda: TrayApp._observe_lifeline_uu(self),
                        uu_required=lambda: getattr(self, "_uu_available", None) is not False,
                        restart_uu=active(restart_uu_after_network),
                        proxy_snapshot=native.proxy_snapshot,
                        proxy_disable=active(native.proxy_disable),
                        proxy_restore=native.proxy_restore, repair=active(campus(repair)),
                        reboot_ready=reboot_ready,
                        reboot=active(native.schedule_reboot), cancel_reboot=native.cancel_reboot,
                        network_repair=active(campus(network_repair)),
                        wifi_only_repair=active(wifi_only_repair),
                        standby_repair=active(lambda: TrayApp._maintain_hot_standby(self)),
                        recheck_degraded=active(lambda: None if window.exhausted else campus(recheck_degraded)()),
                        disconnect_relogin=active(lambda: None if window.exhausted else campus(disconnect_relogin)()))
                    self._lifeline = RecoveryController(
                        data_directory() / "recovery.json", ops,
                        policy=RecoveryPolicy(
                            # The first failed probe already counts towards the threshold.
                            confirmation_delay=float(min(interval, 5) * max(0, int(
                                self.get_config().get("recovery_failure_threshold", 3)) - 1)),
                            failure_samples=max(1, int(
                                self.get_config().get("recovery_failure_threshold", 3))),
                            network_repair_delay=5.0,
                            repair_retry_delay=float(max(180, min(3600, int(
                                self.get_config().get("auth_retry_cooldown", 300))))),
                            uu_observe_delay=10.0,
                            uu_restart_delay=5.0,
                            uu_confirmation_delay=30.0,
                            manage_system_proxy=False,
                            degraded_disconnect_enabled=bool(
                                self.get_config().get(
                                    "portal_disconnect_relogin_enabled", True)),
                            reboot_countdown=60.0),
                        log=lambda message: self.log.info("[三层恢复] %s", message))
                self._lifeline.tick(allow_reboot=bool(
                    self.get_config().get("lifeline_reboot_enabled", False)))
                self._lifeline_observed_at = time.monotonic()
                # UU 健康检查只认本机恢复事件：先见断网、后见恢复才武装；
                # 开机即在线 / 持续在线不触发，未确认（None）保留断网标记。
                if self._lifeline.last_network is False:
                    self._uu_health_was_offline = True
                elif self._lifeline.last_network is True and getattr(
                        self, "_uu_health_was_offline", False):
                    self._uu_health_was_offline = False
                    self._schedule_uu_service_health()
                if (TrayApp._campus_parked(self)
                        and self._lifeline.last_network is not True):
                    # Parked = campus recovery is alarm-and-observe only;
                    # that is an explicit backup trigger, not a reason to
                    # sit offline until the campus window expires.  The
                    # gate still enforces list/switch/15-minute limits,
                    # and a successful backup sets the UU verified path.
                    TrayApp._note_backup_failure(self, parked=True)
                    if fallback():
                        window.clear()
                        self._lifeline.last_network = True
                        self.log.info(
                            "[备用网络] 停放后已切备用出口，UU 随出口复核触发")
                if (self._lifeline.last_network is not True or self._lifeline.last_uu is False):
                    standby = getattr(self, "_hot_standby", None)
                    if standby:
                        standby.clear()
                system_ok = self._lifeline.last_network
                if system_ok is not True:
                    policy = self._wake_policy()
                    with policy.lock:
                        policy.monitor.reset()
                    policy.observe(None, self)
                    self._uu_detail = ""
                self._last_system_probe = ((system_ok, "三层恢复独立公网校验")
                                           if system_ok is not None else None)
                uu_absent = getattr(self, "_uu_available", None) is False
                healthy = self._lifeline.last_network is True and (
                    self._lifeline.last_uu is True or uu_absent)
                if healthy:
                    self._lifeline_auth_notified = False
                proxy_state = getattr(self, "_lifeline_proxy_state", None)
                proxy_note = {
                    "temporarily_disabled": "Windows 系统代理临时关闭",
                    "unavailable": "系统代理异常",
                    "unsupported": "系统代理自动配置脚本需人工处理",
                }.get(proxy_state) if system_ok is True else None
                detail = self._lifeline.detail
                if (system_ok is True and not uu_absent and self._lifeline.last_uu is None
                        and getattr(self, "_uu_detail", "")):
                    detail = "公网正常，UU " + self._uu_detail
                if proxy_note:
                    detail += "，" + proxy_note
                self.set_state("online" if healthy else "reconnecting", detail)
            except Exception as exc:
                self.log.warning("[三层恢复] 本轮未完成：%s", type(exc).__name__)
                self.set_state("error", "三层恢复本轮失败（%s），下轮继续" % type(exc).__name__)
            finally:
                self._repair_busy.clear()
                self._lifeline_busy.clear()
        try:
            threading.Thread(target=run, daemon=True, name="campus-lifeline").start()
        except Exception as exc:
            self._repair_busy.clear()
            self._lifeline_busy.clear()
            self.log.warning("[三层恢复] 线程启动失败：%s", type(exc).__name__)

    def _on_update_download(self) -> None:
        if self._update_install_busy.is_set():
            return
        info = getattr(self, "_update_info", None)
        if info is None or not is_newer(info.tag, __version__):
            self.on_check_update_now()
            return
        if not getattr(sys, "frozen", False):
            self.notify("源码运行", "应用内安装适用于 EXE 版本，请先构建或下载正式安装包。")
            return
        self._update_install_busy.set()
        controller = getattr(self, "_qt_controller", None)
        use_tk = controller is None and self.root is not None
        cancelled = threading.Event()
        qt_dialog = [None]
        window = None
        label = None
        bar = None

        if use_tk:
            window = tk.Toplevel(self.root)
            window.title("下载并安装 " + info.tag)
            label = ttk.Label(window, text="正在获取校验文件…", padding=18)
            label.pack()
            bar = ttk.Progressbar(window, length=340, mode="determinate")
            bar.pack(padx=18, pady=10)

            def close():
                cancelled.set()
                window.destroy()

            window.protocol("WM_DELETE_WINDOW", close)
        else:
            def _open_qt_dialog():
                try:
                    from PySide6 import QtWidgets
                    app_inst = QtWidgets.QApplication.instance()
                    if app_inst is None:
                        self.notify("正在下载更新", "正在下载 " + info.tag)
                        return
                    parent = getattr(controller, "window", None) if controller is not None else None
                    dlg = QtWidgets.QProgressDialog("正在获取校验文件…", "取消", 0, 100, parent)
                    dlg.setWindowTitle("下载并安装 " + info.tag)
                    dlg.setMinimumDuration(0)
                    dlg.setValue(0)
                    dlg.canceled.connect(cancelled.set)
                    dlg.show()
                    qt_dialog[0] = dlg
                except Exception:
                    self.notify("正在下载更新", "正在下载 " + info.tag)

            self._ui_post(_open_qt_dialog)

        def _close_progress():
            if use_tk and window is not None:
                try:
                    if window.winfo_exists():
                        window.destroy()
                except Exception:
                    pass
            else:
                dlg = qt_dialog[0]
                qt_dialog[0] = None
                if dlg is not None:
                    try:
                        dlg.close()
                    except Exception:
                        pass

        def progress(received, total):
            if cancelled.is_set() or self.stop_event.is_set():
                raise RuntimeError("下载已取消")
            pct = int(received * 100 / total) if total else 0
            text = "已下载 %.1f MB，完成后自动重启助手" % (received / 1048576)
            if use_tk:
                def render_tk():
                    if window is not None and window.winfo_exists():
                        label.config(text=text)
                        bar.config(value=(received * 100 / total if total else 0))
                self._ui_post(render_tk)
            else:
                def render_qt():
                    dlg = qt_dialog[0]
                    if dlg is not None:
                        try:
                            dlg.setLabelText(text)
                            dlg.setValue(pct)
                        except Exception:
                            pass
                self._ui_post(render_qt)

        def download():
            try:
                import requests
                from campus_update import download_installer, download_update
                from campus_update_install import (
                    _read_sidecar_sha256, launch_installer, launch_setup,
                )
                directory = data_directory() / "updates" / info.tag
                installed = _is_installed_app(Path(sys.executable))
                downloader = download_installer if installed else download_update
                with requests.Session() as session:
                    try:
                        staged = downloader(session, info, directory, progress)
                    except (OSError, ValueError, requests.RequestException):
                        if cancelled.is_set() or self.stop_event.is_set():
                            return
                        with direct_session() as fallback:
                            staged = downloader(fallback, info, directory, progress)
                if cancelled.is_set() or self.stop_event.is_set():
                    return
                expected_sha256 = _read_sidecar_sha256(Path(staged))
                if self._repair_busy.is_set() or self._lifeline_busy.is_set():
                    raise RuntimeError("网络恢复正在执行，请在恢复完成后再次安装更新")
                if not save_config(self.get_config()):
                    raise OSError("更新前保存配置失败")
                if installed:
                    launch_setup(staged, expected_sha256=expected_sha256)
                else:
                    launch_installer(staged, Path(sys.executable), info.tag, directory,
                                     expected_sha256=expected_sha256)
                self._ui_post(self.on_quit)
            except Exception as exc:
                if cancelled.is_set() or self.stop_event.is_set():
                    return
                message = str(exc)
                self.log.warning("[更新] 安装未完成：%s", message)
                ctrl = getattr(self, "_qt_controller", None)
                if ctrl is not None:
                    self._ui_post(lambda: ctrl._error("更新未完成", message))
                elif self.root is not None:
                    self._ui_post(lambda: messagebox.showerror("更新未完成", message))
                else:
                    self.notify("更新未完成", message)
            finally:
                self._ui_post(_close_progress)
                self._update_install_busy.clear()

        try:
            threading.Thread(target=download, daemon=True, name="campus-download").start()
        except Exception as exc:
            self._ui_post(_close_progress)
            self._update_install_busy.clear()
            self.log.warning("[更新] 下载线程启动失败：%s", type(exc).__name__)

    def _on_update_dismiss(self) -> None:
        """横幅“以后再说”：记下该版本，本次运行及以后启动都不再显示横幅。"""
        info = getattr(self, "_update_info", None)
        if info is not None:
            self._update_mark_dismissed(info.tag)
        self._hide_update_banner()

    def _hide_update_banner(self) -> None:
        """立即收起仪表盘横幅（按钮在 UI 线程调用，可直接碰 Tk）。"""
        refs = getattr(self, "_dash_ctk_widgets", None)
        if refs is None:
            return
        banner = refs.get("update_banner")
        if banner is not None:
            try:
                banner.pack_forget()
            except Exception:
                pass
        refs["update_banner_visible"] = False

    def _render_update_banner(self, refs) -> None:
        """按 1 秒渲染周期同步横幅显隐（只在状态变化时改布局）。"""
        banner = refs.get("update_banner")
        if banner is None:
            return
        show = self._update_banner_should_show()
        if show == refs.get("update_banner_visible"):
            return
        refs["update_banner_visible"] = show
        if show:
            info = self._update_info
            refs["update_banner_label"].configure(
                text="可更新至 %s（当前 v%s）"
                     % (info.tag, __version__))
            anchor = refs.get("gauges_frame")
            if anchor is not None:
                banner.pack(fill="x", padx=24 if refs.get("pages") else 0, pady=(0, 10), before=anchor)
            else:
                banner.pack(fill="x", pady=(0, 10))
        else:
            banner.pack_forget()

    def _update_status_text(self) -> str:
        """设置页“更新”区文案：当前版本与最新版本（只显示，不下载）。"""
        info = getattr(self, "_update_info", None)
        if info is None:
            if self._update_busy.is_set():
                latest = "最新版本：正在检查"
            elif self._update_last_reason:
                latest = "更新检查失败：%s（稍后自动重试）" % self._update_last_reason
            else:
                latest = "最新版本：尚未检查到（等待启动检查）"
        elif is_newer(info.tag, __version__):
            latest = "最新版本：%s（有更新可用）" % info.tag
        else:
            latest = "最新版本：%s（已是最新）" % info.tag
        return "当前版本：v%s · %s" % (__version__, latest)

    def on_check_update_now(self, icon=None, item=None):
        """设置页“立即检查更新”：跳过定时，马上查一次（开关关闭时也可用）。

        手动检查不绕过去重逻辑：同一版本已弹过气泡的不再重复弹，
        横幅是否显示仍按 ``update_dismissed_tag`` 决定。
        """
        self._update_next_check_at = (time.monotonic()
                                      + UPDATE_CHECK_INTERVAL_S)
        self._check_update_async()

    def _offline_detail(self) -> str:
        """达到失败阈值后的说明（按模式如实区分，不谎称"正在重连"）。"""
        mode = self._current_mode()
        failures = self.state["failures"]
        threshold = self._threshold()
        prefix = "公网探测连续失败（%d/%d）" % (failures, threshold)
        if mode is FailoverMode.AUTO:
            return (prefix + "：已交由故障切换调度器（单一副作用门），"
                    "是否需要动作由三轴快照决定")
        if mode is FailoverMode.LOCKED:
            return prefix + "：手动锁定模式不自动认证/切换（可手动重连）"
        return prefix + "：仅监测模式不自动认证（可在托盘菜单手动重连）"

    def _run_repair(self, force=False):
        """串行执行一次重连；重复请求合并（F01）。"""
        if self._repair_busy.is_set():
            self.log.info("已有一次重连在途，本次请求合并")
            return
        self._repair_busy.set()
        self._repair_override = bool(force)
        version = self._config_version
        op_id = self._new_op_id()
        try:
            if self._cancelled():
                self.log.info("已暂停/退出，跳过本次重连（%s）", op_id)
                return
            try:
                ok, detail, elapsed = self.repair_once()
            except Exception as exc:   # 预期外异常 → 可识别内部错误，不静默失效（F02）
                self._report_worker_error("重连任务异常", exc, op_id=op_id)
                return
            self._after_repair(ok, detail, elapsed, op_id=op_id,
                               config_version=version)
        finally:
            self._repair_override = False
            self._repair_busy.clear()
            self._repair_pending.clear()

    # ---------- 菜单动作 ----------
    def _status_text(self, item=None):
        extra = ""
        if self.state.get("port"):
            extra += " · 端口 %s" % self.state["port"]
        if self.state.get("last_ok"):
            extra += " · 上次重连 %s" % self.state["last_ok"]
        status = self.worker_status()
        if not status["alive"]:
            extra += " · %s" % status["label"]
        return "状态：%s · 模式：%s%s" % (MODE_TEXT.get(self.state["mode"], "?"),
                                       tray_mode_label(self._current_mode()), extra)

    def _pause_text(self, item=None):
        return "恢复监测" if self.config.get("paused") else "暂停监测"

    def on_reconnect(self, icon=None, item=None):
        """手动重连：投递到单网络工作线程；重复请求合并并提示“正在重连”。"""
        if self._repair_pending.is_set() or self._repair_busy.is_set():
            self.notify("正在重连", "已有一次重连在进行，请稍候…")
            return
        if self.config.get("paused"):
            self._request_manual_while_paused()
            return
        self._edge_opened_this_cycle = False   # 手动按钮可再次打开 Edge（F19）
        self._enqueue_repair(force=False)

    def _enqueue_repair(self, force=False) -> bool:
        if not self._ensure_worker():
            self.notify("无法启动", "网络工作线程启动失败")
            return False
        self._repair_pending.set()
        # 第三个元素 = 请求时的配置版本（P7.5-1：模式/配置变更后丢弃旧请求）。
        self._commands.put(("reconnect", bool(force), self.config_version()))
        return True

    def _request_manual_while_paused(self):
        """暂停中手动重连需单独确认（F10：默认暂停不启动新认证）。"""
        answer = self._ui_ask("监测已暂停",
                              "监测当前处于暂停状态。\n是否仍要执行一次手动重连？")
        if not answer:
            self.notify("已取消", "监测处于暂停状态，未发起重连")
            return
        self._enqueue_repair(force=True)

    def on_toggle_pause(self, icon=None, item=None):
        paused = not bool(self.config.get("paused"))
        self.update_config({"paused": paused})
        if not save_config(self.config):
            self.notify("保存失败", "暂停状态未能写入配置（已保留原文件）")
        bridge = getattr(self, "failover", None)
        if paused:
            self.set_state("paused", "监测已暂停")
            if bridge is not None:
                bridge.pause(time.monotonic())      # 状态机粘性 PAUSED：零动作
        else:
            self.set_state("boot", "监测恢复，正在检查网络")
            if bridge is not None:
                bridge.resume(time.monotonic())
        self.notify("监测已暂停" if paused else "监测已恢复",
                    "可在菜单或设置面板随时切换")
        if self.icon is not None:
            self.icon.update_menu()

    # ---------- 三模式与手动锁定（V0.3 P6，方案 §11 / §9）----------
    def _current_mode(self) -> FailoverMode:
        bridge = getattr(self, "failover", None)
        if bridge is not None:
            return bridge.mode
        return parse_mode(self.config.get("failover_mode"))

    def _current_lock(self) -> Optional[str]:
        bridge = getattr(self, "failover", None)
        if bridge is not None:
            return bridge.lock_target
        return parse_lock(self.config.get("failover_lock"))

    def _apply_failover_config(self, changes: dict) -> None:
        """保存并应用故障切换相关配置，同步桥接与托盘菜单。"""
        self.update_config(changes)
        if not save_config(self.config):
            self.notify("保存失败", "故障切换设置未能写入配置（已保留原文件）")
        self._sync_failover_from_config()
        if self.icon is not None:
            self.icon.update_menu()

    def _sync_failover_from_config(self) -> None:
        """把当前配置同步到桥接（模式/锁定/Clash/授权）并作废旧观测代次。

        P7.5-1：模式 / SSID / 锁定目标等变化后，必须作废在途的三轴采集结果，
        否则旧数据（采集于变更之前）会被当作当前依据喂给状态机。
        """
        cfg = self.get_config()
        # 作废旧代次（内部自增 + 配置版本已变更，双重保险）。
        self.invalidate_snapshot("故障切换配置已变更")
        bridge = getattr(self, "failover", None)
        if bridge is None:
            self.failover = self._build_failover_bridge()
            return
        exec_sig = self._executor_config_signature(cfg)
        if exec_sig != getattr(self, "_failover_executor_cfg", None):
            invalidate = getattr(bridge, "invalidate_executor", None)
            if callable(invalidate):
                invalidate()
            self._failover_executor_cfg = exec_sig
        bridge.set_mode(cfg.get("failover_mode", "MONITOR"))
        bridge.set_lock_target(cfg.get("failover_lock"))
        bridge.set_clash_keep(bool(cfg.get("clash_keep", True)))
        bridge.set_authorized(bool(cfg.get("auto_switch_authorized", False))
                              and not bool(cfg.get("lifeline_enabled", False)))
        bridge.set_remote_guard(getattr(self, "remote", None),
                                bool(cfg.get("remote_defer_failback", True)))

    def apply_mode(self, mode) -> FailoverMode:
        """设置运行模式（纯逻辑；菜单、设置面板与测试共用）。"""
        resolved = parse_mode(mode)
        self._apply_failover_config({"failover_mode": resolved.value})
        self.notify("运行模式：%s" % tray_mode_label(resolved),
                    _MODE_HINT.get(resolved, ""))
        return resolved

    def on_set_mode(self, mode):
        """菜单选择模式：切到「智能自动」且未授权时，先征求**显式授权**。"""
        resolved = parse_mode(mode)
        if resolved is FailoverMode.AUTO \
                and not self.config.get("auto_switch_authorized"):
            answer = self._ui_ask(
                "智能自动授权",
                "「智能自动」允许程序在有线故障时自动切换网络出口"
                "（真实修改路由 / Metric，受控、前台上人）。\n\n"
                "是否授权启用？\n（默认「仅监测」不改动任何路由，可随时切回）")
            if answer is not True:
                self.notify("未授权", "仍保持当前模式（未启用智能自动）")
                if self.icon is not None:
                    self.icon.update_menu()
                return
            self.update_config({"auto_switch_authorized": True})
            if not save_config(self.config):
                self.notify("保存失败", "授权未能写入配置（已保留原文件）")
        self.apply_mode(resolved)

    def apply_lock(self, target) -> Optional[str]:
        """设置手动锁定的优先路径（``ethernet`` / ``wifi`` / ``None``）。"""
        resolved = parse_lock(target)
        self._apply_failover_config({"failover_lock": resolved})
        self.notify("锁定目标：%s"
                    % (PATH_LABEL.get(resolved, resolved) if resolved else "未锁定"),
                    "手动锁定不自动禁用另一张网卡")
        return resolved

    def apply_clash_keep(self, flag: bool) -> bool:
        """设置「网络切换期间保持 Clash 原样」（方案 §9，默认开启）。"""
        value = bool(flag)
        self._apply_failover_config({"clash_keep": value})
        self.notify("网络切换期间%s Clash"
                    % ("保持原样" if value else "允许联动"), "")
        return value

    def on_toggle_clash_keep(self, icon=None, item=None):
        self.apply_clash_keep(not bool(self.config.get("clash_keep", True)))

    def _failover_text(self, item=None):
        """菜单中的故障切换状态摘要（只读）。"""
        status = getattr(self, "failover_status", None)
        if status is None:
            return "故障切换：%s（等待首次观测）" % tray_mode_label(self._current_mode())
        primary = PATH_LABEL.get(status.primary, "无可用路径") if status.primary else "无可用路径"
        return "故障切换：%s · 主 %s · 有线 %s · Wi-Fi %s" % (
            status.mode_label, primary, status.ethernet_status, status.wifi_status)

    def on_toggle_proxy(self, icon=None, item=None):
        new_value = self.config.get("clash_auto_proxy") is not True
        self._apply_consent(new_value, save=True)
        self.notify("Clash 联动已%s" % ("开启" if new_value else "关闭"),
                    "重连成功后%s自动开启系统代理" % ("会" if new_value else "不会"))
        if self.icon is not None:
            self.icon.update_menu()

    def on_toggle_fallback(self, icon=None, item=None):
        new_value = not bool(self.config.get("browser_fallback"))
        self.update_config({"browser_fallback": new_value})
        if not save_config(self.config):
            self.notify("保存失败", "Edge 兜底设置未能写入配置（已保留原文件）")
        self.notify("Edge 兜底已%s" % ("开启" if new_value else "关闭"), "")
        if self.icon is not None:
            self.icon.update_menu()

    def on_toggle_autostart(self, icon=None, item=None):
        target = not get_autostart()
        if target:
            foreign = autostart_foreign_command()
            if foreign:
                # 外部旧路径：先确认再接管，不静默覆盖（F21）
                answer = self._ui_ask(
                    "开机自启",
                    "检测到已存在的自启项指向其他位置：\n%s\n\n是否改为当前安装路径？" % foreign)
                if answer is not True:
                    self.notify("开机自启未更改", "已保留原有自启项")
                    if self.icon is not None:
                        self.icon.update_menu()
                    return
        if set_autostart(target):
            self._autostart_enabled = target
            if getattr(sys, "frozen", False):
                try:
                    guard = (register_task(executable=Path(sys.executable), frozen=True)
                             if target else unregister_task())
                    self._guard_status = guard.detail
                    if not guard.ok:
                        self.log.warning("独立任务计划守护状态未更新：%s", guard.detail)
                except Exception as exc:
                    self.log.warning("独立任务计划守护状态更新失败：%s", type(exc).__name__)
            self.notify("开机自启已%s" % ("开启" if target else "关闭"),
                        "登录 Windows 后自动启动托盘助手" if target else "不再自动启动")
        else:
            self.notify("设置失败", "无法写入开机自启注册表项")
        if self.icon is not None:
            self.icon.update_menu()

    def on_update_credentials(self, icon=None, item=None):
        """更新账号 / 密码（F11：失败保持应用可见，不崩溃）。"""
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            self._ui_post(controller.open_credentials)
            return
        if self.root is None:
            return
        self._ui_post(self._open_credentials_dialog)

    def on_clear_credentials(self, icon=None, item=None):
        """清除凭据（F11）。"""
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            self._ui_post(controller.clear_credentials)
            return
        if self.root is None:
            return
        self._ui_post(self._clear_credentials_dialog)

    def on_open_log(self, icon=None, item=None):
        log_file = LOG_DIR / "campus_reconnect.log"
        if log_file.exists():
            try:
                os.startfile(str(log_file))
            except OSError:
                pass

    def on_settings(self, icon=None, item=None):
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            self._ui_post(lambda: controller.show_page("settings"))
        elif self.root is not None:
            self._ui_post(self._open_settings)

    def on_quit(self, icon=None, item=None):
        self.log.info("用户退出托盘助手")
        self._write_external_heartbeat(active=False, force=True)
        controller = getattr(self, "_lifeline", None)
        if controller is not None:
            try:
                controller.cancel_pending()
            except Exception:
                self.log.warning("取消重启倒计时失败，请使用 shutdown /a 检查")
        self.stop_event.set()
        self._cancel.set()
        try:
            self._commands.put_nowait(("quit", None))
        except Exception:
            pass
        self._cancel_startup_timer()
        if self._ui_pump_id is not None and self.root is not None:
            try:
                self.root.after_cancel(self._ui_pump_id)
            except Exception:
                pass
            self._ui_pump_id = None
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:
                pass
        if self.root is not None:
            try:
                self.root.after(0, self.root.destroy)
            except Exception:
                pass
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            # 经界面队列在 Qt 线程退出事件循环；关窗本身只驻留托盘。
            self._ui_actions.put(controller.quit_app)
        self._join_worker(3.0)

    def _join_worker(self, timeout: float) -> None:
        thread = self._worker
        if thread is None or thread is threading.current_thread():
            return
        thread.join(timeout)
        if thread.is_alive():
            self.log.warning("网络工作线程在 %.1f 秒内未退出（可能在等待网络超时）", timeout)

    def _mode_action(self, mode):
        """返回符合 pystray 签名 ``(icon, item)`` 的模式切换动作。"""
        def action(icon, item):
            self.on_set_mode(mode)
        return action

    def _mode_checked(self, mode):
        """返回符合 pystray 签名 ``(item)`` 的模式单选勾选判定。"""
        def checked(item):
            return self._current_mode() is mode
        return checked

    def build_menu(self):
        mode_menu = pystray.Menu(*[
            pystray.MenuItem(
                tray_mode_label(mode),
                self._mode_action(mode),
                checked=self._mode_checked(mode),
                radio=True)
            for mode in MODE_ORDER])
        lock_menu = pystray.Menu(
            pystray.MenuItem(
                "以太网优先", lambda icon, item: self.apply_lock("ethernet"),
                checked=lambda item: self._current_lock() == "ethernet",
                radio=True),
            pystray.MenuItem(
                "Wi-Fi 优先", lambda icon, item: self.apply_lock("wifi"),
                checked=lambda item: self._current_lock() == "wifi",
                radio=True),
            pystray.MenuItem(
                "不锁定", lambda icon, item: self.apply_lock(None),
                checked=lambda item: self._current_lock() is None,
                radio=True),
        )
        return pystray.Menu(
            pystray.MenuItem(self._status_text, None, enabled=False),
            pystray.MenuItem(self._link_text, None, enabled=False),
            pystray.MenuItem(self._failover_text, None, enabled=False),
            pystray.MenuItem(self._internet_text, None, enabled=False),
            pystray.MenuItem(self._uu_text, None, enabled=False),
            pystray.MenuItem(self._remote_text, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开主界面", self.on_dashboard, default=True),
            pystray.MenuItem("立即检测", self.on_detect_now),
            pystray.MenuItem("立即验证以太网",
                             lambda icon, item: self.on_verify_now("ethernet")),
            pystray.MenuItem("立即验证 SNNU Wi-Fi",
                             lambda icon, item: self.on_verify_now("wifi")),
            pystray.MenuItem("打开校园网登录页", self.on_open_portal),
            pystray.MenuItem("重启 UU Remote（手动）", self.on_restart_uu_remote),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("运行模式", mode_menu),
            pystray.MenuItem("手动锁定目标", lock_menu),
            pystray.MenuItem("网络切换期间保持 Clash 原样", self.on_toggle_clash_keep,
                             checked=lambda item: bool(self.config.get("clash_keep", True))),
            pystray.MenuItem("远控探测（远程保障）", self.on_toggle_remote_guard,
                             checked=lambda item: bool(self.config.get("remote_guard", True))),
            pystray.MenuItem("远程会话中推迟切回", self.on_toggle_defer_failback,
                             checked=lambda item: bool(
                                 self.config.get("remote_defer_failback", True))),
            pystray.MenuItem("连上后唤起 UU 远程后台", self.on_toggle_remote_restart,
                             checked=lambda item: bool(
                                 self.config.get("remote_restart_enabled", True))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("立即重连", self.on_reconnect),
            pystray.MenuItem(self._pause_text, self.on_toggle_pause),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("开机自启", self.on_toggle_autostart,
                             checked=lambda item: get_autostart()),
            pystray.MenuItem("重连后自动开启系统代理", self.on_toggle_proxy,
                             checked=lambda item: self.config.get("clash_auto_proxy") is True),
            pystray.MenuItem("失败时 Edge 兜底", self.on_toggle_fallback,
                             checked=lambda item: bool(self.config.get("browser_fallback"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("设置面板", self.on_settings),
            pystray.MenuItem("高级网络诊断", lambda icon, item: self._ui_post(self._open_proxy_compat)),
            pystray.MenuItem("更新账号/密码", self.on_update_credentials),
            pystray.MenuItem("清除凭据", self.on_clear_credentials),
            pystray.MenuItem("重启监测", self.restart_monitor),
            pystray.MenuItem("打开日志", self.on_open_log),
            pystray.MenuItem("退出", self.on_quit),
        )

    # ---------- 凭据面板（F11）----------
    def _open_credentials_dialog(self):
        loaded = load_credentials()
        if loaded.error_code == E_CRED_BACKEND:
            messagebox.showerror("凭据库不可用", loaded.detail)
            return
        initial_user = loaded.username if loaded.ok else ""
        creds = prompt_credentials_dialog(self.root, initial_user=initial_user)
        if not creds:
            return
        result = save_credentials(*creds)
        if result.ok:
            self.notify("凭据已更新", "新的账号密码已保存到 Windows 凭据管理器")
        else:
            messagebox.showerror("凭据保存失败", result.detail)

    def _clear_credentials_dialog(self):
        if not messagebox.askyesno("清除凭据", "确定要删除本程序保存的校园网账号密码吗？"):
            return
        result = clear_credentials()
        if result.ok:
            self.notify("凭据已清除", "如需继续使用，请重新设置账号密码")
        else:
            messagebox.showerror("清除失败", result.detail)

    # ---------- 设置面板 ----------
    def _open_proxy_compat(self):
        controller = getattr(self, "_qt_controller", None)
        if controller is not None:
            controller.open_proxy()
            return
        from campus_proxy_ui import open_dialog
        open_dialog(self)

    def _build_wifi_priority_page(self, panel):
        from tkinter import Listbox, MULTIPLE, SINGLE, END, messagebox
        from tkinter import ttk
        from campus_saved_wifi import saved_wifi

        ttk.Label(panel, text="使用顺序   有线 → SNNU → 下列备用网络").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(panel, text="加入的 Wi-Fi 可自动连接，包括可能消耗流量的手机热点。").grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))
        ttk.Label(panel, text="Windows 已保存的 Wi-Fi").grid(row=2, column=0, sticky="w")
        ttk.Label(panel, text="备用顺序（拖动调整）").grid(row=2, column=1, sticky="w")
        saved = Listbox(panel, height=8, selectmode=MULTIPLE, exportselection=False)
        priority = Listbox(panel, height=8, selectmode=SINGLE, exportselection=False)
        saved.grid(row=3, column=0, sticky="ew", padx=(0, 8))
        priority.grid(row=3, column=1, sticky="ew")
        cfg_now = self.get_config()
        order = list(cfg_now.get("backup_wifi_profiles", []))
        disabled = set(cfg_now.get("backup_wifi_disabled", []))

        def redraw(selected=None):
            priority.delete(0, END)
            for name in order:
                priority.insert(END, ("已停用  " if name in disabled else "") + name)
            if selected is not None and 0 <= selected < len(order):
                priority.selection_set(selected)

        redraw()
        status = ttk.Label(panel, text="")
        status.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))

        def refresh():
            def read():
                profiles = saved_wifi(engine._run_console)

                def apply():
                    if not panel.winfo_exists():
                        return
                    saved.delete(0, END)
                    if profiles is None:
                        status.configure(text="暂时无法读取 Windows 保存的 Wi-Fi")
                        return
                    cfg = self.get_config()
                    campus = (cfg.get("profile") or cfg.get("ssid") or "SNNU").strip()
                    for name in profiles:
                        if name != campus:
                            saved.insert(END, name)
                    status.configure(text="新网络请先在 Windows 连接一次，再刷新。")

                self._ui_post(apply)

            threading.Thread(target=read, daemon=True, name="campus-wifi-profiles").start()

        def add():
            for index in saved.curselection():
                name = saved.get(index)
                if name not in order:
                    order.append(name)
            redraw()

        drag = [None]

        def begin(event):
            drag[0] = priority.nearest(event.y) if priority.size() else None

        def move(event):
            old = drag[0]
            if old is None:
                return
            new = priority.nearest(event.y)
            if new != old:
                order.insert(new, order.pop(old))
                redraw(new)
                drag[0] = new

        def remove():
            for index in reversed(priority.curselection()):
                disabled.discard(order.pop(index))
            redraw()

        def toggle():
            if priority.curselection():
                index = priority.curselection()[0]
                name = order[index]
                if name in disabled:
                    disabled.remove(name)
                else:
                    disabled.add(name)
                redraw(index)

        def test():
            if not priority.curselection():
                return
            name = order[priority.curselection()[0]]
            if messagebox.askyesno("测试备用 Wi-Fi",
                                   "测试会短暂切换无线连接并尝试还原。远控可能中断。继续？",
                                   parent=panel):
                self._commands.put(("test_saved_wifi", name))
                status.configure(text="测试结果将通过通知显示。")

        def save():
            cfg = self.get_config()
            changes = {"backup_wifi_profiles": list(order),
                       "backup_wifi_disabled": [name for name in order if name in disabled]}
            if not save_config(dict(cfg, **changes)):
                messagebox.showerror("保存失败", "备用网络配置未写入。", parent=panel)
                return
            self.update_config(changes)
            status.configure(text="备用网络顺序已保存。")

        priority.bind("<Button-1>", begin, add="+")
        priority.bind("<B1-Motion>", move)
        buttons = ttk.Frame(panel)
        buttons.grid(row=4, column=0, columnspan=2, sticky="w", pady=(8, 0))
        for text, command in (("刷新", refresh), ("加入备用", add), ("移除", remove),
                              ("启用或停用", toggle), ("立即测试", test), ("保存顺序", save)):
            ttk.Button(buttons, text=text, command=command).pack(side="left", padx=(0, 4))
        refresh()

    def _open_settings(self):
        """设置面板：Notebook 五页（基本 / 网络 / 恢复 / UU Remote / 诊断，方案 §5.5）。

        面板**只读写配置**，不发起任何网络操作；网络动作一律经后台线程入口
        （:meth:`on_detect_now` / :meth:`on_verify_now` / :meth:`on_reconnect` /
        :meth:`on_restart_uu_remote`）。保存时**只提交用户实际变更的项**（F12/T24）。
        """
        if self.settings_win is not None:
            try:
                if self.settings_win.winfo_exists():
                    self.settings_win.lift()
                    self.settings_win.focus_force()
                    return
            except tk.TclError:
                pass
        win = tk.Toplevel(self.root)
        self.settings_win = win
        win.title("校园网自动重连助手 · 设置")
        from campus_desktop_ui import bind_theme, configure_theme, tokens
        configure_theme(self.root)
        win.configure(background=tokens()["BG"])
        bind_theme(win, "tk_window")
        win.resizable(True, True)
        outer = ttk.Frame(win, padding=10)
        outer.grid(sticky="nsew")
        notebook = ttk.Notebook(outer)
        notebook.grid(sticky="nsew")

        pad = {"padx": 4, "pady": 3}

        def page(title):
            frame = ttk.Frame(notebook, padding=12)
            notebook.add(frame, text=title)
            return frame

        # ---- 变量：取值与保存逻辑一一对应，默认取当前配置 ----
        v_auto = tk.BooleanVar(value=get_autostart())
        v_fallback = tk.BooleanVar(value=bool(self.config.get("browser_fallback")))
        consent_value = self.config.get("clash_auto_proxy")
        if consent_value not in CONSENT_VALUE_TO_LABEL:
            consent_value = None
        v_consent = tk.StringVar(value=CONSENT_VALUE_TO_LABEL[consent_value])
        v_endpoint = tk.StringVar(value=self.config.get("proxy_endpoint") or "")
        # V0.3 P6：三模式 / 手动锁定 / Clash 保持原样（方案 §11 / §9）。
        v_fmode = tk.StringVar(value=tray_mode_label(self._current_mode()))
        lock_label = PATH_LABEL.get(self._current_lock(), "不锁定")
        v_flock = tk.StringVar(value=lock_label)
        v_clash_keep = tk.BooleanVar(value=bool(self.config.get("clash_keep", True)))
        # V0.3 P7：远程保障（远控探测 / 敏感期推迟切回）。
        v_remote = tk.BooleanVar(value=bool(self.config.get("remote_guard", True)))
        v_defer = tk.BooleanVar(
            value=bool(self.config.get("remote_defer_failback", True)))
        # V0.4-3 / V0.5-3：确认真正连通后清退重启 UU 远程（默认关闭）。
        v_restart = tk.BooleanVar(
            value=bool(self.config.get("remote_restart_enabled", True)))
        v_restart_cd = tk.IntVar(
            value=self._int_or(self.config.get("remote_restart_cooldown"), 300))
        # V0.3 P7.5-1A：三轴观测参数（阶段 A 起回退值统一取 DEFAULT_CONFIG）。
        v_snap_age = tk.IntVar(value=self._int_or(
            self.config.get("snapshot_max_age"), DEFAULT_CONFIG["snapshot_max_age"]))
        v_snap_timeout = tk.IntVar(value=self._int_or(
            self.config.get("snapshot_timeout"), DEFAULT_CONFIG["snapshot_timeout"]))
        v_snap_interval = tk.IntVar(value=self._int_or(
            self.config.get("snapshot_interval"), DEFAULT_CONFIG["snapshot_interval"]))
        v_ssid = tk.StringVar(value=self.config.get("ssid") or "SNNU")
        yys_value = self.config.get("yys", "mobile")
        if yys_value not in YYS_VALUE_TO_LABEL:
            yys_value = "mobile"
        v_yys = tk.StringVar(value=YYS_VALUE_TO_LABEL[yys_value])
        v_interval = tk.IntVar(value=self._int_or(self.config.get("interval"), 15))
        v_thr = tk.IntVar(value=self._int_or(self.config.get("threshold"), 3))
        v_cd = tk.IntVar(value=self._int_or(self.config.get("cooldown"), 180))
        # V0.6.2：自动更新提醒开关（默认开启；只提醒，不下载、不安装）。
        v_update = tk.BooleanVar(
            value=bool(self.config.get("update_check_enabled", True)))

        # ---- 页 1：基本 ----
        basic = page("基本")
        ttk.Checkbutton(basic, text="开机自启（登录 Windows 后自动启动）",
                        variable=v_auto).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(basic, text="重连成功后系统代理").grid(row=1, column=0, sticky="e", **pad)
        ttk.Combobox(basic, textvariable=v_consent, width=16, state="readonly",
                     values=CONSENT_LABELS).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(basic, text="代理端点 host:port").grid(row=2, column=0, sticky="e", **pad)
        ttk.Entry(basic, textvariable=v_endpoint, width=20).grid(
            row=2, column=1, sticky="w", **pad)
        ttk.Checkbutton(basic, text="重连失败时自动打开 Edge 兜底",
                        variable=v_fallback).grid(row=3, column=0, columnspan=2, sticky="w")
        ttk.Separator(basic, orient="horizontal").grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Label(basic, text="Wi-Fi 名称").grid(row=5, column=0, sticky="e", **pad)
        ttk.Entry(basic, textvariable=v_ssid, width=20).grid(row=5, column=1, sticky="w", **pad)
        ttk.Label(basic, text="运营商").grid(row=6, column=0, sticky="e", **pad)
        ttk.Combobox(basic, textvariable=v_yys, width=15, state="readonly",
                     values=YYS_LABELS).grid(row=6, column=1, sticky="w", **pad)
        ttk.Label(basic, text="检测间隔（秒）").grid(row=7, column=0, sticky="e", **pad)
        ttk.Spinbox(basic, from_=5, to=120, textvariable=v_interval, width=18).grid(
            row=7, column=1, sticky="w", **pad)
        ttk.Label(basic, text="连续失败阈值").grid(row=8, column=0, sticky="e", **pad)
        ttk.Spinbox(basic, from_=1, to=10, textvariable=v_thr, width=18).grid(
            row=8, column=1, sticky="w", **pad)
        ttk.Label(basic, text="重连冷却（秒）").grid(row=9, column=0, sticky="e", **pad)
        ttk.Spinbox(basic, from_=60, to=3600, textvariable=v_cd, width=18).grid(
            row=9, column=1, sticky="w", **pad)

        # ---- 页 2：网络 ----
        net = page("网络")
        ttk.Label(net, text="双网络故障切换（V0.3 / V0.5）",
                  font=("Microsoft YaHei", 10, "bold")).grid(
                      row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(net, text="运行模式").grid(row=1, column=0, sticky="e", **pad)
        ttk.Combobox(net, textvariable=v_fmode, width=15, state="readonly",
                     values=[tray_mode_label(m) for m in MODE_ORDER]).grid(
                         row=1, column=1, sticky="w", **pad)
        ttk.Label(net, text="锁定目标").grid(row=2, column=0, sticky="e", **pad)
        ttk.Combobox(net, textvariable=v_flock, width=15, state="readonly",
                     values=["不锁定", PATH_LABEL["ethernet"],
                             PATH_LABEL["wifi"]]).grid(
                         row=2, column=1, sticky="w", **pad)
        ttk.Checkbutton(net, text="网络切换期间保持 Clash 原样（默认）",
                        variable=v_clash_keep).grid(
                            row=3, column=0, columnspan=2, sticky="w")
        ttk.Separator(net, orient="horizontal").grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Label(net, text="三轴观测（P7.5-1A）",
                  font=("Microsoft YaHei", 10, "bold")).grid(
                      row=5, column=0, columnspan=2, sticky="w")
        ttk.Label(net, text="快照有效期（秒）").grid(row=6, column=0, sticky="e", **pad)
        ttk.Spinbox(net, from_=2, to=60, textvariable=v_snap_age, width=18).grid(
            row=6, column=1, sticky="w", **pad)
        ttk.Label(net, text="采集超时（秒）").grid(row=7, column=0, sticky="e", **pad)
        ttk.Spinbox(net, from_=3, to=60, textvariable=v_snap_timeout, width=18).grid(
            row=7, column=1, sticky="w", **pad)
        ttk.Label(net, text="采集最小间隔（秒）").grid(row=8, column=0, sticky="e", **pad)
        ttk.Spinbox(net, from_=1, to=60, textvariable=v_snap_interval, width=18).grid(
            row=8, column=1, sticky="w", **pad)
        proxy_recovery = tk.BooleanVar(value=bool(self.get_config().get("allow_manual_proxy_recovery")))

        def save_proxy_recovery():
            change = {"allow_manual_proxy_recovery": proxy_recovery.get()}
            if save_config(dict(self.get_config(), **change)):
                self.update_config(change)
            else:
                proxy_recovery.set(bool(self.get_config().get("allow_manual_proxy_recovery")))

        ttk.Checkbutton(net, text="确认故障后允许临时关闭 Windows 系统代理",
                        variable=proxy_recovery, command=save_proxy_recovery).grid(
            row=10, column=0, columnspan=2, sticky="w")
        ttk.Button(net, text="校园网代理兼容检查与修复…",
                   command=self._open_proxy_compat).grid(row=9, column=0, columnspan=2, sticky="w", pady=10)

        self._build_wifi_priority_page(page("网络优先级"))

        # ---- 页 3：恢复 ----
        recover = page("恢复")
        v_lifeline = tk.BooleanVar(value=bool(self.config.get("lifeline_enabled", False)))
        v_reboot = tk.BooleanVar(value=bool(self.config.get("lifeline_reboot_enabled", False)))
        v_session_reset = tk.BooleanVar(value=bool(self.config.get("standby_session_reset_enabled", True)))
        def save_lifeline():
            if v_reboot.get() and not self.get_config().get("lifeline_reboot_enabled", False):
                if not messagebox.askyesno("启用强制重启恢复", "连续故障15分钟后，电脑将在60秒倒计时后强制重启。\n未保存文件可能丢失，每6小时最多一次。是否启用？", parent=win):
                    v_reboot.set(False)
                    return
            changes = {
                "lifeline_enabled": bool(v_lifeline.get()),
                "lifeline_reboot_enabled": bool(v_reboot.get()),
                "standby_session_reset_enabled": bool(v_session_reset.get()),
            }
            candidate = self.get_config()
            candidate.update(changes)
            if save_config(candidate):
                self.update_config(changes)
                self._lifeline_next = 0.0
                self._sync_failover_from_config()
            else:
                messagebox.showerror("保存失败", "三层恢复设置未保存", parent=win)
        ttk.Checkbutton(recover, text="启用三层恢复（UU唤起、代理恢复、电脑重启）",
                        variable=v_lifeline, command=save_lifeline).grid(row=8, column=0, sticky="w", pady=8)
        ttk.Checkbutton(recover, text="允许锁屏时在故障持续15分钟后重启电脑",
                        variable=v_reboot, command=save_lifeline).grid(row=9, column=0, sticky="w")
        ttk.Button(recover, text="本机设置重启后自动登录与锁屏…",
                   command=self._configure_boot_recovery).grid(row=10, column=0, sticky="w", pady=8)
        ttk.Label(recover, text="自动登录需本地输入Windows账户密码。启用后先做一次受控重启验收。",
                  wraplength=560).grid(row=11, column=0, sticky="w")
        ttk.Checkbutton(recover, text="允许核验异常旧会话后无注销重认证",
                        variable=v_session_reset, command=save_lifeline).grid(
                            row=12, column=0, sticky="w", pady=8)
        ttk.Label(recover, text="仅当本账号已认证但公网仍异常，且两轮 Wi-Fi 绑定多目标探测均确认失败时，核对本机账号、IP 和 MAC。多设备时仅唯一匹配本机才处理，每 6 小时最多一次。",
                  wraplength=560).grid(row=13, column=0, sticky="w")
        ttk.Label(recover, text="远程保障与切回策略",
                  font=("Microsoft YaHei", 10, "bold")).grid(
                      row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Checkbutton(recover, text="远控探测（远程保障，只读）",
                        variable=v_remote).grid(row=1, column=0, sticky="w")
        ttk.Checkbutton(recover, text="远程会话进行中推迟自动切回",
                        variable=v_defer).grid(row=2, column=0, sticky="w")
        ttk.Separator(recover, orient="horizontal").grid(
            row=3, column=0, sticky="ew", pady=6)
        failover_status = getattr(self, "failover_status", None)
        failover_text = ("\n".join(failover_status.lines()) if failover_status
                         is not None else "故障切换：等待首次观测（模式 %s）"
                         % tray_mode_label(self._current_mode()))
        ttk.Label(recover, text=failover_text, justify="left").grid(
            row=4, column=0, sticky="w")

        # ---- 页 4：UU Remote ----
        uu = page("UU Remote")
        ttk.Label(uu, text="网易 GameViewer（UU 远程）自动恢复",
                  font=("Microsoft YaHei", 10, "bold")).grid(
                      row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Checkbutton(
            uu, text="网络恢复且接口受限验证通过后，尝试无清退唤起 UU 远程（默认关闭）",
            variable=v_restart).grid(row=1, column=0, columnspan=2, sticky="w")
        ttk.Label(uu, text="两次唤起最小间隔（秒）").grid(
            row=2, column=0, sticky="e", **pad)
        ttk.Spinbox(uu, from_=60, to=3600, textvariable=v_restart_cd, width=18).grid(
            row=2, column=1, sticky="w", **pad)
        ttk.Label(uu, foreground="#8b949e", justify="left",
                  text=("只处理当前用户的 GameViewer / GameViewerLauncher 用户态进程；\n"
                        "不动 GameViewerService，也不重启 Windows 服务。\n"
                        "真机首次清退仍会再次当面确认。")).grid(
                            row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Button(uu, text="重启 UU Remote（手动）",
                   command=self.on_restart_uu_remote).grid(
                       row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))

        # ---- 页 5：诊断 ----
        diag = page("诊断")
        status = self.worker_status()
        ttk.Label(diag, text="运行状态", font=("Microsoft YaHei", 10, "bold")).grid(
            row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(diag, text=self._status_text()).grid(
            row=1, column=0, columnspan=2, sticky="w")
        ttk.Label(diag, text="监测：%s" % status["label"]).grid(
            row=2, column=0, columnspan=2, sticky="w")
        ttk.Label(diag, text="上次重连成功：%s" % (self.state.get("last_ok") or "—")).grid(
            row=3, column=0, columnspan=2, sticky="w")
        ttk.Label(diag, text="\n".join(self.ui_state_lines()), justify="left",
                  foreground="#8b949e", wraplength=520).grid(
                      row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        # V0.5-6：最近一次故障事件的可复盘时间线（断网时刻 / 恢复时刻 / 耗时）。
        ttk.Label(diag, text="\n".join(self.timeline_report_lines()), justify="left",
                  foreground="#8b949e", wraplength=520).grid(
                      row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(diag, text="立即检测", command=self.on_detect_now).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(diag, text="立即验证以太网",
                   command=lambda: self.on_verify_now("ethernet")).grid(
                       row=7, column=0, columnspan=2, sticky="w")
        ttk.Button(diag, text="立即验证 SNNU Wi-Fi",
                   command=lambda: self.on_verify_now("wifi")).grid(
                       row=8, column=0, columnspan=2, sticky="w")
        ttk.Button(diag, text="打开日志", command=self.on_open_log).grid(
            row=9, column=0, columnspan=2, sticky="w")
        # V0.6.2：软件更新（只显示版本，不下载、不安装）。
        ttk.Separator(diag, orient="horizontal").grid(
            row=10, column=0, columnspan=2, sticky="ew", pady=6)
        ttk.Label(diag, text="软件更新", font=("Microsoft YaHei", 10, "bold")).grid(
            row=11, column=0, columnspan=2, sticky="w")
        ttk.Checkbutton(
            diag, text="自动检查更新（启动 15 秒后检查，失败 5 分钟重试）",
            variable=v_update).grid(row=12, column=0, columnspan=2, sticky="w")
        ttk.Label(diag, text=self._update_status_text(), justify="left",
                  foreground="#8b949e", wraplength=520).grid(
                      row=13, column=0, columnspan=2, sticky="w")
        ttk.Button(diag, text="立即检查更新",
                   command=self.on_check_update_now).grid(
                       row=14, column=0, columnspan=2, sticky="w")

        # 面板打开时的原始值：保存时**只提交用户实际变更的项**（F12/T24）。
        initial = {
            "ssid": self.config.get("ssid") or "SNNU",
            "yys": YYS_VALUE_TO_LABEL[yys_value],
            "interval": self._int_or(self.config.get("interval"), 15),
            "threshold": self._int_or(self.config.get("threshold"), 3),
            "cooldown": self._int_or(self.config.get("cooldown"), 180),
            "browser_fallback": bool(self.config.get("browser_fallback")),
            "consent": CONSENT_VALUE_TO_LABEL[consent_value],
            "endpoint": self.config.get("proxy_endpoint") or "",
            "autostart": bool(get_autostart()),
            "failover_mode": tray_mode_label(self._current_mode()),
            "failover_lock": lock_label,
            "clash_keep": bool(self.config.get("clash_keep", True)),
            "remote_guard": bool(self.config.get("remote_guard", True)),
            "remote_defer_failback": bool(
                self.config.get("remote_defer_failback", True)),
            "remote_restart_enabled": bool(
                self.config.get("remote_restart_enabled", True)),
            "remote_restart_cooldown": self._int_or(
                self.config.get("remote_restart_cooldown"), 300),
            "snapshot_max_age": self._int_or(
                self.config.get("snapshot_max_age"), DEFAULT_CONFIG["snapshot_max_age"]),
            "snapshot_timeout": self._int_or(
                self.config.get("snapshot_timeout"), DEFAULT_CONFIG["snapshot_timeout"]),
            "snapshot_interval": self._int_or(
                self.config.get("snapshot_interval"), DEFAULT_CONFIG["snapshot_interval"]),
            "update_check_enabled": bool(
                self.config.get("update_check_enabled", True)),
        }

        def on_save():
            try:
                interval = max(5, int(v_interval.get()))
                threshold = max(1, int(v_thr.get()))
                cooldown = max(60, int(v_cd.get()))
                restart_cd = max(60, int(v_restart_cd.get()))
                snap_age = max(2, int(v_snap_age.get()))
                snap_timeout = max(3, int(v_snap_timeout.get()))
                snap_interval = max(1, int(v_snap_interval.get()))
            except (tk.TclError, ValueError):
                messagebox.showwarning("输入无效", "间隔/阈值/冷却/观测参数必须是数字")
                return
            changes = {}
            ssid = v_ssid.get().strip() or "SNNU"
            if ssid != initial["ssid"]:
                changes["ssid"] = ssid
            yys_label = v_yys.get()
            if yys_label != initial["yys"]:
                changes["yys"] = YYS_LABEL_TO_VALUE.get(yys_label, "mobile")
            if interval != initial["interval"]:
                changes["interval"] = interval
            if threshold != initial["threshold"]:
                changes["threshold"] = threshold
            if cooldown != initial["cooldown"]:
                changes["cooldown"] = cooldown
            if bool(v_fallback.get()) != initial["browser_fallback"]:
                changes["browser_fallback"] = bool(v_fallback.get())
            if v_consent.get() != initial["consent"]:
                changes["clash_auto_proxy"] = CONSENT_LABEL_TO_VALUE.get(v_consent.get())
            endpoint = v_endpoint.get().strip()
            if endpoint != initial["endpoint"]:
                changes["proxy_endpoint"] = endpoint or None
            # V0.3 P6：三模式 / 锁定 / Clash（切到智能自动需显式授权）。
            fmode_label = v_fmode.get()
            if fmode_label != initial["failover_mode"]:
                mode = next((m for m in MODE_ORDER if tray_mode_label(m) == fmode_label),
                            FailoverMode.MONITOR)
                if mode is FailoverMode.AUTO \
                        and not self.config.get("auto_switch_authorized"):
                    if not messagebox.askyesno(
                            "智能自动授权",
                            "「智能自动」将允许自动切换网络出口"
                            "（真实修改路由 / Metric）。\n是否授权启用？"):
                        messagebox.showinfo("未授权", "已保持「仅监测」，未启用智能自动。")
                        return
                    changes["auto_switch_authorized"] = True
                changes["failover_mode"] = mode.value
            flock_label = v_flock.get()
            if flock_label != initial["failover_lock"]:
                if flock_label == "不锁定":
                    changes["failover_lock"] = None
                elif flock_label == PATH_LABEL["ethernet"]:
                    changes["failover_lock"] = "ethernet"
                else:
                    changes["failover_lock"] = "wifi"
            if bool(v_clash_keep.get()) != initial["clash_keep"]:
                changes["clash_keep"] = bool(v_clash_keep.get())
            # V0.3 P7：远程保障两键（远控探测 / 敏感期推迟切回）。
            if bool(v_remote.get()) != initial["remote_guard"]:
                changes["remote_guard"] = bool(v_remote.get())
            if bool(v_defer.get()) != initial["remote_defer_failback"]:
                changes["remote_defer_failback"] = bool(v_defer.get())
            # V0.5-3：UU 远程自动恢复开关与冷却。
            if bool(v_restart.get()) != initial["remote_restart_enabled"]:
                changes["remote_restart_enabled"] = bool(v_restart.get())
            if restart_cd != initial["remote_restart_cooldown"]:
                changes["remote_restart_cooldown"] = restart_cd
            if snap_age != initial["snapshot_max_age"]:
                changes["snapshot_max_age"] = snap_age
            if snap_timeout != initial["snapshot_timeout"]:
                changes["snapshot_timeout"] = snap_timeout
            if snap_interval != initial["snapshot_interval"]:
                changes["snapshot_interval"] = snap_interval
            # V0.6.2：自动更新提醒开关。
            if bool(v_update.get()) != initial["update_check_enabled"]:
                changes["update_check_enabled"] = bool(v_update.get())

            if changes:
                new_cfg = self.get_config()
                new_cfg.update(changes)
                if not save_config(new_cfg):
                    messagebox.showerror("保存失败",
                                         "配置写入失败，已保留原文件。请检查目录权限后重试。")
                    return
                self.update_config(changes)
                if any(key in changes for key in
                       ("snapshot_max_age", "snapshot_timeout", "snapshot_interval")):
                    # 观测源按旧参数构造，参数变更后丢弃重建（避免"改了不生效"）。
                    self._snapshot_source = None
                self._sync_failover_from_config()
                if "clash_auto_proxy" in changes:
                    with self._config_lock:
                        self._consent_version += 1
            want_autostart = bool(v_auto.get())
            if want_autostart != initial["autostart"]:
                foreign = autostart_foreign_command() if want_autostart else None
                if foreign and not messagebox.askyesno(
                        "开机自启",
                        "检测到已存在的自启项指向其他位置：\n%s\n\n是否改为当前安装路径？" % foreign):
                    messagebox.showinfo("开机自启", "已保留原有自启项")
                elif not set_autostart(want_autostart):
                    messagebox.showerror("设置失败", "无法写入开机自启注册表项")
                    return
            self.notify("设置已保存", "新参数即时生效")
            win.destroy()

        def on_reconnect_click():
            win.destroy()
            self.on_reconnect(None)

        def on_pause_click():
            self.on_toggle_pause(None)
            win.destroy()
            self._open_settings()

        footer = ttk.Frame(outer, padding=(0, 8, 0, 0))
        footer.grid(sticky="ew")
        ttk.Button(footer, text="保存", command=on_save).grid(row=0, column=0)
        ttk.Button(footer, text="立即重连", command=on_reconnect_click).grid(
            row=0, column=1, padx=6)
        ttk.Button(footer, text="暂停/恢复", command=on_pause_click).grid(row=0, column=2)
        ttk.Button(footer, text="关闭", command=win.destroy).grid(row=0, column=3, padx=6)
        win.protocol("WM_DELETE_WINDOW", win.destroy)
    @staticmethod
    def _int_or(value, fallback):
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    # ---------- 启动 ----------
    def start(self):
        self.icon = ActionableTrayIcon(APP_NAME, self.make_image(), self.tooltip(),
                                       self.build_menu())
        threading.Thread(target=self.icon.run, daemon=True).start()
        self._ensure_worker()
        self._start_update_scheduler()
        self._auto_switch_timer = threading.Timer(5.0, self._prompt_auto_switch_once)
        self._auto_switch_timer.daemon = True
        self._auto_switch_timer.start()
        self._startup_timer = threading.Timer(2.0, self._startup_notify)
        self._startup_timer.daemon = True
        self._startup_timer.start()

    def _cancel_startup_timer(self):
        for attr in ("_startup_timer", "_auto_switch_timer"):
            timer = getattr(self, attr, None)
            setattr(self, attr, None)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass

    def _startup_notify(self):
        if self.stop_event.is_set():
            return
        try:
            ssid, _ = wifi_state()
        except Exception:
            ssid = None
        online = False
        if self.session is not None:
            try:
                online, _ = internet_ok(self.session)
            except Exception:
                online = False
        loaded = load_credentials()
        body = "Wi-Fi：%s · %s" % (ssid or "未连接", "网络正常" if online else "网络不可用")
        if loaded.error_code == E_CRED_MISSING:
            body += "\n尚未保存凭据：请运行 py campus_reconnect.py configure"
        elif loaded.error_code == E_CRED_BACKEND:
            body += "\n凭据库不可访问：%s" % loaded.detail
        self.notify("校园网助手已启动", body)


def prompt_credentials_dialog(root, initial_user=""):
    """图形界面输入账号密码（exe 版自包含所需）。"""
    from campus_desktop_ui import configure_theme
    configure_theme(root)
    result = {"value": None}
    win = tk.Toplevel(root)
    win.title("校园网账号设置")
    win.resizable(False, False)
    win.attributes("-topmost", True)
    f = ttk.Frame(win, padding=14)
    f.grid(sticky="nsew")
    ttk.Label(f, text="请输入校园网账号与密码",
              font=("Microsoft YaHei", 10, "bold")).grid(row=0, column=0, columnspan=2)
    ttk.Label(f, text="仅保存在本机 Windows 凭据管理器中").grid(
        row=1, column=0, columnspan=2, pady=(0, 10))
    ttk.Label(f, text="账号").grid(row=2, column=0, sticky="e", padx=4)
    v_user = tk.StringVar(value=initial_user)
    ttk.Entry(f, textvariable=v_user, width=22).grid(row=2, column=1, sticky="w", padx=4)
    ttk.Label(f, text="密码").grid(row=3, column=0, sticky="e", padx=4, pady=6)
    v_pwd = tk.StringVar()
    ttk.Entry(f, textvariable=v_pwd, width=22, show="*").grid(
        row=3, column=1, sticky="w", padx=4, pady=6)

    def on_ok():
        u, p = v_user.get().strip(), v_pwd.get()
        if u and p:
            result["value"] = (u, p)
            win.destroy()
        else:
            messagebox.showwarning("信息不完整", "账号和密码都不能为空")

    ttk.Button(f, text="保存", command=on_ok).grid(row=4, column=0, columnspan=2, pady=(10, 0))
    win.protocol("WM_DELETE_WINDOW", win.destroy)
    win.grab_set()
    root.wait_window(win)
    return result["value"]


def _show_startup_error(detail: str) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        show = ctypes.WinDLL("user32").MessageBoxW
        show.argtypes = (wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT)
        show.restype = ctypes.c_int
        # MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST：不依赖已隐藏的 Tk 根窗口。
        show(None, detail, APP_NAME, 0x30 | 0x10000 | 0x40000)
    else:
        messagebox.showerror(APP_NAME, detail)


def _startup_check(report: Path) -> int:
    """验证打包后的仪表盘，不读取用户配置或凭据，不启动监测。"""
    root = None
    try:
        from campus_proxy_compat import enhance_config, CAMPUS_RULES
        if enhance_config({})["rules"] != list(CAMPUS_RULES):
            raise RuntimeError("Packaged proxy compatibility self-check failed")
        if getattr(sys, "frozen", False):
            import io
            from PIL import Image, ImageDraw, ImageFont
            from campus_captcha import _ocr_extension_command
            sample = Image.new("RGB", (130, 50), "white")
            font = ImageFont.truetype(str(Path(os.environ.get("WINDIR", "C:/Windows"))
                                          / "Fonts" / "arial.ttf"), 38)
            ImageDraw.Draw(sample).text((10, 2), "1234", font=font, fill="black")
            buffer = io.BytesIO()
            sample.save(buffer, format="PNG")
            # OCR is an on-demand extension. Startup only checks the
            # optional path and never downloads or runs OCR.
            _ocr_extension_command(download=False)
        app = TrayApp(logging.getLogger("campus.startup_check"), config=DEFAULT_CONFIG)
        # 发布包必须能打开 Qt 主窗口；不走可能掩盖打包错误的 Tk 回退路径。
        # 只构造窗口验证 Qt 插件与四页渲染，不读凭据、不启动监测。
        try:
            from PySide6.QtWidgets import QApplication
            from campus_qt_ui import CampusMainWindow
        except Exception as exc:
            raise RuntimeError(f"PySide6 failed to import: {exc}") from exc
        qt_app = QApplication.instance() or QApplication(sys.argv)
        window = CampusMainWindow(
            state=app.ui_state(), version=__version__, backup_entries=(),
            saved_wifi_candidates=(), config=dict(DEFAULT_CONFIG),
            guard_events=())
        window.show()
        qt_app.processEvents()
        if not window.isVisible():
            raise RuntimeError("Qt main window was not displayed")
        window.force_close()
        qt_app.processEvents()
        report.write_text("ok\n", encoding="utf-8")
        return 0
    except Exception:
        report.write_text(traceback.format_exc(), encoding="utf-8")
        return 1
    finally:
        if root is not None:
            root.destroy()


def _load_check(report: Path) -> int:
    """Confirm the frozen executable loaded its Python modules without opening UI."""
    try:
        report.write_text("ok\n", encoding="utf-8")
        return 0
    except OSError:
        return 1


def select_ui_backend():
    """P5：Qt 为正式窗口路径；PySide6 不可用或环境强制时回退旧 Tk。"""
    from campus_qt_controller import select_ui_backend as _select
    return _select()


def build_qt_controller(app):
    """Wire the Qt pages to this TrayApp with real system effects."""
    from campus_qt_controller import QtController, QtDeps

    def _saved_wifi():
        from campus_saved_wifi import saved_wifi
        return saved_wifi(engine._run_console)

    def _visible_wifi():
        from campus_saved_wifi import visible_wifi
        interface = app.get_config().get("interface")
        if not interface:
            active = [item for item in engine.wifi_interfaces()
                      if item.name]
            interface = active[0].name if len(active) == 1 else None
        if not interface:
            return None
        return visible_wifi(engine._run_console, interface)

    def _proxy_inspect():
        from campus_proxy_compat import (discover_roots, runtime_summary,
                                         windows_compatibility)
        from campus_proxy_ui import assessment
        report = (windows_compatibility().inspect(discover_roots())
                  + "\n\n" + runtime_summary())
        online = False
        try:
            online = app.ui_state().overall == "HEALTHY"
        except Exception:
            pass
        heading, guidance = assessment(report, online=online)
        return heading, guidance, report

    def _proxy_repair_bypass():
        from campus_proxy_compat import windows_compatibility
        backup = windows_compatibility().apply(None)
        return (f"已写入并备份：{backup}\n\n"
                "请访问校园认证页验证；完成后在托盘恢复助手监测。"
                "PAC 与其他 VPN/TUN 请按检查结果处理。")

    def _proxy_restore():
        from campus_proxy_compat import windows_compatibility
        compatibility = windows_compatibility()
        backup = compatibility.latest_backup()
        if backup is None:
            return "没有可恢复的代理备份。"
        compatibility.restore(backup)
        return ("已写回备份内容。请重新检查系统代理，必要时重新启动 "
                "Clash Verge；然后恢复助手监测。")

    def _proxy_export(folder):
        from campus_proxy_compat import export_rules
        destination = Path(folder) / (
            "CampusDirect-" + datetime.now().strftime("%Y%m%d-%H%M%S")
            + "-" + uuid.uuid4().hex[:6])
        export_rules(destination)
        return (f"规则已导出到：{destination}\n\n请先阅读 README.txt。"
                "YAML 是需合并的片段，不能替换完整配置或直接作为订阅导入。")

    deps = QtDeps(
        save_config=save_config, get_autostart=get_autostart,
        set_autostart=set_autostart,
        autostart_foreign=autostart_foreign_command,
        load_credentials=load_credentials,
        save_credentials=save_credentials,
        clear_credentials=clear_credentials,
        saved_wifi=_saved_wifi, visible_wifi=_visible_wifi,
        proxy_inspect=_proxy_inspect,
        proxy_repair_bypass=_proxy_repair_bypass,
        proxy_restore=_proxy_restore, proxy_export=_proxy_export,
        version=__version__)
    return QtController(app, deps)


def _qt_show_error(title, detail) -> None:
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.critical(None, title, detail)


def _qt_prompt_credentials():
    """Startup account prompt on the Qt path; returns (user, password)."""
    from campus_qt_settings import CredentialsDialog
    result = {}
    dialog = CredentialsDialog()
    dialog.submitted.connect(
        lambda user, password: result.update(value=(user, password)))
    dialog.exec()
    return result.get("value")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument(BACKGROUND_FLAG, action="store_true", help="在托盘后台启动")
    parser.add_argument("--guard", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--load-check", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--startup-check", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--update-receipt", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--installed-launch", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--configure-autologon", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.configure_autologon:
        from campus_boot import setup_dialog
        setup_dialog()
        return 0
    if args.load_check is not None:
        return _load_check(args.load_check)
    if args.startup_check is not None:
        return _startup_check(args.startup_check)

    if args.guard:
        log = setup_logging(False, guard=True)
        return run_guard(log=lambda message: log.info("[独立守护] %s", message))
    log = setup_logging(False)
    instance = engine.claim_single_instance(log)
    if not instance.ok:
        if not args.background:
            if instance.already_running:
                detail = ("已有一份校园网助手在运行。\n\n"
                          "要打开正在运行的助手，请点击任务栏时钟旁的 ^，找到校园网助手图标。\n"
                          "要升级，请在该图标上右键选择「退出」，先退出旧版，再双击新版。\n"
                          "新版会迁移原配置与开机自启设置。")
            else:
                detail = "无法启用单实例保护，监测未启动。请查看日志后重试。"
            _show_startup_error(detail)
        return 1
    # 已取得单实例互斥体：立即写首个心跳，冷启动长耗时期间守护不再
    # 重复拉起撞互斥体的空转实例（拉起宽限期为第二道防线）。
    try:
        write_heartbeat(active=True, version=__version__)
    except Exception:
        pass
    # Cold start (Qt/credentials/controller) can take >120s on a loaded
    # machine, longer than the guard launch grace; the supervisor's
    # heartbeat publisher only starts near the end of main().  Publish
    # from a bounded startup thread until then so the guard does not
    # retire a still-initialising instance (2026-12-26 soak: second
    # launch at grace expiry).  Bounded so a hung init is still caught.
    _startup_hb_stop = threading.Event()

    def _startup_heartbeat():
        deadline = time.monotonic() + 300.0
        while not _startup_hb_stop.wait(10.0):
            if time.monotonic() > deadline:
                return
            try:
                write_heartbeat(active=True, version=__version__)
            except Exception:
                pass

    threading.Thread(target=_startup_heartbeat, daemon=True,
                     name="campus-startup-heartbeat").start()
    old_command = get_autostart_command()
    candidates = [SCRIPT_DIR / "tray_config.json"]
    previous = previous_install_directory(old_command)
    if previous is not None:
        candidates.append(previous / "tray_config.json")
    packaged = bool(getattr(sys, "frozen", False))
    if packaged:
        migrate_config(Path(CONFIG_FILE), candidates)
    try:
        from campus_resilience_windows import recover_pending_proxy
        recover_pending_proxy()
    except Exception as exc:
        log.error("上次代理配置恢复未完成：%s", type(exc).__name__)
    if packaged and previous is not None and not autostart_matches_current():
        if not set_autostart(True):
            log.warning("旧版开机自启迁移失败")
    backend, backend_reason = select_ui_backend()
    qt_app = None
    root = None
    if backend == "qt":
        try:
            from PySide6.QtWidgets import QApplication
            qt_app = QApplication.instance() or QApplication(sys.argv)
            # 关窗驻留托盘：最后一个窗口关闭不退出进程。
            qt_app.setQuitOnLastWindowClosed(False)
        except Exception as exc:  # noqa: BLE001 - 回退旧界面保证能启动
            log.warning("Qt 界面启动失败，回退旧界面：%s", type(exc).__name__)
            backend, qt_app = "tk", None
    if backend != "qt":
        if backend_reason:
            log.warning("使用旧 Tk 界面：%s", backend_reason)
        root = tk.Tk()
        root.withdraw()
        from campus_desktop_ui import set_theme
        from campus_ui_prefs import load_theme
        set_theme(load_theme())
    log.info("界面后端：%s", backend)
    boot_config = load_config()
    if (packaged and args.background and not args.installed_launch
            and args.update_receipt is None and boot_config.get("lifeline_enabled", False)
            and boot_config.get("lock_after_autologon", True)):
        from campus_boot import autologon_ready, lock_after_boot
        if autologon_ready():
            if not lock_after_boot():
                log.warning("自动登录后的锁屏调用未确认，请在本机核对锁屏状态")
    loaded = load_credentials()
    if loaded.error_code == E_CRED_BACKEND:
        log.error("凭据后端不可用：%s", loaded.detail)
        if not args.background:
            detail = "凭据库不可访问：%s\n可在设置面板稍后重试。" % loaded.detail
            if backend == "qt":
                _qt_show_error(APP_NAME, detail)
            else:
                messagebox.showerror(APP_NAME, detail)
    elif loaded.error_code == E_CRED_MISSING and not args.background:
        log.warning("尚未保存凭据，弹出账号设置窗口")
        creds = (_qt_prompt_credentials() if backend == "qt"
                 else prompt_credentials_dialog(root))
        if creds:
            saved = save_credentials(*creds)
            if saved.ok:
                log.info("凭据已通过界面保存")
            else:
                log.error("凭据保存失败：%s", saved.detail)
                if backend == "qt":
                    _qt_show_error("凭据保存失败", saved.detail)
                else:
                    messagebox.showerror("凭据保存失败", saved.detail)
        else:
            log.warning("未设置账号，自动重连暂不可用（可在凭据管理器中补存后重启）")
    first_install = packaged and not Path(CONFIG_FILE).exists()
    app = TrayApp(log)
    app.root = root
    if backend == "qt":
        try:
            controller = build_qt_controller(app)
            app._qt_controller = controller
            controller.attach()
            controller.refresh_candidates()
        except Exception as exc:  # noqa: BLE001 - 界面失败不得拖垮守护
            log.warning("Qt 窗口创建失败，回退旧界面：%s", type(exc).__name__)
            app._qt_controller = None
            backend, qt_app = "tk", None
            root = tk.Tk()
            root.withdraw()
            app.root = root
            from campus_desktop_ui import set_theme
            from campus_ui_prefs import load_theme
            set_theme(load_theme())
    app._interactive_start = not args.background
    if packaged:
        app.enable_automatic_setup(first_install=first_install)
    app._autostart_enabled = get_autostart()
    log.info("托盘助手启动（autostart=%s, clash_auto_proxy=%s, remote_guard=%s）",
             get_autostart(), app.config.get("clash_auto_proxy"),
             app.config.get("remote_guard", True))
    # V0.3 P7：远程保障接线（只读探测）+ 独立看门狗线程。
    if app.config.get("remote_guard", True):
        try:
            app.enable_remote_guard()
        except Exception:
            log.warning("远程保障接线失败：\n%s", traceback.format_exc())
    app.start_supervisor()
    _startup_hb_stop.set()
    # V0.3 P7：启动时的崩溃恢复与就绪自检放到后台线程（含只读观察，可能耗时数十秒）。
    threading.Thread(target=app.startup_route_recovery,
                     name="campus-recovery", daemon=True).start()
    threading.Thread(target=app.startup_readiness_check,
                     name="campus-readiness", daemon=True).start()
    threading.Thread(target=app.readiness_loop,
                     name="campus-readiness-loop", daemon=True).start()
    if backend != "qt":
        app._start_ui_pump()
    app.start()
    if not args.background:
        app.on_dashboard()
    if args.update_receipt is not None:
        from campus_install import atomic_json
        atomic_json(args.update_receipt, {"version": __version__})
    if backend == "qt" and qt_app is not None:
        qt_app.exec()
    else:
        root.mainloop()
    log.info("托盘助手已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
