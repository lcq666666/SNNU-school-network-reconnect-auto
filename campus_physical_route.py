"""Observe the physical default route underneath the known Meta split tunnel."""
from types import SimpleNamespace

from tools import netdiag


def physical_default(report, tunnel_index, family):
    adapters = {a.if_index: a for a in report.adapters}
    tunnel = adapters.get(tunnel_index)
    if (not tunnel or tunnel.virtual is not True
            or tunnel.description.casefold() != "meta tunnel"):
        return None
    best = {}
    prefix = {"IPv4": "0.0.0.0/0", "IPv6": "::/0"}[family]
    for row in report.default_routes:
        if row.get("destination_prefix") != prefix:
            continue
        idx = row.get("if_index")
        adapter = adapters.get(idx)
        if (not adapter or adapter.virtual is not False
                or adapter.category not in ("physical-wifi", "physical-ethernet")):
            return None
        if adapter.status.casefold() != "up":
            continue
        cost = row.get("route_metric"), row.get("interface_metric")
        if any(type(v) is not int or v < 0 for v in cost):
            return None
        best[idx] = min(best.get(idx, float("inf")), sum(cost))
    winners = [idx for idx in best if best[idx] == min(best.values())]
    return winners[0] if len(winners) == 1 else None


class PhysicalObserver:
    def __init__(self, observer, runner):
        self.observer = observer
        self.runner = runner
        self.physical = set()
        self.tunneled = False

    def route_lookup(self, target):
        from campus_route_guard import EGRESS_TARGET_V4, EGRESS_TARGET_V6
        info = self.observer.route_lookup(target)
        idx = getattr(info, "if_index", None)
        if (not idx or idx in self.physical
                or target not in (EGRESS_TARGET_V4, EGRESS_TARGET_V6)):
            return info
        try:
            report = netdiag.collect_health(self.runner)
            family = "IPv6" if ":" in target else "IPv4"
            winner = physical_default(report, idx, family)
        except (ValueError, RuntimeError, OSError):
            return info
        if winner is None:
            return info
        self.tunneled = True
        return SimpleNamespace(if_index=winner, source_ip=None, error=None)


def portal_route_kind(route_if_index, wifi_if_index, adapters):
    """Classify the OS route to the Portal for gate 1 (2026-12-27 ruling).

    "wifi"   route already leaves via the Wi-Fi interface (bypass works);
    "tunnel" route leaves via a virtual/TUN adapter: not a deadlock any
             more, because every Portal request below is interface-bound
             to Wi-Fi (IP_UNICAST_IF + source IP) and identity-checked;
    "other"  route leaves via another physical interface (e.g. healthy
             Ethernet): automatic Wi-Fi re-login stays forbidden;
    "unknown" route or adapter cannot be classified: fail closed.
    """
    if route_if_index is None or wifi_if_index is None:
        return "unknown"
    if route_if_index == wifi_if_index:
        return "wifi"
    for adapter in adapters or ():
        if getattr(adapter, "if_index", None) == route_if_index:
            if getattr(adapter, "virtual", None) is True:
                return "tunnel"
            if getattr(adapter, "virtual", None) is False:
                return "other"
            return "unknown"
    return "unknown"
