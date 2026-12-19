"""Local setup through Microsoft's signed Autologon utility."""
from __future__ import annotations

import ctypes
import io
import json
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path

from campus_install import data_directory

WINLOGON = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon"
AUTOLOGON_URL = "https://download.sysinternals.com/files/AutoLogon.zip"
MAX_AUTOLOGON_BYTES = 3 * 1024 * 1024


def _split_rdns(subject: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False
    for ch in subject:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch == '"':
            in_quotes = not in_quotes
            buf.append(ch)
        elif ch == "," and not in_quotes:
            token = "".join(buf).strip()
            if token:
                parts.append(token)
            buf = []
        else:
            buf.append(ch)
    token = "".join(buf).strip()
    if token:
        parts.append(token)
    return parts


def _has_microsoft_org_rdn(subject: object) -> bool:
    if not isinstance(subject, str) or not subject.strip():
        return False
    org_values: list[str] = []
    for token in _split_rdns(subject):
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        key = key.strip().upper()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        if key == "O":
            org_values.append(value)
    return org_values == ["Microsoft Corporation"]


def autologon_ready():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, WINLOGON) as key:
            enabled = winreg.QueryValueEx(key, "AutoAdminLogon")[0]
            username = winreg.QueryValueEx(key, "DefaultUserName")[0]
        return enabled == "1" and username.lower() == os.environ.get("USERNAME", "").lower()
    except OSError:
        return False


def lock_after_boot():
    # A slow Windows boot must still lock the automatically opened user session.
    return bool(ctypes.WinDLL("user32").LockWorkStation())


def prepare_autologon(session):
    response = session.get(AUTOLOGON_URL, timeout=(5, 30), stream=True)
    payload = bytearray()
    try:
        if response.status_code != 200:
            raise OSError("微软自动登录工具下载失败")
        length_header = (getattr(response, "headers", None) or {}).get("Content-Length")
        if length_header is not None and str(length_header).strip().isdigit():
            if int(str(length_header).strip()) > MAX_AUTOLOGON_BYTES:
                raise OSError("微软自动登录工具下载失败")
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            if len(payload) + len(chunk) > MAX_AUTOLOGON_BYTES:
                raise OSError("微软自动登录工具下载失败")
            payload.extend(chunk)
    finally:
        response.close()
    directory = data_directory() / "tools"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "Autologon64.exe"
    temp_fd, temp_name = tempfile.mkstemp(dir=directory, prefix=".autologon-", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, "wb") as handle:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                entry = archive.getinfo("Autologon64.exe")
                if entry.file_size > MAX_AUTOLOGON_BYTES:
                    raise ValueError("微软自动登录工具文件大小异常")
                written = 0
                with archive.open(entry) as src:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_AUTOLOGON_BYTES:
                            raise ValueError("微软自动登录工具文件大小异常")
                        handle.write(chunk)
        literal = str(temp_path).replace("'", "''")
        # Some Windows PowerShell 5 installations preload this type data twice.
        # Remove only that child process's formatting metadata before module autoload.
        script = ("Remove-TypeData -TypeName System.Security.AccessControl.ObjectSecurity "
                  "-ErrorAction SilentlyContinue; "
                  "$signature = Get-AuthenticodeSignature -LiteralPath '" + literal + "'; "
                  "[pscustomobject]@{Status=$signature.Status.ToString(); "
                  "Signer=$signature.SignerCertificate.Subject} | ConvertTo-Json -Compress")
        environment = os.environ.copy()
        environment.pop("PSModulePath", None)
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                capture_output=True, timeout=20, check=True, env=environment,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        signature = json.loads(result.stdout.decode("utf-8-sig"))
        if signature.get("Status") != "Valid" or not _has_microsoft_org_rdn(signature.get("Signer")):
            raise ValueError("微软自动登录工具数字签名校验失败")
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def setup_dialog():
    import requests
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    root.withdraw()
    try:
        if not messagebox.askyesno(
                "重启恢复设置", "将下载并打开微软官方 Autologon 工具。\n"
                "请在该工具中输入 Windows 账户密码并启用自动登录。\n"
                "密码保存在本机 LSA 机密中，管理员仍可能读取。\n"
                "三层恢复启用后，助手在开机自启时锁定屏幕。是否继续？", parent=root):
            return
        with requests.Session() as session:
            try:
                target = prepare_autologon(session)
            except (OSError, requests.RequestException):
                session.trust_env = False
                target = prepare_autologon(session)
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", str(target), None, None, 1)
        if result <= 32:
            raise OSError("微软自动登录工具未启动")
    except Exception as exc:
        messagebox.showerror("设置未完成", str(exc), parent=root)
    finally:
        root.destroy()
