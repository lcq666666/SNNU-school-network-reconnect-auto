"""Guard voluntary changes of a healthy path, including return from backup Wi-Fi."""
import time


def quiet_probe(probe, sample):
    if probe is None or probe.error or sample is None:
        return False
    pids, client, service, extra, udp = sample
    if client > 1 or service > 1 or extra or udp > 1:
        return False
    names = {row["pid"]: row["process_name"].casefold().removesuffix(".exe")
             for row in probe.clients}
    if not pids.issubset(names):
        return False
    # Background TLS sockets are common while idle. Unknown owners, secondary
    # channels and additional UDP endpoints must not authorize failback.
    client_443 = service_443 = other_443 = 0
    for row in probe.ports:
        if row.get("state") != "Established":
            continue
        name = names.get(row.get("pid"))
        if name not in ("gameviewer", "gameviewerlauncher", "gameviewerserver",
                        "tailscaled") or row.get("remote_port") != 443:
            return False
        if name in ("gameviewer", "gameviewerlauncher"):
            client_443 += 1
        elif name == "gameviewerserver":
            service_443 += 1
        else:
            other_443 += 1
    if client_443 > 1 or service_443 > 1 or other_443 > 1:
        return False
    if len(probe.udp_endpoints) > 1:
        return False
    for row in probe.udp_endpoints:
        owner = names.get(row.get("pid"))
        if owner not in ("gameviewer", "gameviewerserver",
                         "tailscaled", "teamviewer_service"):
            return False
        remote = str(row.get("remote_address") or "").strip()
        if remote not in ("", "*", "0.0.0.0", "::"):
            return False
        if row.get("remote_port") not in (None, 0, "0", ""):
            return False
    return True


def safe_return(app, *, clock=time.monotonic):
    from campus_uu_watch import evidence

    now = clock()
    guard = getattr(app, "remote", None)
    cfg = app.get_config()
    quiet = False
    try:
        if guard and cfg.get("remote_guard") and not app._cancelled():
            status = guard.status()
            if status.at is not None and 0 <= now - status.at <= max(15, 2 * cfg.get("remote_probe_interval", 30)):
                quiet = quiet_probe(guard.last_probe, evidence())
    except Exception:
        quiet = False
    previous = getattr(app, "_route_idle_sample", None)
    if not quiet or previous is None or not 0 <= now - previous < 65:
        app._route_idle_since = now
    app._route_idle_sample = now if quiet else None
    return quiet and now - app._route_idle_since >= 60
