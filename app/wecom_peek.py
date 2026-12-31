"""WeCom Peek —— 企业微信未读悬停预览（托盘桌面版）。

鼠标悬停企业微信会话列表的未读会话上：停留片刻弹出预览卡片，内容来自本地加密消息库的
只读解密（不点开会话 → 不触发已读）。不注入企业微信、不发送任何输入、不发网络请求。

托盘菜单：状态 / 暂停·恢复预览 / 设置 / 打开数据目录 / 退出。
"""
import ctypes
import os
import re
import sys
import threading
import time
import tkinter as tk

import numpy as np
import win32api
import win32con
import win32gui
from PIL import Image, ImageDraw, ImageGrab

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dbsource  # noqa: E402
import runtime  # noqa: E402
import winutil as wu  # noqa: E402

from rapidocr_onnxruntime import RapidOCR  # noqa: E402

log = runtime.log
CFG = runtime.load_settings()
STYLE = {"v": 1}

latest_row = {"row": None}
latest_lock = threading.Lock()
PAUSED = threading.Event()


# ---------------- 悬停识别（只认鼠标附近这一行的会话名，状态/正文全部来自本地库） ----------------

def detect_list_bounds(shot):
    """从整窗截图探测会话列表列（导航栏 | 列表 | 聊天区 的两条贯穿全高的分隔线）。

    返回 (x0, x1, scale)，scale = 列表列宽 / 240（实测两版界面：150% 时 360px、100% 时 240px 宽）；探测失败返回 None。
    """
    a = np.asarray(shot.convert("RGB")).astype(np.int16)
    h, w, _ = a.shape
    if h < 200 or w < 500:
        return None
    y0, y1 = int(h * 0.25), int(h * 0.92)
    seg = a[y0:y1]
    diff = np.abs(np.diff(seg, axis=1)).sum(axis=2)
    score = (diff > 12).mean(axis=0)
    lines = []
    for c in np.nonzero(score > 0.85)[0].tolist():
        if lines and c - lines[-1][-1] <= 3:
            lines[-1].append(c)
        else:
            lines.append([c])
    centers = [int(round(sum(l) / len(l))) + 1 for l in lines]
    for i, c1 in enumerate(centers):
        if not (0.02 * w <= c1 <= 0.25 * w):
            continue
        for c2 in centers[i + 1:]:
            width = c2 - c1
            if 140 <= width <= 600 and c2 <= 0.5 * w:
                scale = width / 240.0
                if 0.8 <= scale <= 2.5:
                    return c1 + 1, c2 - 1, scale
    return None


_engines = {}


def engine():
    if "row" not in _engines:
        _engines["row"] = RapidOCR(det_limit_type="max", det_limit_side_len=320)
    return _engines["row"]


def bgr(img):
    return np.array(img.convert("RGB"))[:, :, ::-1]


def ocr_boxes(img, use_det=True):
    res, _ = engine()(bgr(img), use_det=use_det, use_cls=False)
    out = []
    for item in res or []:
        if use_det:
            box, text = item[0], item[1]
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            out.append(dict(x0=min(xs), y0=min(ys), x1=max(xs), y1=max(ys), text=str(text).strip()))
        else:
            out.append(dict(x0=0, y0=0, x1=0, y1=0, text=str(item[0]).strip()))
    return [b for b in out if b["text"]]


_bounds_cache = {}


def get_list_bounds(hwnd, shot, win_w, win_h):
    """带缓存的列表列探测：同一窗口尺寸下每 3 秒最多真正做一次分隔线检测（约 35–60ms，其余时刻 0ms）。"""
    key = (win_w, win_h)
    now = time.time()
    ent = _bounds_cache.get(hwnd)
    if ent and ent[0] == key and now - ent[1] < 3.0:
        return ent[2]
    b = detect_list_bounds(shot)
    _bounds_cache[hwnd] = (key, now, b)
    return b


def analyze_strip(shot, cy_win, win_h, scale, lx0, lx1):
    """OCR 列表列内、光标所在高度的一条横带：返回带内文字块（窗口坐标）。

    行内哪段文字是会话名不靠位置猜，而是拿文字去和本地会话表匹配；未读状态也来自数据库。
    """
    bh = int(round(56 * scale))
    bx0, bx1 = max(0, lx0), min(lx1, shot.width - 2)
    by0, by1 = max(0, cy_win - bh), min(win_h, cy_win + bh)
    if bx1 - bx0 < 60 or by1 - by0 < 24:
        return None
    band = shot.crop((bx0, by0, bx1, by1))
    boxes = ocr_boxes(band)
    out = []
    for bx in boxes:
        out.append(dict(text=bx["text"], x0=bx0 + bx["x0"], y0=by0 + bx["y0"], y1=by0 + bx["y1"],
                        cy=by0 + (bx["y0"] + bx["y1"]) / 2.0))
    return dict(boxes=out, cursor_cy=cy_win, scale=scale, geom=dict(x1=lx1))


