from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import urllib.error
import urllib.request

from campus_core import __version__

REPOSITORY = "lcq666666/SNNU-school-network-reconnect-auto"
MAX_BYTES = 220 * 1024 * 1024


def helper_path() -> Path | None:
    import sys
    if not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable).with_name("CampusReconnectOCR.exe")


def _url(name: str) -> str:
    return f"https://github.com/{REPOSITORY}/releases/download/v{__version__}/{name}"


def _download(url: str, limit: int) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "CampusReconnect"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("OCR 扩展超过大小限制")
    return data


def ensure_helper() -> Path | None:
    target = helper_path()
    if target is None:
        return None
    if target.is_file():
        return target
    try:
        digest_text = _download(_url("CampusReconnectOCR.exe.sha256"), 4096).decode("ascii")
        expected = digest_text.split()[0].lower()
        if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            return None
        payload = _download(_url("CampusReconnectOCR.exe"), MAX_BYTES)
        if hashlib.sha256(payload).hexdigest() != expected:
            return None
        fd, temp = tempfile.mkstemp(prefix="CampusReconnectOCR.", suffix=".tmp",
                                    dir=target.parent)
        os.close(fd)
        temp_path = Path(temp)
        try:
            temp_path.write_bytes(payload)
            os.replace(temp_path, target)
        finally:
            temp_path.unlink(missing_ok=True)
        return target if target.is_file() else None
    except (OSError, ValueError, UnicodeError, urllib.error.URLError):
        return None
