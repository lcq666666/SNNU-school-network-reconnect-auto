"""Windows-saved Wi-Fi profiles used by the failover list."""
from dataclasses import dataclass
import re


_PROFILE = re.compile(r"^\s*(?:All User Profile|Current User Profile|所有用户配置文件|当前用户配置文件)\s*:\s*(.+)$", re.I)
_VISIBLE = re.compile(r"^\s*SSID\s+\d+\s*:\s*(.*)$", re.I)
_PROFILE_SSID = re.compile(r'^\s*SSID\s*(?:name|名称)\s*:\s*"(.+)"\s*$', re.I)


@dataclass(frozen=True)
class SavedWifi:
    profile: str
    ssid: str


def clean_order(value):
    if not isinstance(value, list):
        return []
    names = (name.strip() for name in value if isinstance(name, str))
    return list(dict.fromkeys(name for name in names if name and len(name) <= 256))


def enabled_profiles(cfg):
    disabled = set(cfg.get("backup_wifi_disabled") or ())
    return [name for name in clean_order(cfg.get("backup_wifi_profiles"))
            if name not in disabled]


def saved_wifi(run, interface=None):
    args = ["netsh", "wlan", "show", "profiles"]
    if interface:
        args.append("interface=" + interface)
    status, output = run(args)
    if status != 0:
        return None
    return clean_order([match.group(1) for line in output.splitlines()
                        if (match := _PROFILE.match(line))])


def visible_wifi(run, interface):
    status, output = run(["netsh", "wlan", "show", "networks", "interface=" + interface])
    if status != 0:
        return None
    return {match.group(1).strip() for line in output.splitlines()
            if (match := _VISIBLE.match(line)) and match.group(1).strip()}


def wifi_candidates(order, profiles, visible, run, interface, campus_ssid):
    available = set(profiles)
    for profile in order:
        if profile not in available or profile == campus_ssid:
            continue
        status, output = run(["netsh", "wlan", "show", "profile",
                              "name=" + profile, "interface=" + interface])
        ssids = {match.group(1) for line in output.splitlines()
                 if (match := _PROFILE_SSID.match(line))}
        if status == 0 and len(ssids) == 1:
            ssid = ssids.pop()
            if ssid != campus_ssid and (visible is None or ssid in visible):
                yield SavedWifi(profile, ssid)
