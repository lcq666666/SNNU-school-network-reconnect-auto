"""Persistent three-stage recovery with injected Windows operations."""
from __future__ import annotations

import json
import time
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from campus_core import RepairResult
from campus_install import atomic_json


def read_device_limit(path, *, clock=time.time, monotonic=time.monotonic):
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        remaining = min(900.0, max(0.0, float(stored["retry_at"]) - clock()))
    except (OSError, ValueError, TypeError, KeyError):
        return 0.0
    return monotonic() + remaining


class CampusRecoveryWindow:
    """One absolute deadline per attempt, with a bounded stale-session allowance."""

    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.clear()

    @property
    def exhausted(self):
        return self.expires_at is not None and self.clock() >= self.expires_at

    @staticmethod
    def backup_enabled(config):
        from campus_backup_network import backup_network_enabled
        from campus_saved_wifi import enabled_profiles
        return bool(config.get("auto_switch_authorized")
                    and config.get("failover_mode") == "AUTO"
                    and backup_network_enabled(config)
                    and enabled_profiles(config))

    def prepare_retry(self, config):
        """Only a scheduled retry can start a new window after expiry."""
        if self.exhausted and (not self.backup_enabled(config)
                               or self.clock() >= self.expires_at + 60):
            self.clear()

    def renewal_scope(self, config):
        """Only a live attempt without a fallback can spend extra time on renewal."""
        from campus_recovery_deadline import campus_deadline, CampusDeadlineExpired

        if self.expires_at is None or self.exhausted:
            raise CampusDeadlineExpired("本轮校园网恢复已结束")
        if (config.get("standby_session_reset_enabled") and not self.extended
                and not self.backup_enabled(config)):
            # Anchor to the existing deadline. Rechecks must never renew the budget.
            self.expires_at += 135.0  # v0.13.27 B: 总窗口180s覆盖慢采集+核验+预留
            self.extended = True
        return campus_deadline(self.expires_at, self.clock)

    def scope(self):
        from campus_recovery_deadline import campus_deadline

        if self.expires_at is None:
            self.expires_at = self.clock() + 45.0
        return campus_deadline(self.expires_at, self.clock)

    def clear(self):
        self.expires_at = None
        self.extended = False
        self.radio_retried = False


class LifelineRoutePolicy:
    """Pick a verified physical route using the current Windows egress."""

    def __init__(self):
        self._sampled_at = None
        self._wired_key = None
        self._wired_since = 0.0
        self._wired_samples = 0
        self._last_attempt = float("-inf")
        self._failed_egress = None
        self._failed_samples = 0

    def choose(self, now, egress, system_online, verified, failed):
        if self._sampled_at is not None and not 0 <= now - self._sampled_at <= 65:
            self._wired_key = None
            self._failed_samples = 0
        self._sampled_at = now
        wired = verified.get("ethernet")
        key = (wired.interface_index, wired.source_ip) if wired else None
        if key is None or key != self._wired_key:
            self._wired_since, self._wired_samples = now, 0
            self._wired_key = key
        if wired:
            self._wired_samples += 1
        current = next((p for p in failed.values() if p.interface_index == egress), None)
        failed_egress = ((egress, current.source_ip) if current and system_online is False else None)
        if failed_egress is None or failed_egress != self._failed_egress:
            self._failed_samples = 0
            self._failed_egress = failed_egress
        if failed_egress is not None:
            self._failed_samples += 1
        if egress is None or now - self._last_attempt < 15:
            return None
        if failed_egress is not None and self._failed_samples >= 3:
            for path in (wired, verified.get("wifi")):
                if path and path.interface_index != egress:
                    return path
        if (system_online and wired and egress != wired.interface_index
                and now - self._wired_since >= 120 and self._wired_samples >= 5
                and now - self._last_attempt >= 300):
            return wired
        return None

    def note_attempt(self, now):
        self._last_attempt = now


class RepairDeferred(Exception):
    """A temporary prerequisite failed before Portal authentication began."""


@dataclass
class RecoveryOps:
    network_ok: Callable
    uu_ok: Callable
    restart_uu: Callable
    proxy_snapshot: Callable
    proxy_disable: Callable
    proxy_restore: Callable
    repair: Callable
    reboot_ready: Callable
    reboot: Callable
    cancel_reboot: Callable
    # Optional first-layer action.  Older callers fall back to ``repair``;
    # production supplies a network-only reconnect so proxy/auth work remains
    # isolated to layer two.
    network_repair: Callable | None = None
    standby_repair: Callable | None = None
    wifi_only_repair: Callable | None = None
    recheck_degraded: Callable | None = None
    # Second tier: disconnect the stale Portal session and log in again
    # (captcha included).  Only called after the no-logout renewal failed
    # and degraded rounds keep confirming the ghost session.
    disconnect_relogin: Callable | None = None
    uu_required: Callable | None = None


