# -*- coding: utf-8 -*-
"""受控构建脚本（F22）。

用法::

    .venv/Scripts/python.exe tools/build_release.py            # 测试 + ruff + 打包
    .venv/Scripts/python.exe tools/build_release.py --skip-checks

步骤：

1. 运行离线测试与 ``ruff``（``--skip-checks`` 可跳过，CI 中分别单独执行）；
2. 生成 Windows 版本资源文件（版本 + commit）；
3. 按 ``CampusReconnect.spec`` 调用 PyInstaller 构建 ``dist/CampusReconnect.exe``；
4. 启动打包后的 EXE，确认能打开仪表盘（无凭据、无网络）；
5. 写出 ``dist/build_info.json`` 与 ``dist/CampusReconnect.exe.sha256``（含大小）。

安全约定：不注入用户凭据，不上传日志 / 配置；只产出可核对的校验清单。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools import build_info  # noqa: E402

DIST_DIR = PROJECT_ROOT / "dist"
EXE_NAME = "CampusReconnect.exe"
OCR_EXE_NAME = "CampusReconnectOCR.exe"
ONEDIR_DIST_DIR = PROJECT_ROOT / "build" / "onedir-dist"
ONEDIR_EXE = ONEDIR_DIST_DIR / "CampusReconnect" / EXE_NAME


def _ensure_utf8_stdio() -> None:
    """把 stdout/stderr 重配为 UTF-8（Windows 控制台默认 cp1252）。

    V0.6.1：构建脚本打印中文失败信息（“测试 / 静态检查未通过……”）
    时，cp1252 控制台上 print 直接报 UnicodeEncodeError，构建日志
    被异常截断。开篇重配后中文正常输出；失败仍返回非 0。
    无 reconfigure 的流（如 StringIO）直接跳过，不报错。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _run(args, **kwargs) -> int:
    print("+", " ".join(str(a) for a in args))
    return subprocess.run(args, cwd=str(PROJECT_ROOT), check=False, **kwargs).returncode


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_checks() -> int:
    """运行离线测试与静态检查（任一失败返回非 0）。"""
    # Match the repository's documented Tk stress-test invocation. Automatic GC
    # during threaded Tk fixtures can leave pytest hanging after its summary.
    check = "import gc; gc.disable(); import pytest, sys; sys.exit(pytest.main())"
    if _run([sys.executable, "-c", check]) != 0:
        return 1
    return _run([sys.executable, "-m", "ruff", "check", "."])


def run_pyinstaller(onedir: bool = False) -> int:
    """Build the portable executable or installed onedir package."""
    spec = PROJECT_ROOT / "CampusReconnect.spec"
    flavor = "onedir" if onedir else "onefile"
    output = ONEDIR_DIST_DIR if onedir else DIST_DIR
    work = PROJECT_ROOT / "build" / ("pyinstaller-" + flavor)
    environment = os.environ.copy()
    if onedir:
        environment["CAMPUSRECONNECT_ONEDIR"] = "1"
    else:
        environment.pop("CAMPUSRECONNECT_ONEDIR", None)
    return _run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                 "--distpath", str(output), "--workpath", str(work), str(spec)],
                env=environment)


def build_ocr_extension() -> int:
    """Build the optional OCR helper separately from the main program."""
    output = DIST_DIR
    work = PROJECT_ROOT / "build" / "pyinstaller-ocr-extension"
    spec = PROJECT_ROOT / "CampusReconnectOCR.spec"
    return _run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                 "--distpath", str(output), "--workpath", str(work), str(spec)],
                env=os.environ.copy())


def write_ocr_manifest() -> int:
    helper = DIST_DIR / OCR_EXE_NAME
    if not helper.is_file():
        print("OCR 扩展构建未生成：", helper)
        return 1
    digest = _sha256(helper)
    (DIST_DIR / (OCR_EXE_NAME + ".sha256")).write_text(
        "%s  %s\nsize=%d\n" % (digest, helper.name, helper.stat().st_size),
        encoding="utf-8")
    print("OCR 扩展 SHA256 %s" % digest)
    return 0


