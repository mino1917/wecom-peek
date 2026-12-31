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


# ---------------- 会话列表区域几何（按窗口 DPI 换算；逻辑基准值来自 150% 缩放实测） ----------------

def list_geom(hwnd):
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) or 96
    except Exception:
        dpi = 96
    s = dpi / 96.0
    return dict(
        x0=int(round(48.67 * s)), x1=int(round(315.33 * s)), top=int(round(78.67 * s)),
        band=int(round(38.67 * s)), left_lo=int(round(63.33 * s)), left_hi=int(round(96.67 * s)),
        right_min=int(round(166.67 * s)), badge_x_min=int(round(48.0 * s)), badge_min=int(round(9.33 * s)),
    )


# ---------------- 行识别（OCR 仅用于认出鼠标下的会话名） ----------------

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


def red_clusters(img):
    a = np.array(img.convert("RGB")).astype(int)
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    mask = (r > 185) & (g < 115) & (b < 115)
    h, w = mask.shape
    seen = np.zeros_like(mask)
    out = []
    ys, xs = np.nonzero(mask)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if seen[sy, sx]:
            continue
        stack = [(sx, sy)]
        seen[sy, sx] = True
        pts = []
        while stack:
            x, y = stack.pop()
            pts.append((x, y))
            for nx in range(max(0, x - 2), min(w, x + 3)):
                for ny in range(max(0, y - 2), min(h, y + 3)):
                    if mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((nx, ny))
        if len(pts) < 40:
            continue
        px = [p[0] for p in pts]
        py = [p[1] for p in pts]
        out.append((min(px), min(py), max(px), max(py), len(pts)))
    return out


def read_badge(img, box):
    x0, y0, x1, y1, _ = box
    crop = img.crop((max(0, x0 - 2), max(0, y0 - 2), x1 + 3, y1 + 3))
    crop = crop.resize((crop.width * 5, crop.height * 5), Image.LANCZOS)
    try:
        r = ocr_boxes(crop, use_det=False)
        return (r[0]["text"] if r else "").replace(" ", "")
    except Exception:
        return ""


def analyze_row(main, cx_win, cy_win):
    l, t, r, b = main["rect"]
    h = b - t
    geom = list_geom(main["hwnd"])
    shot = wu.printwindow(main["hwnd"])
    if shot is None:
        return None
    bx0, bx1 = geom["x0"], min(geom["x1"], shot.width - 4)
    by0, by1 = max(geom["top"], cy_win - geom["band"]), min(h - 2, cy_win + geom["band"])
    if by1 - by0 < 30:
        return None
    band = shot.crop((bx0, by0, bx1, by1))
    boxes = ocr_boxes(band)
    left = sorted([x for x in boxes if geom["left_lo"] <= x["x0"] <= geom["left_hi"]], key=lambda x: x["y0"])
    right = [x for x in boxes if x["x0"] >= geom["right_min"]]
    rows = []
    for b_ in left:
        if rows and (b_["y0"] - rows[-1]["lines"][-1]["y1"]) < 20:
            rows[-1]["lines"].append(b_)
        else:
            rows.append(dict(lines=[b_]))
    for row in rows:
        lines = row["lines"]
        wy0, wy1 = by0 + lines[0]["y0"], by0 + lines[-1]["y1"]
        row["name"] = lines[0]["text"]
        row["preview"] = " ".join(x["text"] for x in lines[1:]) if len(lines) > 1 else ""
        row["time"] = ""
        for tb in right:
            yc = by0 + (tb["y0"] + tb["y1"]) / 2
            if wy0 - 8 <= yc <= wy1 + 8:
                row["time"] = (row["time"] + " " + tb["text"]).strip()
        row["top"] = wy0 - 18
        row["bottom"] = wy1 + 18
        row["valid"] = len(lines) >= 2 or bool(row["time"])
        row["unread"] = False
        row["badge"] = ""
    for cl in red_clusters(band):
        x0, y0, x1, y1, _ = cl
        if x0 < geom["badge_x_min"] or (x1 - x0) < geom["badge_min"] or (y1 - y0) < geom["badge_min"]:
            continue
        yc = by0 + (y0 + y1) / 2
        for row in rows:
            if row["top"] - 4 <= yc <= row["top"] + 40:
                row["unread"] = True
                row["badge"] = row["badge"] or read_badge(band, cl)
    best = None
    for row in rows:
        if row["valid"] and row["top"] <= cy_win <= row["bottom"]:
            if best is None or abs((row["top"] + row["bottom"]) / 2 - cy_win) < abs((best["top"] + best["bottom"]) / 2 - cy_win):
                best = row
    if best is None:
        return None
    return dict(name=best["name"], preview=best["preview"], time=best["time"],
                unread=best["unread"], badge=best["badge"], top=best["top"], bottom=best["bottom"])


