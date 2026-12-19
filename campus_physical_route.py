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