def check_packaged_startup(executable: Path | None = None) -> int:
    """Verify an actual packaged EXE; a failed self-check blocks release."""
    executable = Path(executable) if executable is not None else DIST_DIR / EXE_NAME
    with tempfile.TemporaryDirectory(prefix="campus-startup-") as directory:
        report = Path(directory) / "result.txt"
        try:
            code = _run([str(executable), "--startup-check", str(report)],
                        timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print("EXE 启动自检失败：", exc)
            return 1
        result = report.read_text(encoding="utf-8").strip() if report.is_file() else ""
        if code != 0 or result != "ok":
            print("EXE 启动自检失败（退出码 %s）：%s" % (code, result or "无自检报告"))
            return 1
    print("EXE 启动自检通过：仪表盘已打开。")
    return 0


def write_manifest() -> Path:
    """写出构建元数据与 exe 校验文件。"""
    exe = DIST_DIR / EXE_NAME
    build_info.write_build_info(DIST_DIR)
    if exe.is_file():
        digest = _sha256(exe)
        size = exe.stat().st_size
        (DIST_DIR / (EXE_NAME + ".sha256")).write_text(
            "%s  %s\nsize=%d\n" % (digest, EXE_NAME, size), encoding="utf-8")
        print("SHA256 %s  %s (%d 字节)" % (digest, EXE_NAME, size))
    else:
        print("警告：未找到 %s，仅写出 build_info.json" % exe)
    return DIST_DIR / "build_info.json"


def stage_install_manifest(manifest: Path) -> None:
    install_manifest = ONEDIR_EXE.parent / "build_info.json"
    install_manifest.write_bytes(manifest.read_bytes())
    if install_manifest.read_bytes() != manifest.read_bytes():
        raise RuntimeError("安装包版本信息与发布元数据不一致")


def build_installer(require_installer: bool = False) -> int:
    """Build the standard installer when Inno Setup is available.

    Local source builds may not have ISCC installed; Windows release CI
    installs it and treats a missing compiler as a hard failure there.
    """
    from tools.build_installer import build
    version = build_info.build_metadata()["version"]
    try:
        installer = build(version)
    except (OSError, subprocess.CalledProcessError) as exc:
        print("安装包构建失败：", exc)
        return 1
    if installer is None:
        if require_installer:
            print("未找到 ISCC.exe，当前构建要求必须生成安装包。")
            return 1
        print("未找到 ISCC.exe，跳过本机构建安装包")
        return 0
    if not installer.is_file():
        print("安装包构建未生成：", installer)
        return 1
    digest = _sha256(installer)
    (DIST_DIR / "CampusReconnectSetup.exe.sha256").write_text(
        "%s  %s\nsize=%d\n" % (digest, installer.name, installer.stat().st_size),
        encoding="utf-8")
    print("安装包 SHA256 %s" % digest)
    return 0


def main(argv=None) -> int:
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="CampusReconnect 受控构建")
    parser.add_argument("--skip-checks", action="store_true",
                        help="跳过测试与 ruff（CI 中单独执行时使用）")
    parser.add_argument("--require-installer", action="store_true",
                        help="缺少 ISCC.exe 时视为构建失败（发布 CI 使用）")
    args = parser.parse_args(argv)

    if not args.skip_checks:
        code = build_checks()
        if code != 0:
            print("测试 / 静态检查未通过，终止构建。")
            return code

    version_file = build_info.write_version_file(PROJECT_ROOT / "build" / "version_info.txt")
    print("版本资源：", version_file)

    code = run_pyinstaller()
    if code != 0:
        return code
    code = check_packaged_startup()
    if code != 0:
        return code
    code = run_pyinstaller(onedir=True)
    if code != 0:
        return code
    if not ONEDIR_EXE.is_file():
        print("目录式安装包构建未生成：", ONEDIR_EXE)
        return 1
    code = build_ocr_extension()
    if code != 0:
        return code
    code = write_ocr_manifest()
    if code != 0:
        return code
    manifest = write_manifest()
    stage_install_manifest(manifest)
    code = check_packaged_startup(ONEDIR_EXE)
    if code != 0:
        return code
    code = build_installer(require_installer=args.require_installer)
    if code != 0:
        return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