@dataclass(frozen=True)
class RecoveryPolicy:
    """Timing budget for one bounded recovery pipeline.

    The legacy defaults preserve the older offline controller contract.  The
    packaged tray supplies the V0.11 values so continuous failure confirmation,
    authentication and UU verification fit the roughly 60 second target.
    """

    confirmation_delay: float = 30.0
    network_repair_delay: float = 60.0
    repair_retry_delay: float = 180.0
    uu_observe_delay: float = 30.0
    uu_restart_delay: float = 30.0
    uu_confirmation_delay: float = 60.0
    manage_system_proxy: bool = True
    reboot_countdown: float = 0.0
    transient_repair_retry_delay: float = 15.0
    failure_samples: int = 1
    # Portal reports the account online while public probes keep failing
    # (stale/zombie session).  After this many consecutive check-only
    # rounds, escalate once per outage to the verified session renewal
    # (recheck_degraded: identity-checked relogin, never a logout), then
    # back off instead of re-checking every ~30 s indefinitely.
    degraded_escalation_rounds: int = 2
    degraded_escalation_backoff: float = 300.0
    # Second tier (v0.13.12): the 2026-12-25 ghost session only cleared
    # after a manual disconnect + captcha relogin.  After the first-tier
    # renewal fails, this many further consecutive degraded rounds trigger
    # one identity-checked disconnect + relogin per outage; failure then
    # backs off long and asks for a human instead of kicking repeatedly.
    degraded_disconnect_enabled: bool = True
    degraded_disconnect_rounds: int = 2
    degraded_disconnect_backoff: float = 300.0  # v0.13.27 F/D
    # v0.13.25：guard 有界等待后采集仍未就绪（快照过期/采集在途超时）
    # 不是门控挡回惩罚：短退避后重试第一档，不计 _degraded_blocked、
    # 不停放、不升级第二档。采集链路自愈后下一轮即可执行。
    collect_not_ready_delay: float = 15.0


