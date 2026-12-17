"""Temporarily disable the Windows manual proxy with ownership checks."""
import json

from campus_install import atomic_json
from campus_proxy_compat import local_proxy_endpoint


class ManualProxyGuard:
    def __init__(self, journal, snapshot, toggle, probe, application_online, log):
        self.path = journal
        self.snapshot = snapshot
        self.toggle = toggle
        self.probe = probe
        self.application_online = application_online
        self.log = log
        self._key = None
        self._samples = 0

    def tick(self, *, allowed):
        current = self.snapshot()
        recorded = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        before = recorded.get("before")
        if before is not None:
            disabled = dict(before, ProxyEnable=dict(before["ProxyEnable"], value=0))
            if current != disabled:
                self._clear()
                self.log("代理设置已变更，结束临时关闭记录")
                return "settings_changed"
            endpoint = local_proxy_endpoint(before)
            if allowed and not self._ready(("restore", endpoint), self.probe(endpoint)):
                return "temporarily_disabled"
            if self.snapshot() != disabled:
                return "settings_changed"
            self.toggle(before["ProxyEnable"]["value"])
            self._clear()
            self.log("已还原 Windows 系统代理开关")
            return "restored"

        endpoint = local_proxy_endpoint(current)
        if not endpoint:
            return "unsupported" if current.get("AutoConfigURL", {}).get("value") else "inactive"
        health = self.probe(endpoint)
        if health or not allowed or not self._ready(("disable", current), not health):
            if health or not allowed:
                self.interrupt()
            return "healthy" if health else "unavailable"
        if self.snapshot() != current:
            return "settings_changed"
        atomic_json(self.path, {"before": current})
        self.toggle(0)
        if self.application_online():
            self.log("直连复核通过，Windows 系统代理已临时关闭")
            return "temporarily_disabled"
        disabled = dict(current, ProxyEnable=dict(current["ProxyEnable"], value=0))
        if self.snapshot() == disabled:
            self.toggle(current["ProxyEnable"]["value"])
            self._clear()
        return "unavailable"

    def interrupt(self):
        self._key, self._samples = None, 0

    def _ready(self, key, success):
        if not success or key != self._key:
            self._key, self._samples = key, 0
        self._samples += int(bool(success))
        return self._samples >= 3

    def _clear(self):
        atomic_json(self.path, {})
        self._key, self._samples = None, 0