def analyze_row(main, cx_win, cy_win, shot=None):
    l, t, r, b = main["rect"]
    win_w, win_h = r - l, b - t
    if shot is None:
        shot = wu.printwindow(main["hwnd"])
    if shot is None:
        return None
    bounds = get_list_bounds(main["hwnd"], shot, win_w, win_h)
    if bounds is not None:
        lx0, lx1, scale = bounds
    else:
        lx0, lx1 = int(win_w * 0.06), int(win_w * 0.30)
        try:
            scale = (ctypes.windll.user32.GetDpiForWindow(main["hwnd"]) or 96) / 96.0
        except Exception:
            scale = 1.0
    if not (lx0 - 4 <= cx_win <= lx1 + 4):
        return None
    return analyze_strip(shot, cy_win, win_h, scale, lx0, lx1)


def interpret_boxes(strip, ds):
    """在一横带的 OCR 结果里找出光标所在的会话行。

    1. 按纵向聚成行，取离光标纵向最近的一行；
    2. 行内只认第一行文字（会话名，预览行在下面），拿去和本地会话表匹配，匹配上的就是会话名；
    3. 未读状态/未读数由数据库给出，不依赖红点像素。
    """
    boxes = strip.get("boxes") or []
    if not boxes:
        return None
    s = strip["scale"]
    gap = max(6, int(round(10 * s)))
    clusters = []
    for b in sorted(boxes, key=lambda x: x["y0"]):
        if clusters and b["y0"] <= clusters[-1]["maxy"] + gap:
            clusters[-1]["boxes"].append(b)
            clusters[-1]["maxy"] = max(clusters[-1]["maxy"], b["y1"])
        else:
            clusters.append(dict(boxes=[b], miny=b["y0"], maxy=b["y1"]))
    cur = strip["cursor_cy"]

    def vdist(c):
        if c["miny"] <= cur <= c["maxy"]:
            return 0.0
        return min(abs(cur - c["miny"]), abs(cur - c["maxy"]))

    c = min(clusters, key=vdist)
    if vdist(c) > int(round(34 * s)):
        return None
    top_line = c["miny"] + 0.5 * (c["maxy"] - c["miny"])
    name_candidates = [b for b in c["boxes"] if b["y0"] <= top_line]
    best = None
    for b in name_candidates:
        info, score = ds.lookup_scored(b["text"])
        if not info:
            continue
        penalty = 1 if ("：" in b["text"] or ":" in b["text"]) else 0  # 带冒号的多半是预览行
        key = (score + penalty, abs(b["cy"] - cur))
        if best is None or key < best[0]:
            best = (key, b, info)
    if best is not None:
        _, name_box, info = best
        name = info["name"]
    else:
        if len(c["boxes"]) < 2:
            return None  # 单行文字又匹配不上会话表，多半是“展开置顶”之类的分隔/提示行，不弹卡片
        name_box = min(name_candidates, key=lambda b: abs(b["cy"] - cur))
        info = None
        name = name_box["text"]
    below = sorted([b for b in c["boxes"] if b is not name_box and b["y0"] >= name_box["y1"] - 6], key=lambda x: x["x0"])
    preview = " ".join(b["text"] for b in below).strip()
    return dict(name=name, preview=preview, time="", unread=bool(info and info["is_unread"]),
                badge="", _info=info)


def _band_fp(shot, cy_win, win_h, scale, lx0, lx1):
    """光标周边横带的轻量指纹（灰度字节哈希），用来判断列表内容有没有变化，避免反复 OCR。"""
    bh = int(round(56 * scale))
    bx0, bx1 = max(0, lx0), min(lx1, shot.width)
    by0, by1 = max(0, cy_win - bh), min(win_h, cy_win + bh)
    if bx1 - bx0 < 60 or by1 - by0 < 24:
        return None
    return hash(shot.crop((bx0, by0, bx1, by1)).convert("L").tobytes())


def _fallback_bounds(main, win_w):
    lx0, lx1 = int(win_w * 0.06), int(win_w * 0.30)
    try:
        scale = (ctypes.windll.user32.GetDpiForWindow(main["hwnd"]) or 96) / 96.0
    except Exception:
        scale = 1.0
    return lx0, lx1, scale


def _column_bounds(main, shot, win_w, win_h):
    bounds = get_list_bounds(main["hwnd"], shot, win_w, win_h)
    return bounds if bounds is not None else _fallback_bounds(main, win_w)


