"""企业微信窗口枚举与只读截取（不注入、不发送任何输入）。"""
import ctypes
import os
import re
import time

import psutil
import win32gui
import win32process
import win32ui
from PIL import Image

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

IGNORE_CLASSES = {
    "IME", "tooltips_class32", "TitleBarWindow", "PerryShadowWnd", "MSCTFIME UI",
    "GDI+ Hook Window Class", "WeWorkWindow", "SearchResultWindow2", "SnapshotWnd",
    "WXworkWindow - SnapshotToolbarWindow", "WeWorkNewTipsWindow",
    "Tencent.WXWork.WedocHostWindow", "Tencent.WXWork.PreloadHostWindow2",
    "BrowserWindow", "OpenAPIWebViewWindow", "OpenapiWebviewWarningTips",
    "ConversationDocNoticeWindow", "WebViewInitialHostWindowClassName",
    "Thread Task Window", "SystemEventMonitorWindow", "Device Monitor Window",
    "WeworkAppBarWin",
}


_pids_cache = {"t": 0.0, "pids": set()}


def wxwork_pids():
    """WXWork.exe 的 PID 集合；缓存 3 秒（psutil 全进程扫描约 60ms/次，不宜每帧调用）。"""
    now = time.time()
    if now - _pids_cache["t"] > 3.0:
        _pids_cache["pids"] = {p.pid for p in psutil.process_iter(["name"]) if (p.info["name"] or "").lower() == "wxwork.exe"}
        _pids_cache["t"] = now
    return set(_pids_cache["pids"])


def visible_windows(pids):
    out = []

    def cb(hwnd, _):
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid in pids and win32gui.IsWindowVisible(hwnd):
                out.append(dict(hwnd=hwnd, pid=pid, cls=win32gui.GetClassName(hwnd),
                                rect=win32gui.GetWindowRect(hwnd)))
        except Exception:
            pass

    win32gui.EnumWindows(cb, None)
    return out


def find_main():
    best = None
    for w in visible_windows(wxwork_pids()):
        l, t, r, b = w["rect"]
        if w["cls"] == "WeWorkWindow" and (r - l) > 500 and (b - t) > 400:
            if best is None or (r - l) * (b - t) > (best["rect"][2] - best["rect"][0]) * (best["rect"][3] - best["rect"][1]):
                best = w
    return best


def printwindow(hwnd):
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0 or w > 2600 or h > 2200:
        return None
    hdc = win32gui.GetWindowDC(hwnd)
    src = win32ui.CreateDCFromHandle(hdc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src, w, h)
    mem.SelectObject(bmp)
    ok = ctypes.windll.user32.PrintWindow(hwnd, mem.GetSafeHdc(), 2)
    info = bmp.GetInfo()
    bits = bmp.GetBitmapBits(True)
    img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1).copy()
    win32gui.DeleteObject(bmp.GetHandle())
    mem.DeleteDC()
    src.DeleteDC()
    win32gui.ReleaseDC(hwnd, hdc)
    return img if ok else None


def is_foreground_wecom(fg, main_hwnd):
    if not fg:
        return False
    try:
        root = win32gui.GetAncestor(fg, 3)  # GA_ROOTOWNER
        return root == main_hwnd or fg == main_hwnd
    except Exception:
        return False


def account_for_pid(pid):
    """从进程打开的文件句柄识别该 WXWork 进程登录的个人账号。返回 (account_id, data_dir)。

    主进程还会打开企业公共目录（<orgid>\\Data），所以收集全部候选后优先选含 session.db
    与 message.db 的那个账号目录。
    """
    cands = []
    try:
        for f in psutil.Process(pid).open_files():
            m = re.search(r"[\\/]WXWork[\\/](\d+)[\\/]Data[\\/]", f.path, re.I)
            if m:
                item = (m.group(1), f.path[:m.end()].rstrip("\\/"))
                if item not in cands:
                    cands.append(item)
    except Exception:
        pass
    for acct, data_dir in cands:
        try:
            if (os.path.exists(os.path.join(data_dir, "session.db"))
                    and os.path.exists(os.path.join(data_dir, "message.db"))):
                return acct, data_dir
        except OSError:
            pass
    return cands[0] if cands else (None, None)
