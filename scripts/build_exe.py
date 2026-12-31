"""Build WeComPeek.exe with PyInstaller (run from anywhere, uses paths relative to the repo)."""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")


def main():
    if not shutil.which("pyinstaller") and not __import__("importlib").util.find_spec("PyInstaller"):
        sys.exit("PyInstaller not installed:  pip install pyinstaller")
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--name", "WeComPeek", "--icon", os.path.join(APP, "icon.ico"),
        "--paths", APP,
        "--add-data", os.path.join(APP, "icon.ico") + ";.",
        "--add-data", os.path.join(APP, "icon.png") + ";.",
        "--collect-all", "rapidocr_onnxruntime",
        "--collect-all", "onnxruntime",
        "--hidden-import", "pystray._win32",
        "--collect-submodules", "pystray._util",
        "--workpath", os.path.join(ROOT, "build", "pyi"),
        "--distpath", os.path.join(ROOT, "dist"),
        "--specpath", os.path.join(ROOT, "build"),
        os.path.join(APP, "wecom_peek.py"),
    ]
    print(" ".join(cmd))
    raise SystemExit(subprocess.call(cmd, cwd=ROOT))


if __name__ == "__main__":
    main()