def hover_worker(stop):
    try:
        ocr_boxes(Image.new("RGB", (64, 32), "white"))  # warm up OCR
    except Exception:
        pass
    last_pos = None
    still_since = 0.0
    last_ocr_t = 0.0
    last_poll_t = 0.0
    last_fp = None
    cached = None
    while not stop.is_set():
        try:
            if PAUSED.is_set():
                with latest_lock:
                    latest_row["row"] = None
                last_pos = None
                stop.wait(0.15)
                continue
            fg = win32gui.GetForegroundWindow()
            fg_is_wx = False
            if fg:
                try:
                    root = win32gui.GetAncestor(fg, 3) or fg
                    fg_is_wx = win32gui.GetClassName(root) == "WeWorkWindow"
                except Exception:
                    pass
            if not fg_is_wx:
                with latest_lock:
                    latest_row["row"] = None
                last_pos = None
                stop.wait(0.15)
                continue
            main = wu.find_main()
            if not main or not wu.is_foreground_wecom(fg, main["hwnd"]):
                with latest_lock:
                    latest_row["row"] = None
                last_pos = None
                stop.wait(0.12)
                continue
            l, t, r, b = main["rect"]
            cx, cy = win32api.GetCursorPos()
            now = time.time()
            if last_pos is None or abs(cx - last_pos[0]) > 1 or abs(cy - last_pos[1]) > 1:
                # 鼠标在动：不做截屏、不做 OCR
                last_pos = (cx, cy)
                still_since = now
                cached = None
                last_fp = None
                with latest_lock:
                    latest_row["row"] = None
                stop.wait(0.06)
                continue
            if now - still_since < 0.12 or now - last_poll_t < 0.22:
                with latest_lock:
                    latest_row["row"] = cached
                stop.wait(0.04)
                continue
            # 光标停稳：每 0.22s 截一次图，只比横带像素指纹；指纹变了或保底 2.5s 才重新 OCR
            last_poll_t = now
            win_w, win_h = r - l, b - t
            shot = wu.printwindow(main["hwnd"])
            fp = None
            in_left = False
            if shot is not None:
                lx0, lx1, sc = _column_bounds(main, shot, win_w, win_h)
                in_left = (l <= cx <= l + int(win_w * 0.45)) and (t + 36 <= cy <= b - 2)
                fp = _band_fp(shot, cy - t, win_h, sc, lx0, lx1) if in_left else None
            if fp is None:
                cached = None
                last_fp = None
            elif fp != last_fp or now - last_ocr_t >= 2.5:
                cached = analyze_row(main, cx - l, cy - t, shot=shot)
                last_ocr_t = time.time()
                last_fp = fp
                if cached:
                    cached.update(ts=now, cx=cx, cy=cy, main=main["rect"])
            with latest_lock:
                latest_row["row"] = cached
            stop.wait(0.05)
        except Exception as e:
            log("hover_worker error", repr(e))
            stop.wait(0.4)


# ---------------- 预览卡片 ----------------

MAX_SHOW = 5
BG_BORDER = "#D9DEE5"
BG_CARD = "#FFFFFF"
C_TITLE = "#1F2329"
C_SUB = "#646A73"
C_MUTED = "#8F959E"
C_RED = "#F54A45"
C_DIV = "#EBEDF0"
FONT = "Microsoft YaHei UI"


def _font(n, sc, bold=False):
    t = (FONT, -max(8, int(round(abs(n) * sc))))
    return t + ("bold",) if bold else t


