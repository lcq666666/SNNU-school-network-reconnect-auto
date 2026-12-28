"""Debounce gate for switching to a saved backup Wi-Fi network.

Pure logic only: no I/O, no credentials.  Candidates themselves come from
``campus_saved_wifi`` (Windows-saved profiles only, campus SSID excluded);
this module only decides *whether* a backup episode may start or a return
to campus may be attempted:

- the feature switch defaults on, but an empty enabled backup list (or a
  list whose entries are all disabled) means no action at all;
- entering backup needs consecutive campus failures (default 3), unless
  the recovery controller has parked the incident, which already implies
  repeated blocked recovery rounds;
- backup transitions are rate limited to at most one episode per
  15 minutes by default (configurable upward only), covering both
  entering backup and returning to campus.  Rolling back to the original
  SSID after a failed candidate inside the same episode is not a new
  episode and is not gated here.

Wired egress switching keeps its existing ``LifelineRoutePolicy``
debounce (consecutive failed-egress samples, stable wired samples) and
does not depend on the backup Wi-Fi list.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from campus_saved_wifi import enabled_profiles

DEFAULT_SWITCH_INTERVAL = 900.0
MIN_SWITCH_INTERVAL = 900.0
MAX_SWITCH_INTERVAL = 86400.0
DEFAULT_FAILURE_THRESHOLD = 3
# Failure notes closer together than this are the same observation round
# (several call sites can report one tick); they count once.
FAILURE_DEDUPE_SECONDS = 5.0


def backup_network_enabled(cfg) -> bool:
    """Feature switch: default on, explicit ``False`` (or junk) turns it off."""
    if not isinstance(cfg, dict):
        return False
    return cfg.get("backup_network_enabled", True) is True


def switch_interval(cfg) -> float:
    """Minimum seconds between backup transitions; never below 15 minutes."""
    try:
        value = cfg.get("backup_network_switch_interval", DEFAULT_SWITCH_INTERVAL)
        if isinstance(value, bool):
            return DEFAULT_SWITCH_INTERVAL
        return max(MIN_SWITCH_INTERVAL, min(MAX_SWITCH_INTERVAL, float(value)))
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_SWITCH_INTERVAL


def failure_threshold(cfg) -> int:
    """Consecutive campus failures required before entering backup."""
    try:
        value = cfg.get("backup_network_failure_threshold", DEFAULT_FAILURE_THRESHOLD)
        if isinstance(value, bool):
            return DEFAULT_FAILURE_THRESHOLD
        return max(2, min(10, int(value)))
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_FAILURE_THRESHOLD


@dataclass(frozen=True)
class BackupDecision:
    allowed: bool
    reason: str
    retry_at: Optional[float] = None


class BackupNetworkGate:
    """Stateful debounce for backup-Wi-Fi enter/return transitions."""

    def __init__(self):
        self.consecutive_failures = 0
        self.last_failure_at = None
        self.last_switch_at = None
        self.active_backup = None

    def note_failure(self, now, *, parked=False, threshold=DEFAULT_FAILURE_THRESHOLD):
        """Record one campus failure observation; parked satisfies the threshold."""
        now = float(now)
        if parked:
            self.consecutive_failures = max(self.consecutive_failures, int(threshold))
            self.last_failure_at = now
            return self.consecutive_failures
        if (self.last_failure_at is not None
                and 0 <= now - self.last_failure_at < FAILURE_DEDUPE_SECONDS):
            return self.consecutive_failures
        self.consecutive_failures += 1
        self.last_failure_at = now
        return self.consecutive_failures

    def note_recovered(self):
        self.consecutive_failures = 0
        self.last_failure_at = None

    def _interval_block(self, cfg, now):
        if self.last_switch_at is None:
            return None
        retry_at = self.last_switch_at + switch_interval(cfg)
        if now < retry_at:
            return BackupDecision(
                False,
                "备用网络切换限频：%.0f 秒内至多一次，%.0f 秒后可再切换"
                % (switch_interval(cfg), retry_at - now),
                retry_at=retry_at)
        return None

    def can_enter(self, cfg, now, *, parked=False):
        """May a backup episode start now?  Empty list means never."""
        now = float(now)
        if not backup_network_enabled(cfg):
            return BackupDecision(False, "备用网络切换已关闭")
        if not enabled_profiles(cfg):
            return BackupDecision(False, "未配置已启用的备用 Wi-Fi，不切换")
        threshold = failure_threshold(cfg)
        if not parked and self.consecutive_failures < threshold:
            return BackupDecision(
                False,
                "校园网连续失败 %d/%d 次，未达备用切换阈值"
                % (self.consecutive_failures, threshold),
                retry_at=now + 30.0)
        blocked = self._interval_block(cfg, now)
        if blocked is not None:
            return blocked
        return BackupDecision(True, "停放后切备用网络" if parked else "校园网连续失败达阈值")

    def can_return(self, cfg, now):
        """May we switch back to campus from a backup network now?"""
        now = float(now)
        if not backup_network_enabled(cfg):
            return BackupDecision(False, "备用网络切换已关闭，保持当前网络")
        blocked = self._interval_block(cfg, now)
        if blocked is not None:
            return blocked
        return BackupDecision(True, "校园网已恢复，可切回")

    def note_attempt(self, now):
        """Consume this episode's switch slot (first real SSID change)."""
        self.last_switch_at = float(now)

    def note_active(self, target, now=None):
        """Backup is the verified egress; ``now`` set only if we switched to it."""
        self.active_backup = target
        if now is not None:
            self.last_switch_at = float(now)
        self.note_recovered()

    def note_returned(self, now):
        self.active_backup = None
        self.last_switch_at = float(now)
        self.note_recovered()