class RecoveryController:
    """Own all recovery side effects while enabled, independently of snapshots."""

    def __init__(self, path: Path, ops: RecoveryOps, *, clock=time.time, log=None,
                 policy: RecoveryPolicy | None = None, monotonic=None):
        self.path = Path(path)
        self.ops = ops
        self.clock = clock
        self._monotonic = monotonic
        self._uses_custom_clock = clock is not time.time
        self.log = log or (lambda message: None)
        self.policy = policy or RecoveryPolicy()
        self.state = {"stage": "healthy", "outage_at": None, "next_action": 0,
                      "last_reboot": None, "proxy_before": None,
                      "reboot_pending": False}
        if self.path.exists():
            # A damaged journal must be visible, since it may hold proxy rollback data.
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("恢复记录损坏，请检查 recovery.json")
            self.state.update({key: loaded[key] for key in self.state if key in loaded})
        self._outage_mono = None
        self._stale_reloaded_outage = self.state["outage_at"] is not None
        self.detail = "等待网络与 UU 连接检查"
        self.last_network = None
        self.last_uu = None
        self._reboot_at = None
        self._wifi_only_since = None
        self._next_wifi_only = 0.0
        self._next_degraded_check = None
        self._failure_samples = 0
        self._degraded_rounds = 0
        self._degraded_escalated = False
        self._degraded_post_rounds = 0
        self._disconnect_done = False
        self._degraded_blocked = 0
        self._degraded_parked = False
        self._degraded_parked_rounds = 0
        self.lock = threading.RLock()

    def save(self):
        atomic_json(self.path, self.state)

    def recover_proxy(self):
        before = self.state.get("proxy_before")
        if before is not None:
            self.ops.proxy_restore(before)
            self.state["proxy_before"] = None
            self.save()
            self.log("已恢复上次中断前的系统代理配置")

    def tick(self, now=None, *, allow_reboot=False):
        with self.lock:
            self._tick(now, allow_reboot=allow_reboot)

    def cancel_pending(self):
        with self.lock:
            self._reboot_at = None
            if self.state["reboot_pending"]:
                self.ops.cancel_reboot()
                self.state["reboot_pending"] = False
                self.save()

    def _mono_now(self, wall_now, explicit_now):
        if self._monotonic is not None:
            return float(self._monotonic())
        if explicit_now is not None or self._uses_custom_clock:
            return float(wall_now)
        return time.monotonic()

    def _clear_outage_timer(self):
        self._outage_mono = None
        self._stale_reloaded_outage = False

    def _tick(self, now=None, *, allow_reboot=False):
        explicit_now = now
        now = self.clock() if now is None else float(now)
        mono_now = self._mono_now(now, explicit_now)
        if self.state["reboot_pending"] and (not allow_reboot or not self.ops.reboot_ready()):
            self.cancel_pending()
        self.recover_proxy()
        network = self.ops.network_ok()
        if self.state["reboot_pending"] and network is not False:
            self.cancel_pending()
        if self._reboot_at is not None:
            if network is not False or not allow_reboot or not self.ops.reboot_ready():
                self.cancel_pending()
                self.log("整机重启倒计时已取消")
            else:
                now = max(now, self.clock())
                self.last_network, self.last_uu = False, None
                if now < self._reboot_at:
                    self.detail = "持续断网，正在重新确认整机重启条件"
                else:
                    self._reboot_at = None
                    self._execute_reboot(now, legacy_pending=False)
                return
        # UU is only meaningful after the active network has been verified.  A
        # network outage must not be mislabeled as a UU outage and must not
        # trigger a remote-client restart.
        uu = self.ops.uu_ok() if network is True else None
        self.last_network, self.last_uu = network, uu
        if network is True and uu is not False and self.ops.standby_repair is not None:
            try:
                self.ops.standby_repair()
            except Exception as exc:
                self.log("备用链路维护未完成（%s），下轮继续检查" % type(exc).__name__)
        if network is not False:
            self._failure_samples = 0
        else:
            self._failure_samples += 1
        if network is True:
            self._next_degraded_check = None
            self._reset_degraded_escalation()
        if network is not None:
            self._wifi_only_since = None
        if network is None:
            if self.state["outage_at"] is not None and (
                    self.policy.failure_samples <= 1 or self.state["stage"] == "confirming"):
                self.state.update(stage="healthy", outage_at=None, next_action=0)
                self._clear_outage_timer()
                self.save()
            self.detail = "网络状态未确认（采集失败或系统出口未确认），绑WiFi假死检查继续"  # v0.13.27 E解耦
            self._try_wifi_only_repair(now)
            return
        uu_omitted = (network is True and self.ops.uu_required is not None
                      and not self.ops.uu_required())
        if network is True and uu is None and not uu_omitted:
            if self.state["outage_at"] is not None:
                self.state.update(outage_at=None)
                self._clear_outage_timer()
                self.save()
            self.detail = "网络已确认，UU 状态采集失败，等待复核"
            return
        if network is True and (uu is True or uu_omitted):
            if (self.state["stage"] != "healthy" or self.state["outage_at"] is not None
                    or self.state["reboot_pending"] or self.state["next_action"]):
                self.state.update(stage="healthy", outage_at=None, next_action=0,
                                  reboot_pending=False)
                self._clear_outage_timer()
                self.save()
            self.detail = ("公网校验通过，未检测到 UU，仅守护网络" if uu_omitted else
                           "公网校验通过，UU 已建立外部连接（远端会话可用性待控制端确认）")
            return

        if network is True and uu is False:
            # A healthy network with a missing UU connection is a separate
            # fault.  Do not reconnect Wi-Fi or re-authenticate the portal.
            if self.state["outage_at"] is not None:
                self.state["outage_at"] = None
                self._clear_outage_timer()
                self.save()
            if self.state["stage"] == "healthy":
                self.state.update(stage="uu_observe",
                                   next_action=now + self.policy.uu_observe_delay)
                self.save()
                self.detail = "网络已恢复，UU 外连未建立，等待稳定复核"
                return
            if self.state["stage"] == "uu_observe" and now < self.state["next_action"]:
                self.detail = "网络已恢复，UU 外连未建立，等待稳定复核"
                return
            if self.state["stage"] == "uu_wait":
                # A launch attempt is not proof that UU recovered.  Once the
                # confirmation window expires, return to the restart gate so
                # a still-missing or still-disconnected client gets another
                # bounded attempt.  The shared RestartGuard still enforces
                # the five-minute cooldown between real attempts.
                if now < self.state["next_action"]:
                    self.detail = "网络已恢复，但 UU 正在等待启动确认"
                    return
                self.state.update(stage="uu_restart", next_action=now)
                self.save()
            if self.state["stage"] in ("confirming", "network_repair", "uu_observe"):
                # The first verified network result after a network outage is
                # the hand-off point to the final UU-only recovery step.
                self.state.update(stage="uu_restart",
                                  next_action=now + self.policy.uu_restart_delay)
                self.save()
            self.detail = "网络已恢复，但 UU 外连未建立，阶段 %s" % self.state["stage"]
            if self.state["stage"] != "uu_restart" or now < self.state["next_action"]:
                return
            self.state.update(stage="uu_wait",
                              next_action=now + self.policy.uu_confirmation_delay)
            self.save()
            self.log("网络恢复后 UU 兜底：网络已确认恢复，UU 仍未建立外连，复核能否无清退唤起")
            attempted = self.ops.restart_uu()
            if attempted is False:
                # A disabled/cooldown-limited fallback is not a successful
                # restart.  Keep observing the already healthy network and
                # retry after the controller's normal interval instead of
                # getting stuck in ``uu_wait`` until the next outage.
                self.state.update(stage="uu_observe",
                                  next_action=now + self.policy.uu_confirmation_delay)
                self.detail = "网络已恢复，UU 兜底暂未执行，等待下一轮复核"
            self.state["next_action"] = max(now, self.clock()) + self.policy.uu_confirmation_delay
            self.save()
            return

        # A real network outage starts or continues the network-only recovery
        # path.  The UU state remains unknown until the network comes back.
        if (self.state["outage_at"] is None
                or self.state["stage"] in ("uu_observe", "uu_restart", "uu_wait")):
            self.state.update(stage="confirming", outage_at=now,
                              next_action=now + self.policy.confirmation_delay)
            self._reset_degraded_escalation()
            self._outage_mono = mono_now
            self._stale_reloaded_outage = False
            self.save()
        self.detail = "网络或 UU 连接未恢复，阶段 %s" % self.state["stage"]
        if self._failure_samples < self.policy.failure_samples:
            return
        if now < self.state["next_action"]:
            if (self.state["stage"] == "network_repair" and self.ops.recheck_degraded
                    and self._next_degraded_check is not None and now >= self._next_degraded_check):
                self._next_degraded_check = now + 30
                try:
                    renewed = self.ops.recheck_degraded()
                except Exception as exc:
                    self.log("假在线复核未完成（%s），下轮继续检查" % type(exc).__name__)
                    renewed = None
                if isinstance(renewed, RepairResult) and not renewed.no_login_sent:
                    # A verified session reset can submit a new login. Restart
                    # the POST budget from that attempt, not the earlier check.
                    self._next_degraded_check = None
                    self._next_wifi_only = max(now, self.clock()) + self.policy.repair_retry_delay
                    self.state["next_action"] = self._next_wifi_only
                    self.save()
            return
        stage = self.state["stage"]
        if stage == "confirming":
            self.state.update(stage="network_repair",
                              next_action=now + self.policy.network_repair_delay)
            self.save()
            self.log("第一层恢复：只尝试常规网络修复，不重启 UU")
            try:
                action = self.ops.network_repair or self.ops.repair
                result = action()
                if isinstance(result, RepairResult):
                    self.detail = result.detail
                    self.state["next_action"] = now + self.policy.repair_retry_delay
                    self.save()
                    return
                if result is not None:
                    _ok, self.detail = result
            except Exception as exc:
                self.log("常规网络修复未完成（%s），等待第二层复核" % type(exc).__name__)
            else:
                if result is None and self.ops.network_repair is not None:
                    # Confirmed outage but Wi-Fi and DHCP are already ready.
                    self.log("无线已关联且地址有效，直接检查校园认证")
                    self.state["next_action"] = now + self.policy.repair_retry_delay
                    self.save()
                    self._repair(now)
                    return
            self.state["next_action"] = max(now, self.clock()) + self.policy.network_repair_delay
            self.save()
            return
        if stage == "network_repair":
            self.state.update(stage="network_repair",
                              next_action=now + self.policy.repair_retry_delay)
            self.save()
            # Give the current recovery cycle one final portal/network attempt
            # before scheduling a machine restart.
            if self._outage_mono is None:
                if (not self._stale_reloaded_outage
                        and self._monotonic is None
                        and (explicit_now is not None or self._uses_custom_clock)
                        and self.state["outage_at"] is not None):
                    self._outage_mono = float(self.state["outage_at"])
                else:
                    self._outage_mono = mono_now
                    self._stale_reloaded_outage = False
            elapsed = max(0.0, mono_now - self._outage_mono)
            last_reboot = self.state["last_reboot"]
            reboot_due = (last_reboot is None
                          or (type(last_reboot) in (int, float)
                              and last_reboot == last_reboot
                              and now - last_reboot >= 6 * 3600))
            if elapsed >= 900 and allow_reboot and reboot_due:
                repair_ok = self._repair(now)
                if repair_ok is None:
                    return
                network_after_repair = self.ops.network_ok()
                if network_after_repair is True:
                    self.log("最后一轮网络恢复后公网已通过，继续检查 UU，不安排电脑重启")
                    self.state["next_action"] = now
                    self.save()
                    return
                if network_after_repair is not False:
                    self.log("最后一轮网络探测结果不确定，暂不安排电脑重启")
                    return
                if repair_ok:
                    self.log("网络恢复结果和接口探测不一致，暂不安排电脑重启")
                    return
                if not self.ops.reboot_ready():
                    self.log("Portal 登录仍需处理或 Windows 重启条件未满足，继续按恢复周期重试")
                    return
                if self.policy.reboot_countdown > 0:
                    self._reboot_at = max(now, self.clock()) + self.policy.reboot_countdown
                    self.detail = "校园网持续断开，已开始整机重启复核倒计时"
                    self.log(self.detail)
                else:
                    self._execute_reboot(now, legacy_pending=True)
                return
            self._repair(now)

    def _execute_reboot(self, now, *, legacy_pending):
        self.log("第三层恢复：最后一轮校园网恢复仍失败，申请 Windows 重启")
        previous = self.state.copy()
        self.state.update(last_reboot=now, reboot_pending=legacy_pending,
                          stage="network_repair", next_action=now + 120)
        self.save()
        try:
            self.ops.reboot()
        except Exception:
            self.state = previous
            self.save()
            raise

    @property
    def campus_retry_at(self):
        return self._next_wifi_only

    def _reset_degraded_escalation(self):
        self._degraded_rounds = 0
        self._degraded_escalated = False
        self._degraded_post_rounds = 0
        self._disconnect_done = False
        self._degraded_blocked = 0
        self._degraded_parked = False
        self._degraded_parked_rounds = 0

    @staticmethod
    def _is_collect_not_ready(result):
        """采集未就绪（v0.13.25）：POST 未发出且原因是采集链路未刷新。"""
        return (isinstance(result, RepairResult)
                and result.no_login_sent
                and str(result.error_code or "") == "E_COLLECT_NOT_READY")

    @staticmethod
    def _is_cooldown_blocked(result):
        """v0.13.28 冷却挡回单独识别，不与门控挡回混同。"""
        return (isinstance(result, RepairResult)
                and result.no_login_sent
                and str(result.error_code or "") == "E_SESSION_RESET_COOLDOWN")

    @staticmethod
    def _is_guard_blocked(result):
        """POST 未发出被门控挡回（快照不可信/guard 子原因等）。"""
        return (isinstance(result, RepairResult)
                and result.no_login_sent
                and str(result.error_code or "") == "E_POST_GUARD_BLOCKED")

    def _blocked_delay(self, delay):
        """第一档被挡回的分级短退避；超限停放报警但有界重试。"""
        self._degraded_blocked += 1
        grades = (30.0, 60.0, 120.0)
        if self._degraded_blocked <= len(grades):
            graded = grades[self._degraded_blocked - 1]
            self.log("Portal 假在线第一档未执行（第 %d 次被门控挡回，"
                     "POST 未发出），不升级第二档，%g 秒后重试第一档"
                     % (self._degraded_blocked, graded))
            return graded
        self._degraded_parked = True
        self._degraded_parked_rounds = 0
        parked = max(delay, float(self.policy.degraded_disconnect_backoff))
        self.log("Portal 假在线第一档连续 %d 次被门控挡回，报警并停放观察："
                 "不升级第二档断开，%g 秒后只读复核并自动重试，"
                 "不依赖人工介入" % (self._degraded_blocked, parked))
        return parked

    def _disconnect_pending(self):
        return (self.policy.degraded_disconnect_enabled
                and self.ops.disconnect_relogin is not None
                and not self._disconnect_done)

    @staticmethod
    def _is_degraded_no_login(result):
        # Portal confirmed online, public access still failing, and the
        # round sent no login (already-authenticated short-circuit).
        return (getattr(result, "auth_ok", None) is True
                and getattr(result, "network_ok", None) is False
                and getattr(result, "no_login_sent", False)
                and not getattr(result, "needs_user", False))

    def _escalate_degraded(self, outcome, delay):
        # One verified renewal attempt per outage; afterwards back off so
        # a proxy/DNS-caused probe failure cannot kick the session in a
        # 30 s loop.  Returns (outcome, ok, detail, delay).
        self._degraded_escalated = True
        self.log("Portal 假在线已连续 %d 轮，升级为核验后无注销重认证"
                 % self._degraded_rounds)
        renewed = None
        if self.ops.recheck_degraded is not None:
            try:
                renewed = self.ops.recheck_degraded()
            except Exception as exc:
                self.log("Portal 假在线升级未完成（%s），退回等待"
                         % type(exc).__name__)
        if isinstance(renewed, RepairResult):
            outcome = renewed
            delay = self._repair_delay(renewed)
            self.log("Portal 假在线升级结果：%s"
                     % ("已提交登录" if not renewed.no_login_sent
                        else "仍未提交登录（安全核验未通过或冷却中）"))
        else:
            self.log("Portal 假在线升级结果：重认证未执行，退回等待")
        ok = outcome.network_ok is True
        if ok:
            self._reset_degraded_escalation()
        if self._is_collect_not_ready(renewed) and not ok:
            # 采集未就绪：短退避重试第一档，不计挡回惩罚/不停放/
            # 不升级第二档（子原因已在 detail 留痕）。
            self._degraded_escalated = False
            self._degraded_post_rounds = 0
            delay = float(self.policy.collect_not_ready_delay)
            self.log("Portal 假在线第一档采集未就绪（%s），%g 秒后重试，"
                     "不计挡回惩罚" % (outcome.detail, delay))
            return outcome, ok, outcome.detail, delay
        if self._is_cooldown_blocked(renewed) and not ok:
            # v0.13.28 二次假死：第一档冷却中且假死已连续确认，
            # 允许升第二档（独立 journal 900s 未到期才挡）。
            self.log("Portal 假在线第一档冷却中（%s），假死连续确认，"
                     "升级第二档断开重登" % outcome.detail)
            self._degraded_post_rounds = max(
                self._degraded_post_rounds,
                max(1, int(self.policy.degraded_disconnect_rounds)))
            if self._disconnect_pending():
                return self._disconnect_relogin(outcome, delay)
            delay = 30.0
            return outcome, ok, outcome.detail, delay
        if (renewed is None or self._is_guard_blocked(renewed)) and not ok:
            # First tier never actually ran (safety checks / snapshot
            # untrusted / guard blocked the POST before it was sent):
            # it must not count as a failed renewal that unlocks the
            # disconnect tier (2026-12-27 ruling), nor consume the
            # journal cooldown (2026-12-28 12:04).  Graded short
            # backoff 60/180/300 s, then a parked alarm with bounded
            # automatic retry -- never a permanent deadlock and never
            # dependent on remote/manual intervention.
            self._degraded_escalated = False
            self._degraded_post_rounds = 0
            delay = self._blocked_delay(delay)
            return outcome, ok, outcome.detail, delay
        if not ok:
            if self._disconnect_pending():
                # Keep confirming at the short cadence so the second tier
                # can fire ~60 s later instead of after the long backoff.
                delay = 30.0
                self.log("Portal 假在线第一档后公网仍未恢复，30 秒后复核；"
                         "再连续 %d 轮假在线将升级第二档断开重登"
                         % max(1, int(self.policy.degraded_disconnect_rounds)))
            else:
                delay = max(delay, float(self.policy.degraded_escalation_backoff))
                self.log("Portal 假在线升级后公网仍未恢复，退避 %g 秒再检查" % delay)
        return outcome, ok, outcome.detail, delay

    def _disconnect_relogin(self, outcome, delay):
        # One executed disconnect + relogin per outage: a failed attempt
        # must not turn into repeated session kicks, but an attempt that
        # never ran (safety abort) does not consume the single chance.
        self.log("Portal 假在线第一档后仍连续 %d 轮，升级第二档："
                 "核验后断开会话并重新登录（含验证码）"
                 % self._degraded_post_rounds)
        renewed = None
        try:
            renewed = self.ops.disconnect_relogin()
        except Exception as exc:
            self.log("Portal 假在线第二档未完成（%s）" % type(exc).__name__)
        if isinstance(renewed, RepairResult):
            outcome = renewed
            delay = self._repair_delay(renewed)
            self.log("Portal 假在线第二档结果：%s（%s）" % (
                "已提交登录" if not renewed.no_login_sent else "未提交登录",
                renewed.detail))
        else:
            self.log("Portal 假在线第二档结果：断开重登未执行"
                     "（安全核验未通过、冷却中或未找到断开入口）")
        if self._is_collect_not_ready(renewed):
            # 采集未就绪：不消耗第二档机会、不计惩罚，短退避重试。
            delay = float(self.policy.collect_not_ready_delay)
            self.log("Portal 假在线第二档采集未就绪（%s），%g 秒后重试，"
                     "不计挡回惩罚" % (outcome.detail, delay))
            return outcome, False, outcome.detail, delay
        if self._is_guard_blocked(renewed):
            # 断开/重登 POST 未发出：不消耗唯一一次第二档机会，
            # 分级退避后自动重试，失败报警留日志。
            delay = self._blocked_delay(delay)
            return outcome, False, outcome.detail, delay
        if renewed is not None:
            self._disconnect_done = True
        ok = outcome.network_ok is True
        if ok:
            self._reset_degraded_escalation()
        if not ok:
            delay = max(delay, float(self.policy.degraded_disconnect_backoff))
            self.log("Portal 假在线第二档后公网仍未恢复，退避 %g 秒，"
                     "停止自动断开重登，需人工处理" % delay)
        return outcome, ok, outcome.detail, delay

    def _repair_delay(self, result):
        """Only read-only outcomes get a shorter retry than an actual login."""
        normal = self.policy.repair_retry_delay
        if (getattr(result, "no_login_sent", False)
                and str(getattr(result, "error_code", "") or "") == "E_AUTH_CAPTCHA"):
            return min(normal, self.policy.transient_repair_retry_delay)
        if (not result.no_login_sent or result.needs_user or not result.retryable):
            return normal
        if result.network_ok is True:
            return 0.0
        if result.already_authenticated:
            return min(normal, 30.0)
        return min(normal, self.policy.transient_repair_retry_delay)

    def _try_wifi_only_repair(self, now):
        if self.ops.wifi_only_repair is None:
            return
        if self._wifi_only_since is None:
            self._wifi_only_since = now
        if (now < self._wifi_only_since + self.policy.confirmation_delay
                or now < self._next_wifi_only):
            return
        delay = self.policy.repair_retry_delay
        try:
            outcome = self.ops.wifi_only_repair()
            if not outcome:
                # No action (e.g. working fallback sites) consumes no auth budget.
                return
            if isinstance(outcome, RepairResult):
                delay = self._repair_delay(outcome)
                detail = "校园 Wi-Fi 独立检查（公网=%s，错误码=%s，下次检查间隔=%g 秒）" % (
                    "通过" if outcome.network_ok else "待复查", outcome.error_code or "无", delay)
                if getattr(outcome, "diagnostic", None):
                    detail += "，诊断=%s" % outcome.diagnostic
            else:
                detail = outcome
            self.detail = detail
            self.log(detail)
        except RepairDeferred as exc:
            delay = self.policy.transient_repair_retry_delay
            self.detail = str(exc)
            self.log(self.detail)
        except Exception as exc:
            self.log("校园 Wi-Fi 独立恢复失败（%s）" % type(exc).__name__)
        self._next_wifi_only = max(now, self.clock()) + delay

    def _repair(self, now):
        if now < self._next_wifi_only:
            self.state["next_action"] = self._next_wifi_only
            self.save()
            return None
        change_proxy = self.policy.manage_system_proxy
        self.log("第二层恢复：校园网重连和认证")
        if change_proxy:
            self.state["proxy_before"] = self.ops.proxy_snapshot()
            self.save()
        delay = self.policy.repair_retry_delay
        try:
            if change_proxy:
                self.ops.proxy_disable()
            self._next_degraded_check = None
            outcome = self.ops.repair()
            if isinstance(outcome, RepairResult):
                ok, detail = outcome.network_ok is True, outcome.detail
                delay = self._repair_delay(outcome)
                if ok:
                    self._reset_degraded_escalation()
                elif (self._is_degraded_no_login(outcome)
                      or (self._degraded_escalated
                          and outcome.auth_ok is True
                          and outcome.network_ok is False
                          and not outcome.needs_user)):
                    if self._degraded_parked:
                        self._degraded_parked_rounds += 1
                        if False:  # v0.13.27 F: 停放改降频重试，不再只读观察
                            pass
                        else:
                            # 停放有界：快照/拓扑恢复后自动重试第一档，
                            # 不死锁、不依赖远程介入（报警已留日志）。
                            self._degraded_parked = False
                            self._degraded_parked_rounds = 0
                            self._degraded_blocked = 0
                            self._degraded_escalated = False
                            self.log("Portal 假在线停放期满，自动重试第一档"
                                     "（不升级第二档断开）")
                            outcome, ok, detail, delay = \
                                self._escalate_degraded(outcome, delay)
                    elif self._is_collect_not_ready(outcome):
                        self._degraded_escalated = False
                        self._degraded_post_rounds = 0
                        delay = float(self.policy.collect_not_ready_delay)
                        self.log("Portal 假在线采集未就绪（%s），%g 秒后"
                                 "重试，不计挡回惩罚" % (detail, delay))
                    elif self._is_cooldown_blocked(outcome):
                        # 冷却挡回不计门控惩罚；假死连续确认后升第二档。
                        self._degraded_escalated = True
                        if self._disconnect_pending():
                            outcome, ok, detail, delay = \
                                self._disconnect_relogin(outcome, delay)
                        else:
                            delay = 30.0
                    elif self._is_guard_blocked(outcome):
                        self._degraded_escalated = False
                        self._degraded_post_rounds = 0
                        delay = self._blocked_delay(delay)
                    elif not self._degraded_escalated:
                        self._degraded_rounds += 1
                        needed = max(1, int(self.policy.degraded_escalation_rounds))
                        self.log("Portal 假在线连续第 %d/%d 轮"
                                 "（已在线但公网未通、未提交登录）"
                                 % (self._degraded_rounds, needed))
                        if self._degraded_rounds >= needed:
                            outcome, ok, detail, delay = self._escalate_degraded(
                                outcome, delay)
                    elif self._disconnect_pending():
                        self._degraded_post_rounds += 1
                        needed = max(
                            1, int(self.policy.degraded_disconnect_rounds))
                        self.log("Portal 假在线第一档后连续第 %d/%d 轮"
                                 % (self._degraded_post_rounds, needed))
                        if self._degraded_post_rounds >= needed:
                            outcome, ok, detail, delay = \
                                self._disconnect_relogin(outcome, delay)
                        else:
                            delay = 30.0
                    elif self._disconnect_done:
                        delay = max(
                            delay,
                            float(self.policy.degraded_disconnect_backoff))
                    else:
                        delay = max(
                            delay,
                            float(self.policy.degraded_escalation_backoff))
                elif (outcome.auth_ok is True
                      and outcome.network_ok is not True
                      and not outcome.no_login_sent
                      and not outcome.needs_user):
                    # Tier1 already submitted login but public access is
                    # unconfirmed/failed: this is confirmed ghost state,
                    # never reset escalation (2026-12-29 tier2 lock).
                    self._degraded_escalated = True
                    if self._disconnect_pending():
                        self._degraded_post_rounds += 1
                        needed = max(1, int(
                            self.policy.degraded_disconnect_rounds))
                        self.log("Portal 假在线第一档已提交登录、公网未确认，"
                                 "连续第 %d/%d 轮" % (
                                     self._degraded_post_rounds, needed))
                        if self._degraded_post_rounds >= needed:
                            outcome, ok, detail, delay = \
                                self._disconnect_relogin(outcome, delay)
                        else:
                            delay = 30.0
                    elif self._disconnect_done:
                        delay = max(delay, float(
                            self.policy.degraded_disconnect_backoff))
                    else:
                        delay = max(delay, float(
                            self.policy.degraded_escalation_backoff))
                else:
                    self._reset_degraded_escalation()
                if not ok:
                    self.log("校园网恢复：%s，%g 秒后可重试（公网检测继续）" % (
                        "仅检查，未提交登录" if outcome.no_login_sent else "登录已提交或结果未确认",
                        delay))
                    if getattr(outcome, "diagnostic", None):
                        self.log("校园网认证诊断：%s" % outcome.diagnostic)
            else:
                ok, detail = outcome
            if not ok and self.ops.recheck_degraded and not self._degraded_escalated:
                self._next_degraded_check = max(now, self.clock()) + 30
            self.detail = detail
            self.log("公网验证通过" if ok else "公网尚未恢复，等待下一轮复核")
        except RepairDeferred as exc:
            ok = None
            delay = min(delay, self.policy.transient_repair_retry_delay)
            self.detail = "%s，%g 秒后重新检查" % (exc, delay)
            self.log(self.detail)
        finally:
            if change_proxy:
                self.recover_proxy()
        self.state["next_action"] = max(now, self.clock()) + delay
        self._next_wifi_only = self.state["next_action"]
        self.save()
        return ok