class Card:
    def __init__(self, root):
        self.root = root
        self.win = None
        self.w = self.h = 0
        self._x = self._y = None
        self._hidden = True

    def build(self, row, info, status):
        sc = float(CFG.get("card_scale", 1.0) or 1.0)
        W = int(CFG.get("card_w", 600) or 600)
        show_preview = bool(CFG.get("show_preview", True))

        def f(n):
            return _font(n, sc)

        def fb(n):
            return _font(n, sc, bold=True)

        if self.win is not None:
            self.win.destroy()
        win = tk.Toplevel(self.root)
        win.withdraw()
        self._x = self._y = None
        self._hidden = True
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=BG_BORDER)
        self.win = win
        inner = tk.Frame(win, bg=BG_CARD)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        px = max(12, int(round(20 * sc)))

        unread_n = info["unread"] if info else 0
        is_unread = unread_n > 0 if info else row["unread"]
        name = info["name"] if info else row["name"]

        head = tk.Frame(inner, bg=BG_CARD)
        head.pack(fill="x", padx=px, pady=(int(16 * sc), int(6 * sc)))
        tk.Label(head, text="●", fg=C_RED if is_unread else C_MUTED, bg=BG_CARD, font=f(14)).pack(side="left", anchor="n", pady=(3, 0))
        tk.Label(head, text=name, fg=C_TITLE, bg=BG_CARD, font=fb(22),
                 anchor="w", justify="left", wraplength=int(W * 0.62)).pack(side="left", padx=(6, 10))
        if is_unread:
            badge = f"未读 {unread_n}" if info else (f"未读 {row['badge']}".strip() if row["badge"] else "未读")
            tk.Label(head, text=badge, fg="#FFFFFF", bg=C_RED, font=fb(13), padx=9, pady=2).pack(side="left", anchor="n", pady=(4, 0))
        else:
            tk.Label(head, text="已读", fg=C_SUB, bg=BG_CARD, font=f(13)).pack(side="left", anchor="n", pady=(6, 0))
        if row["time"]:
            tk.Label(head, text=row["time"], fg=C_SUB, bg=BG_CARD, font=f(15)).pack(side="right", anchor="n", pady=(6, 0))

        tk.Frame(inner, bg=C_DIV, height=1).pack(fill="x", pady=(6, 0))
        msgs = info["msgs"] if info else []
        if msgs is None:
            tk.Label(inner, text=f"未读 {info['unread']} 条 · 停留片刻后加载正文…", fg=C_MUTED, bg=BG_CARD,
                     font=f(15), anchor="w").pack(fill="x", padx=px, pady=(12, 12))
        elif msgs:
            tk.Label(inner, text=f"未读消息 · {len(msgs)} 条（来自本地消息库）", fg=C_TITLE, bg=BG_CARD,
                     font=fb(15), anchor="w").pack(fill="x", padx=px, pady=(int(12 * sc), int(6 * sc)))
            for e in msgs[-MAX_SHOW:]:
                box = tk.Frame(inner, bg=BG_CARD)
                box.pack(fill="x", padx=px, pady=(0, int(9 * sc)))
                tk.Label(box, text=e["time"], fg=C_MUTED, bg=BG_CARD, font=f(13)).pack(side="left", anchor="n", pady=(2, 0))
                body = f"{e['sender']}：{e['text']}"
                tk.Label(box, text=body, fg=C_TITLE if e["has_text"] else C_SUB, bg=BG_CARD, font=f(16),
                         anchor="w", justify="left", wraplength=W - 140).pack(side="left", padx=(8, 0))
            if len(msgs) > MAX_SHOW:
                tk.Label(inner, text=f"… 以及更早的 {len(msgs) - MAX_SHOW} 条未读", fg=C_MUTED, bg=BG_CARD,
                         font=f(13), anchor="w").pack(fill="x", padx=px, pady=(0, 10))
        elif info and info["is_unread"]:
            tk.Label(inner, text=f"未读 {info['unread']} 条 · 未取到正文（可能已撤回或不在消息表）", fg=C_MUTED, bg=BG_CARD,
                     font=f(15), anchor="w").pack(fill="x", padx=px, pady=(12, 12))
        elif info:
            tk.Label(inner, text="这个会话当前没有未读消息。", fg=C_MUTED, bg=BG_CARD,
                     font=f(15), anchor="w").pack(fill="x", padx=px, pady=(12, 12))
        else:
            tk.Label(inner, text="未匹配到本地会话数据（名称可能被截断或识别有误）。", fg=C_MUTED, bg=BG_CARD,
                     font=f(15), anchor="w").pack(fill="x", padx=px, pady=(12, 12))

        if show_preview and row["preview"]:
            tk.Label(inner, text="列表预览：" + row["preview"], fg=C_MUTED, bg=BG_CARD, font=f(13),
                     anchor="w", justify="left", wraplength=W - 2 * px).pack(fill="x", padx=px, pady=(0, 10))

        tk.Frame(inner, bg=C_DIV, height=1).pack(fill="x")
        foot = "悬停预览 · 只读本地消息库 · 不点开会话，不触发已读"
        if status != "运行中":
            foot += f"\n状态：{status}"
        tk.Label(inner, text=foot, fg=C_MUTED, bg=BG_CARD, font=f(12), anchor="w", justify="left").pack(fill="x", padx=px, pady=(int(8 * sc), int(14 * sc)))

        win.update_idletasks()
        self.w = W
        self.h = inner.winfo_reqheight() + 2
        try:
            hwnd = win.winfo_id()
            ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW)
        except Exception:
            pass

    def move(self, x, y):
        if self.win is None:
            return
        x, y = int(x), int(y)
        if (x, y) != (self._x, self._y):
            self.win.geometry(f"{self.w}x{self.h}+{x}+{y}")
            self._x, self._y = x, y
        if self._hidden:
            self.win.deiconify()
            self.win.lift()
            self._hidden = False

    def hide(self):
        if self.win is not None and not self._hidden:
            self.win.withdraw()
            self._hidden = True

    def rect(self):
        if self.win is None:
            return None
        parts = self.win.geometry().split("+")
        x, y = int(parts[1]), int(parts[2])
        return (x, y, x + self.w, y + self.h)


# ---------------- 托盘 / 设置窗口 ----------------

def tray_image():
    try:
        return Image.open(runtime.resource_path("icon.png")).convert("RGBA")
    except Exception:
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, 63, 63], radius=14, fill=(59, 108, 246, 255))
        d.rounded_rectangle([9, 13, 55, 45], radius=8, fill=(255, 255, 255, 255))
        d.ellipse([40, 6, 60, 26], fill=(245, 74, 69, 255))
        return img


def autostart_command():
    if runtime.FROZEN:
        return f'"{sys.executable}"'
    py = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(py):
        py = sys.executable
    return f'"{py}" "{os.path.join(os.path.dirname(os.path.abspath(__file__)), "wecom_peek.py")}"'


