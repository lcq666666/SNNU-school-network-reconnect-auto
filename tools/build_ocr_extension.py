from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
SPEC = ROOT / "CampusReconnectOCR.spec"
DIST = ROOT / "dist" / "ocr-extension"
WORK = ROOT / "build" / "pyinstaller-ocr-extension"

def main():
    return subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm",
                           "--clean", "--distpath", str(DIST),
                           "--workpath", str(WORK), str(SPEC)],
                          cwd=ROOT, check=False).returncode

if __name__ == "__main__":
    raise SystemExit(main())