def hover_worker(stop):
    try:
        ocr_boxes(Image.new("RGB", (64, 32), "white"))  # warm up OCR
    except Exception:
        pass
    while not stop.is_set():
        try:
            if PAUSED.is_set():
                with latest_lock:
                    latest_row["row"] = None
                stop.wait(0.15)
                continue
            main = wu.find_main()
            fg = win32gui.GetForegroundWindow() if main else 0
            if not main or not wu.is_foreground_wecom(fg, main["hwnd"]):
                with latest_lock:
                    latest_row["row"] = None
                stop.wait(0.12)
                continue
            l, t, r, b = main["rect"]
            geom = list_geom(main["hwnd"])
            cx, cy = win32api.GetCursorPos()
            in_list = (l + geom["x0"] <= cx <= l + geom["x1"]) and (t + geom["top"] <= cy <= b - 2)
            row = analyze_row(main, cx - l, cy - t) if in_list else None
            if row:
                row.update(ts=time.time(), cx=cx, cy=cy, main=main["rect"], geom=geom)
            with latest_lock:
                latest_row["row"] = row
            stop.wait(0.10 if row else 0.12)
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
            if r and r[0] <= x <= r[2] and r[1] <= y <= r[3]:
                pass  # 鼠标停在卡片上：保持显示
            elif row and not PAUSED.is_set():
                info = ds.lookup(row["name"])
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
               cx=r[0] + 250, cy=r[1] + 300, main=r, geom=list_geom(main["hwnd"]))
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
    row.update(cx=main["rect"][0] + xs, cy=main["rect"][1] + ys, main=main["rect"], geom=list_geom(main["hwnd"]))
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
            dpi = ctypes.windll.user32.GetDpiForWindow(main["hwnd"])
            geom = list_geom(main["hwnd"])
            P("main:", hex(main["hwnd"]), main["cls"], main["rect"], "size", r - l, b - t, "dpi", dpi, "scale", dpi / 96.0)
            P("geom:", geom)
            shot = wu.printwindow(main["hwnd"])
            P("printwindow:", None if shot is None else shot.size)
            if shot is not None:
                shot.save(os.path.join(out_dir, "window.png"))
                for frac in (0.25, 0.45, 0.65):
                    cy = int((b - t) * frac)
                    cx = (geom["x0"] + geom["x1"]) // 2
                    by0, by1 = max(geom["top"], cy - geom["band"]), min(b - t - 2, cy + geom["band"])
                    band = shot.crop((geom["x0"], by0, min(geom["x1"], shot.width - 4), by1))
                    band.save(os.path.join(out_dir, f"band_{int(frac * 100)}.png"))
                    try:
                        boxes = [{k: (round(v) if isinstance(v, float) else v) for k, v in bx.items()} for bx in ocr_boxes(band)]
                        P(f"boxes@{int(frac * 100)} (cy={cy}):", boxes)
                    except Exception as e:
                        P("ocr error", repr(e))
                    try:
                        P(f"analyze_row(cy={cy}):", analyze_row(main, cx, cy))
                    except Exception as e:
                        P("analyze_row error", repr(e))
                found = []
                for cy in range(max(geom["top"], 40), b - t - 20, 40):
                    try:
                        rw = analyze_row(main, (geom["x0"] + geom["x1"]) // 2, cy)
                    except Exception:
                        rw = None
                    if rw:
                        found.append((cy, rw["name"], rw["unread"]))
                P("sweep rows found:", found)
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
