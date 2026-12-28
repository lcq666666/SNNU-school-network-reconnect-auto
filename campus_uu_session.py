"""Read-only, role-aware UU telemetry. Never decode or export SLOG contents."""
from dataclasses import dataclass
import json
from pathlib import Path
import time


class UuClientAbsent(ValueError):
    """进程表完整但 UU 客户端确切不在运行（不是采集失败）。"""


@dataclass(frozen=True)
class Sample:
    identity: tuple
    client: int
    service: int
    other: int
    udp: int
    responding: bool
    logs: tuple
    closing: tuple = ()
    pending: bool = False
    channels: tuple = ()


def _markers(root, folder, role, pid):
    directory = root / folder / "log"
    entries = list(directory.iterdir())
    markers = []
    for kind in ("connection", "streamer"):
        matches = [p for p in entries if p.name.startswith(f"{kind}_log_{role}_")
                   and p.name.endswith(f"_{pid}.slog")]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous session logs: %s/%s" % (folder, kind))
        stat = matches[0].stat()
        markers.append((matches[0].name, stat.st_size, stat.st_mtime_ns))
    return tuple(markers)


def capture():
    from tools.netdiag import PowerShellRunner
    from campus_uu_watch import evidence
    info = {}
    pids, client, service, other, udp = evidence(details=info)
    if not pids:
        # R08：evidence() 已校验进程表/连接表完整，客户端缺席是
        # 确切的“未连接”，不是 UNKNOWN；旧实现与采集失败混同，
        # UU 已安装但未运行时状态永久待确认、恢复链永不启动。
        raise UuClientAbsent("UU client process absent")
    if len(pids) != 1 or len(info["servers"]) != 1 or not info["tcp"]:
        raise ValueError("incomplete UU sample: pids=%d servers=%d tcp=%s" % (len(pids), len(info["servers"]), bool(info["tcp"])))
    pid, server = next(iter(pids)), next(iter(info["servers"]))
    rc, output, _ = PowerShellRunner(timeout=4).run(
        "uu_window", f"Get-Process -Id {pid} -ErrorAction Stop | "
        "Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object Id,Path,Responding | ConvertTo-Json -Compress")
    try:
        row = json.loads(output)
    except ValueError:
        raise ValueError("uu window json invalid rc=%s" % rc)
    if (rc or row["Id"] != pid or type(row["Responding"]) is not bool
            or not row["Path"]):
        raise ValueError("unknown window")
    exe = Path(row["Path"])
    if not exe.is_absolute() or exe.name.lower() != "gameviewer.exe" or exe.drive.startswith("\\\\"):
        raise ValueError("unknown executable")
    root = exe.parent.parent / "log"
    logs = (_markers(root, "client", "controller", pid)
            + _markers(root, "server", "controlled", server))
    return Sample((pid, server), client, service, other, udp, row["Responding"], logs,
                  tuple(sorted(info["closing"])), info["pending"], tuple(sorted(info["channels"])))


class SessionMonitor:
    """False permits further checks, None holds, True means stable client TCP only."""
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.reset()

    def reset(self):
        self.last = self.previous = self.up = self.quiet = self.closing_since = None
        self.count = 0
        self.detail = "等待可靠样本"

    def observe(self, sample):
        now = self.clock()
        old = self.previous
        if (old is None or old.identity != sample.identity or not 0 <= now - self.last <= 65
                or any(a[0] != b[0] or a[1] > b[1] for a, b in zip(old.logs, sample.logs))):
            self.reset()
            old = None
        self.previous, self.last = sample, now
        self.detail = ""
        if not sample.closing:
            self.closing_since = None
        elif not old or old.closing != sample.closing or self.closing_since is None:
            self.closing_since = now
        if not sample.client or not sample.responding:
            self.up, self.count = None, 0
        else:
            if self.up is None or not old or old.channels != sample.channels:
                self.up, self.count = now, 0
            self.count += 1
        control = old and old.logs[:2] != sample.logs[:2]
        controlled = old and old.logs[2:] != sample.logs[2:]
        if controlled or control or sample.other or sample.service > 1 or sample.udp > 1 or sample.pending:
            self.quiet = None
            self.detail = ("被控通道有活动，保护会话" if controlled else
                           "主控通道有活动，保护会话" if control else "存在其他通道，保护会话")
        elif not sample.responding:
            self.quiet = None
            self.detail = "窗口无响应，疑似卡住，保留进程"
        elif sample.client:
            self.quiet = None
            self.detail = "客户端外连复核中"
        elif sample.service:
            self.quiet = None
            self.detail = "仅服务端后台连接，空闲或被控待确认"
        else:
            if self.quiet is None:
                self.quiet = now
            self.detail = "客户端与服务端均无外连，持续复核"
        if self.closing_since is not None and now - self.closing_since >= 120:
            self.detail += "，连接关闭待处理"
        if self.up is not None and now - self.up >= 90 and self.count >= 3:
            if self.detail == "客户端外连复核中":
                self.detail = "客户端外连持续稳定，操控待确认"
            return True
        return False if self.quiet is not None else None

    def refresh(self, app):
        try:
            sample = capture()
            result = self.observe(sample)
            note = (f"{self.detail}（客户端={sample.client} 服务443={sample.service} "
                    f"其他={sample.other} UDP={sample.udp} 关闭等待={len(sample.closing)}）")
        except UuClientAbsent:
            self.reset()
            self.detail = "UU 客户端未运行"
            note = self.detail
            result = False
        except Exception as exc:
            self.reset()
            self.detail = "采集不完整，保留进程"
            note = f"{self.detail}（{type(exc).__name__}：{str(exc)[:120]}）"
            result = None
        # 同因重复降噪：异常类型轮换（ValueError/TimeoutExpired 等）
        # 不应每轮刷日志；detail 不变且距上次记录不足 300 秒则省略。
        now = time.monotonic()
        if (self.detail != getattr(app, "_uu_sample_detail", None)
                or now - getattr(app, "_uu_sample_note_at", 0.0) >= 300):
            app.log.info("[UU采样] %s", note)
            app._uu_sample_note = note
            app._uu_sample_detail = self.detail
            app._uu_sample_note_at = now
        app._uu_detail = self.detail
        return result

    def ready(self):
        now = self.clock()
        return (self.quiet is not None and now - self.quiet >= 120
                and self.last is not None and 0 <= now - self.last <= 30)


def physical_path(path):
    """Recheck the actual physical default, even under a split tunnel."""
    from campus_physical_route import PhysicalObserver
    from campus_network import NetworkObserver, resolve_roles, _interface_dns
    import campus_reconnect as engine
    from tools import netdiag
    runner = netdiag.PowerShellRunner(timeout=6)
    report = netdiag.collect_health(runner)
    cards = resolve_roles(report, engine._load_adapters_config())
    card = cards.get(path.role)
    if (not card or card.virtual is not False or card.status.lower() != "up"
            or card.if_index != path.interface_index or card.name != path.interface_alias
            or engine._wifi_source_ip(report, card.if_index) != path.source_ip
            or set(_interface_dns(report, card.if_index)) != set(path.dns_servers)):
        return False
    observer = PhysicalObserver(NetworkObserver(runner), runner)
    observer.physical = {x.if_index for x in cards.values() if x and x.virtual is False}
    route = observer.route_lookup("8.8.8.8")
    return (getattr(route, "if_index", None) == path.interface_index
            and not getattr(route, "error", None))
