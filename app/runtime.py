"""运行时路径、设置与日志（源码运行 / PyInstaller 打包通用）。"""
import json
import os
import sys
import threading
import time

FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    BOOT_DIR = os.path.dirname(os.path.abspath(sys.executable))          # exe 所在目录
    RES_DIR = getattr(sys, "_MEIPASS", BOOT_DIR)                         # 打包内的只读资源目录
else:
    BOOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 项目根
    RES_DIR = os.path.dirname(os.path.abspath(__file__))                 # app/

DATA_DIR = os.path.join(BOOT_DIR, "data")
WORKROOT = os.path.join(DATA_DIR, "work")
KEYSTORE = os.path.join(DATA_DIR, "key_store.json")
SETTINGS_PATH = os.path.join(DATA_DIR, "settings.json")
LOG_PATH = os.path.join(DATA_DIR, "app.log")

DEFAULT_SETTINGS = dict(dwell=0.35, card_w=600, card_scale=1.0, show_preview=True, autostart=False)

_lock = threading.Lock()


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            s.update(json.load(f) or {})
    except Exception:
        pass
    return s


def save_settings(s):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log("save_settings error", repr(e))


def log(*a):
    line = time.strftime("%H:%M:%S") + " " + " ".join(str(x) for x in a)
    with _lock:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
        try:
            if sys.stdout is not None:
                print(line, flush=True)
        except Exception:
            pass


def trim_log(max_bytes=1_500_000):
    try:
        if os.path.getsize(LOG_PATH) > max_bytes:
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except OSError:
        pass


def resource_path(name):
    """读取随程序分发的资源（源码模式在 app/，打包后在 _MEIPASS）。"""
    for base in (RES_DIR, os.path.dirname(os.path.abspath(__file__))):
        p = os.path.join(base, name)
        if os.path.exists(p):
            return p
    return os.path.join(RES_DIR, name)