class StandbyWifiGuard:
    """Maintain Wi-Fi behind a verified primary, with bounded serial retries."""

    def __init__(self, repair, *, reset=None, log=None):
        self.repair = repair
        self.reset = reset
        self.log = log or (lambda message: None)
        self.failures = 0
        self.attempts = []

    def tick(self, snapshot, *, trusted, now):
        from campus_network import HealthState

        eth = getattr(snapshot, "ethernet", None)
        wifi = getattr(snapshot, "wifi", None)
        egress = getattr(getattr(snapshot, "system", None), "egress", None)
        if (not trusted or eth is None or wifi is None
                or eth.state is not HealthState.HEALTHY
                or getattr(egress, "if_index", None) != eth.if_index
                or not wifi.if_index or not wifi.interface):
            self.failures = 0
            return
        failures = {HealthState.CAPTIVE_PORTAL, HealthState.INTERNET_UNREACHABLE,
                    HealthState.DNS_FAILURE, HealthState.LINK_DOWN, HealthState.NO_IP}
        if wifi.state not in failures:
            self.failures = 0
            return
        return self.confirmed_failure(wifi, now)

    def confirmed_failure(self, wifi, now):
        """Consume one trusted failed sample, never an unverified routing assumption."""
        self.failures += 1
        if self.failures < 3:
            return
        self.attempts = [stamp for stamp in self.attempts if now - stamp < 600]
        if (len(self.attempts) >= 2
                or self.attempts and now - self.attempts[-1] < 180):
            return
        self.attempts.append(now)
        self.log("有线正常，维护 SNNU 无线备用链路（限定无线接口）")
        result = self.repair(wifi)
        repair = getattr(result, "repair", None)
        if (self.reset is not None and not getattr(result, "ok", False)
                and getattr(repair, "auth_ok", False) is True
                and getattr(repair, "network_ok", None) is False):
            renewed = self.reset(wifi)
            if renewed is not None:
                result = renewed
        self.log("无线备用维护结果：%s" % (getattr(result, "detail", "") or "等待独立验证"))
        return result