def apply_autostart(enable):
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
        try:
            if enable:
                winreg.SetValueEx(key, "WeComPeek", 0, winreg.REG_SZ, autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, "WeComPeek")
                except FileNotFoundError:
                    pass
        finally:
            winreg.CloseKey(key)
    except Exception as e:
        log("autostart error", repr(e))


def open_settings_window(root):
    win = tk.Toplevel(root)
    win.title("WeComPeek 设置")
    win.resizable(False, False)
    win.attributes("-topmost", True)
    win.configure(bg="#FFFFFF")
    try:
        win.iconbitmap(default=runtime.resource_path("icon.ico"))
    except Exception:
        pass
    f_body = (FONT, -13)
    f_small = (FONT, -11)

    tk.Label(win, text="WeComPeek · 设置", font=(FONT, -18, "bold"), bg="#FFFFFF", fg=C_TITLE).pack(pady=(16, 2), padx=20, anchor="w")
    tk.Label(win, text="修改后点击保存即刻生效", font=f_small, bg="#FFFFFF", fg=C_MUTED).pack(padx=20, anchor="w", pady=(0, 10))
    tk.Frame(win, bg=C_DIV, height=1).pack(fill="x", padx=20)

    v_dwell = tk.DoubleVar(value=float(CFG.get("dwell", 0.35)))
    v_w = tk.IntVar(value=int(CFG.get("card_w", 600)))
    v_scale = tk.DoubleVar(value=float(CFG.get("card_scale", 1.0)))
    v_prev = tk.BooleanVar(value=bool(CFG.get("show_preview", True)))
    v_auto = tk.BooleanVar(value=bool(CFG.get("autostart", False)))

    def add_scale(title, var, lo, hi, res, fmt):
        box = tk.Frame(win, bg="#FFFFFF")
        box.pack(fill="x", padx=20, pady=(12, 0))
        tk.Label(box, text=title, font=f_body, bg="#FFFFFF", fg=C_TITLE).pack(side="left")
        val = tk.Label(box, text=fmt(var.get()), font=(FONT, -13, "bold"), bg="#FFFFFF", fg="#3B6CF6", width=8, anchor="e")
        val.pack(side="right")
        tk.Scale(win, variable=var, from_=lo, to=hi, resolution=res, orient="horizontal",
                 length=330, showvalue=False, highlightthickness=0, bg="#FFFFFF",
                 command=lambda _v: val.configure(text=fmt(var.get()))).pack(padx=20, anchor="w")

    add_scale("悬停停留多久才读取正文", v_dwell, 0.10, 1.50, 0.05, lambda v: f"{v:.2f} 秒")
    add_scale("预览卡片宽度", v_w, 480, 800, 20, lambda v: f"{int(v)} px")
    add_scale("卡片字号缩放", v_scale, 0.80, 1.40, 0.05, lambda v: f"{v * 100:.0f}%")

    tk.Frame(win, bg="#FFFFFF", height=4).pack()
    tk.Checkbutton(win, text="在卡片底部显示会话列表的预览行", variable=v_prev, font=f_body,
                   bg="#FFFFFF", activebackground="#FFFFFF", anchor="w").pack(fill="x", padx=14, pady=(8, 0))
    tk.Checkbutton(win, text="开机自动启动（仅当前用户）", variable=v_auto, font=f_body,
                   bg="#FFFFFF", activebackground="#FFFFFF", anchor="w").pack(fill="x", padx=14, pady=(2, 12))

    def on_save():
        CFG.update(dwell=round(float(v_dwell.get()), 2), card_w=int(v_w.get()), card_scale=round(float(v_scale.get()), 2),
                   show_preview=bool(v_prev.get()), autostart=bool(v_auto.get()))
        runtime.save_settings(CFG)
        STYLE["v"] += 1
        apply_autostart(CFG["autostart"])
        log("settings saved", CFG)
        win.destroy()

    btns = tk.Frame(win, bg="#FFFFFF")
    btns.pack(fill="x", padx=20, pady=(4, 16))
    tk.Button(btns, text="保存并关闭", command=on_save, font=(FONT, -13, "bold"), bg="#3B6CF6", fg="#FFFFFF",
              activebackground="#2F5AD0", activeforeground="#FFFFFF", relief="flat", padx=18, pady=6).pack(side="right")
    tk.Button(btns, text="取消", command=win.destroy, font=f_body, bg="#F2F3F5", fg=C_TITLE,
              relief="flat", padx=16, pady=6).pack(side="right", padx=(0, 10))

    win.update_idletasks()
    w, h = win.winfo_reqwidth(), win.winfo_reqheight()
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    win.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(40, (sh - h) // 2 - 60)}")
    win.lift()
    win.focus_force()
    return win


def start_tray(root, ds, stop):
    import pystray
    ref = {}

    def on_quit(icon, item=None):
        stop.set()
        try:
            icon.stop()
        except Exception:
            pass
        try:
            root.after(0, root.destroy)
        except Exception:
            pass

    def on_settings(icon, item=None):
        try:
            root.after(0, lambda: open_settings_window(root))
        except Exception:
            pass

    def on_toggle(icon, item=None):
        if PAUSED.is_set():
            PAUSED.clear()
        else:
            PAUSED.set()
        try:
            icon.update_menu()
        except Exception:
            pass

    def status_text(item):
        if PAUSED.is_set():
            return "状态：已暂停预览"
        return f"状态：{ds.status}"

    def pause_text(item):
        return "▶ 恢复悬停预览" if PAUSED.is_set() else "⏸ 暂停悬停预览"

    def on_diag(icon, item=None):
        def work():
            try:
                out_dir = run_diag()
                os.startfile(out_dir)
            except Exception as e:
                log("diag error", repr(e))
        threading.Thread(target=work, daemon=True).start()

    menu = pystray.Menu(
        pystray.MenuItem(status_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(pause_text, on_toggle),
        pystray.MenuItem("设置…", on_settings, default=True),
        pystray.MenuItem("诊断（导出窗口截图）", on_diag),
        pystray.MenuItem("打开数据目录", lambda icon, item: os.startfile(runtime.DATA_DIR)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", on_quit),
    )
    icon = pystray.Icon("WeComPeek", tray_image(), "WeComPeek · 未读悬停预览", menu)
    ref["icon"] = icon
    threading.Thread(target=icon.run, daemon=True).start()
    return ref


# ---------------- 主循环 ----------------

def run_app():
    CFG.update(runtime.load_settings())
    root = tk.Tk()
    root.withdraw()
    root.title("WeComPeek")
    try:
        root.iconbitmap(default=runtime.resource_path("icon.ico"))
    except Exception:
        pass
    card = Card(root)
    ds = dbsource.DataSource(log)
    stop = threading.Event()
    threading.Thread(target=ds.run, args=(stop,), daemon=True).start()
    threading.Thread(target=hover_worker, args=(stop,), daemon=True).start()
    tray = start_tray(root, ds, stop)
    if CFG.get("autostart"):
        apply_autostart(True)

    st = dict(sig=None, pending_sig=None, pending_n=0, last_row_t=0.0, last_info=None, last_match_t=0.0,
              dwell_conv=None, dwell_t=0.0, requested=None, last_menu_t=0.0)

    def signature(row, info, status):
        tail = (status, STYLE["v"])
        if info:
            msgs = info["msgs"]
            if msgs is None:
                return ("conv", info["conv"], info["unread"], -1, 0) + tail
            return ("conv", info["conv"], info["unread"], len(msgs), msgs[-1]["ts"] if msgs else 0) + tail
        return ("ocr", re.sub(r"[\s.…·]+", "", row["name"] or ""), re.sub(r"[\s.…·]+", "", row["preview"] or "")) + tail

    def describe(row, info):
        if not info:
            return f"hover ocr={row['name']!r} -> None"
        m = info["msgs"]
        ms = "…" if m is None else len(m)
        return f"hover ocr={row['name']!r} -> {info['name']!r} unread={info['unread']} msgs={ms}"

    def tick():
        try:
            now = time.time()
            x, y = win32api.GetCursorPos()
            with latest_lock:
                row = latest_row["row"]
            r = card.rect()
            on_card = bool(r and r[0] <= x <= r[2] and r[1] <= y <= r[3])
            interp = interpret_boxes(row, ds) if (row and not PAUSED.is_set() and not on_card) else None
            if on_card:
                pass  # 鼠标停在卡片上：保持显示
            elif interp is not None:
                info = interp.pop("_info")
                row.update(interp)
                if info is None and st["last_info"] is not None and now - st["last_match_t"] < 1.2:
                    info = st["last_info"]  # OCR 偶发误读：沿用刚匹配到的会话
                elif info is not None:
                    st["last_info"] = info
                    st["last_match_t"] = now
                # 按需取正文：同一会话连续停留 >= dwell 秒才触发一次索引点查（毫秒级）
                dwell = float(CFG.get("dwell", 0.35))
                if info and info["is_unread"] and info["msgs"] is None:
                    if st["dwell_conv"] != info["conv"]:
                        st["dwell_conv"] = info["conv"]
                        st["dwell_t"] = now
                        st["requested"] = None
                    elif st["requested"] != info["conv"] and now - st["dwell_t"] >= dwell and ds.msgs_ready:
                        st["requested"] = info["conv"]
                        t1 = time.time()
                        msgs = ds.get_messages(info["conv"])
                        if msgs is not None:
                            info = dict(info, msgs=msgs)
                            log(f"fetch {info['name']!r} msgs={len(msgs)} in {(time.time() - t1) * 1000:.1f}ms")
                else:
                    st["dwell_conv"] = None
                    st["requested"] = None
                sig = signature(row, info, ds.status)
                if st["sig"] is None:
                    log(describe(row, info))
                    card.build(row, info, ds.status)
                    st["sig"] = sig
                elif sig != st["sig"]:
                    if sig == st["pending_sig"]:
                        st["pending_n"] += 1
                    else:
                        st["pending_sig"] = sig
                        st["pending_n"] = 1
                    if st["pending_n"] >= 2:  # 连续两帧一致才重建，避免 OCR 抖动闪烁
                        log(describe(row, info))
                        card.build(row, info, ds.status)
                        st["sig"] = sig
                        st["pending_sig"] = None
                        st["pending_n"] = 0
                else:
                    st["pending_sig"] = None
                    st["pending_n"] = 0
                st["last_row_t"] = now
                m = row["main"]
                cx = m[0] + row["geom"]["x1"] + 12
                cy = max(m[1] + 8, min(row["cy"] - 26, m[3] - card.h - 8))
                card.move(cx, cy)
            elif st["sig"] is None or now - st["last_row_t"] > 0.7:
                card.hide()
                st["sig"] = None
                st["last_info"] = None
            if now - st["last_menu_t"] > 1.5:
                st["last_menu_t"] = now
                try:
                    ic = tray.get("icon")
                    if ic is not None:
                        title = "WeComPeek · 已暂停" if PAUSED.is_set() else f"WeComPeek · {ds.status}"
                        if ic.title != title:
                            ic.title = title
                        ic.update_menu()
                except Exception:
                    pass
        except Exception as e:
            log("tick error", repr(e))
        finally:
            root.after(70, tick)

    root.after(70, tick)
    root.mainloop()
    stop.set()
    try:
        tray.get("icon").stop()
    except Exception:
        pass
    log("wecom-peek exited")


# ---------------- 命令行自检 ----------------

def _sync_once():
    ds = dbsource.DataSource(log)
    ds._cycle()
    return ds


def run_probe(spec):
    main = wu.find_main()
    if not main:
        return
    ds = _sync_once()
    xs, ys = [int(v) for v in spec.split(",")]
    row = analyze_row(main, xs, ys)
    info = ds.lookup(row["name"]) if row else None
    if info and info["msgs"] is None:
        ms = ds.get_messages(info["conv"])
        if ms is not None:
            info = dict(info, msgs=ms)
    print("ROW:", row)
    print("LOOKUP:", {k: v for k, v in (info or {}).items() if k != "msgs"})
    for m in (info or {}).get("msgs") or []:
        print("   ", m["time"], m["sender"], m["text"][:80])


def _demo_show(row, info, ds, dur, snap_name=None):
    root = tk.Tk()
    root.withdraw()
    card = Card(root)
    card.build(row, info, ds.status)
    m = row["main"]
    x = m[0] + row["geom"]["x1"] + 12
    y = max(m[1] + 8, min(row["cy"] - 26, m[3] - card.h - 8))
    card.move(x, y)
    print("card at", x, y, "size", card.w, card.h)

    if snap_name and dur > 0:
        def snap():
            try:
                img = ImageGrab.grab(bbox=(x - 24, y - 24, x + card.w + 24, y + card.h + 24), all_screens=True)
                out = os.path.join(runtime.DATA_DIR, "demo", snap_name)
                os.makedirs(os.path.dirname(out), exist_ok=True)
                img.save(out)
                print("snapshot saved", out, img.size)
            except Exception as e:
                print("snap error", repr(e))
            root.after(50, root.destroy)

        root.after(900, snap)
    root.mainloop()


def run_demo_name(name, dur):
    main = wu.find_main()
    if not main:
        print("no main window")
        return
    ds = _sync_once()
    info = ds.lookup(name)
    if not info:
        print("no conversation matched:", name)
        return
    if info["msgs"] is None:
        ms = ds.get_messages(info["conv"])
        if ms is not None:
            info = dict(info, msgs=ms)
    preview = info["msgs"][-1]["text"][:40] if info["msgs"] else ""
    r = main["rect"]
    row = dict(name=name, preview=preview, time="", unread=True, badge="", top=0, bottom=0,
               cx=r[0] + 250, cy=r[1] + 300, main=r, geom=dict(x1=int((r[2] - r[0]) * 0.30) - 12))
    print("matched:", info["name"], "unread:", info["unread"], "msgs:", len(info["msgs"]))
    _demo_show(row, info, ds, dur, snap_name="card_snap.png")


def run_demo(spec, dur):
    main = wu.find_main()
    if not main:
        print("no main window")
        return
    xs, ys = [int(v) for v in spec.split(",")]
    ds = _sync_once()
    row = analyze_row(main, xs, ys)
    if not row:
        print("no row at", spec)
        return
    row.update(cx=main["rect"][0] + xs, cy=main["rect"][1] + ys, main=main["rect"],
               geom=dict(x1=int((main["rect"][2] - main["rect"][0]) * 0.30) - 12))
    info = ds.lookup(row["name"])
    if info and info["msgs"] is None and info["is_unread"]:
        ms = ds.get_messages(info["conv"])
        if ms is not None:
            info = dict(info, msgs=ms)
    print("ROW:", row["name"], "| matched:", info["name"] if info else None, "| unread:", info["unread"] if info else None,
          "| msgs:", len(info["msgs"]) if info and info["msgs"] is not None else 0)
    _demo_show(row, info, ds, dur)


def run_settings_preview():
    root = tk.Tk()
    root.withdraw()
    win = open_settings_window(root)

    def snap():
        try:
            root.update()
            x, y = win.winfo_rootx(), win.winfo_rooty()
            w, h = win.winfo_width(), win.winfo_height()
            img = ImageGrab.grab(bbox=(x - 8, y - 8, x + w + 8, y + h + 8), all_screens=True)
            out = os.path.join(runtime.DATA_DIR, "demo", "settings_snap.png")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            img.save(out)
            print("settings snapshot saved", out, img.size)
        except Exception as e:
            print("snap error", repr(e))
        root.after(50, root.destroy)

    root.after(900, snap)
    root.mainloop()


def run_diag():
    """导出诊断信息：窗口列表/DPI/几何、整窗截图、裁剪带与 OCR 结果 → data/diag/。"""
    import traceback
    out_dir = os.path.join(runtime.DATA_DIR, "diag")
    os.makedirs(out_dir, exist_ok=True)
    lines = []

    def P(*a):
        lines.append(" ".join(str(x) for x in a))

    try:
        P("time:", time.strftime("%Y-%m-%d %H:%M:%S"), "frozen:", runtime.FROZEN)
        P("screen:", win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))
        pids = wu.wxwork_pids()
        P("wxwork pids:", sorted(pids))
        for w in wu.visible_windows(pids):
            P("  win:", hex(w["hwnd"]), w["cls"], w["rect"])
        main = wu.find_main()
        if not main:
            P("NO MAIN WINDOW (need visible class WeWorkWindow, >500x400)")
        else:
            l, t, r, b = main["rect"]
            win_w, win_h = r - l, b - t
            dpi = ctypes.windll.user32.GetDpiForWindow(main["hwnd"])
            scale = (dpi or 96) / 96.0
            P("main:", hex(main["hwnd"]), main["cls"], main["rect"], "size", win_w, win_h, "dpi", dpi, "scale", scale)
            shot = wu.printwindow(main["hwnd"])
            P("printwindow:", None if shot is None else shot.size)
            if shot is not None:
                shot.save(os.path.join(out_dir, "window.png"))
                bounds = detect_list_bounds(shot)
                P("detected list bounds (x0,x1,scale):", bounds)
                if bounds is not None:
                    lx0, lx1, scale = bounds
                else:
                    lx0, lx1 = int(win_w * 0.06), int(win_w * 0.30)
                    P("fallback bounds:", (lx0, lx1, scale))
                ds = None
                try:
                    ds = dbsource.DataSource(log)
                    ds._cycle()
                except Exception as e:
                    P("ds error:", repr(e))
                for frac in (0.2, 0.4, 0.6):
                    cy = int(win_h * frac)
                    strip = analyze_strip(shot, cy, win_h, scale, lx0, lx1)
                    P(f"strip@{int(frac * 100)} (cy={cy}):", strip["boxes"] if strip else None)
                    if strip and ds is not None:
                        try:
                            interp = interpret_boxes(strip, ds)
                            if interp:
                                interp.pop("_info", None)
                            P(f"interpret@{int(frac * 100)}:", interp)
                        except Exception as e:
                            P("interpret error", repr(e))
                found = []
                if ds is not None:
                    step = max(12, int(round(16 * scale)))
                    for cy in range(int(50 * scale), win_h - 16, step):
                        try:
                            strip = analyze_strip(shot, cy, win_h, scale, lx0, lx1)
                            ip = interpret_boxes(strip, ds) if strip else None
                        except Exception:
                            ip = None
                        if ip and ip["_info"] is not None:
                            item = (cy, ip["name"], ip["unread"])
                            if not found or found[-1][1] != item[1]:
                                found.append(item)
                    P("sweep matched rows:", found)
    except Exception:
        P(traceback.format_exc())
    with open(os.path.join(out_dir, "report.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    log("diag written:", out_dir)
    return out_dir


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--probe":
        run_probe(sys.argv[2])
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--diag":
        print(run_diag())
        return
    if len(sys.argv) >= 3 and sys.argv[1] == "--demo-name":
        run_demo_name(sys.argv[2], float(sys.argv[3]) if len(sys.argv) > 3 else 6)
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--demo":
        run_demo(sys.argv[2] if len(sys.argv) > 2 else "250,455", float(sys.argv[3]) if len(sys.argv) > 3 else 6)
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--settings-preview":
        run_settings_preview()
        return

    # 单实例
    try:
        import win32event
        mutex = win32event.CreateMutex(None, False, "WeComPeek_SingleInstance")
        if win32api.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            log("another instance is already running, exit")
            return
        globals()["_mutex"] = mutex
    except Exception as e:
        log("mutex error", repr(e))

    runtime.trim_log()
    log("wecom-peek tray edition started" + (" (frozen)" if runtime.FROZEN else ""))
    run_app()


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    main()
