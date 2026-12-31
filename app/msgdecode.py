"""企业微信消息内容（protobuf）→ 可读文本。"""
import re
import time

TYPE_LABELS = {
    1: "图片", 2: "图文", 3: "图片", 4: "图片", 7: "语音", 8: "表情", 15: "文件", 23: "文件",
    33: "引用", 38: "应用消息", 40: "通话", 49: "小程序", 80: "应用消息", 579: "会议卡片",
    1002: "系统消息", 1011: "会议通知",
}


def _read_varint(data, pos):
    shift = 0
    val = 0
    while True:
        b = data[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _seg_text(seg):
    try:
        t = seg.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not t:
        return None
    printable = sum(1 for ch in t if ch.isprintable() or ch in "\n\r\t")
    if printable / len(t) < 0.92:
        return None
    return t


def pb_strings(data, depth=0, out=None):
    """递归解析 protobuf wire format，收集可读 UTF-8 字符串。"""
    if out is None:
        out = []
    pos = 0
    n = len(data)
    try:
        while pos < n:
            tag, pos = _read_varint(data, pos)
            wt = tag & 7
            if wt == 0:
                _, pos = _read_varint(data, pos)
            elif wt == 1:
                pos += 8
            elif wt == 5:
                pos += 4
            elif wt == 2:
                ln, pos = _read_varint(data, pos)
                if ln < 0 or pos + ln > n:
                    return out
                seg = data[pos:pos + ln]
                pos += ln
                t = _seg_text(seg)
                if t is not None:
                    out.append(t)
                elif depth < 8 and ln > 1:
                    pb_strings(seg, depth + 1, out)
            else:
                return out
    except Exception:
        pass
    return out


def decode_text(content, content_type=0, max_len=120):
    """返回 (显示文本, 是否正文) 。正文为空时显示类型标签。"""
    if isinstance(content, str):
        content = content.encode("utf-8", "replace")
    text = ""
    if content and content[:1] == b"\n":
        try:
            vals = pb_strings(content)
            seen = []
            for v in vals:
                v = v.strip()
                if v and v not in seen and not re.fullmatch(r"[0-9a-fA-F]{16,}", v):
                    seen.append(v)
            text = " ".join(seen)
        except Exception:
            text = ""
    text = " ".join(text.split())
    if text:
        if len(text) > max_len:
            text = text[:max_len].rstrip() + "…"
        return text, True
    label = TYPE_LABELS.get(int(content_type or 0), f"消息类型{content_type}")
    return f"[{label}]", False


def fmt_ts(ts):
    try:
        ts = int(ts)
    except Exception:
        return ""
    lt = time.localtime(ts)
    if time.strftime("%Y%m%d", lt) == time.strftime("%Y%m%d"):
        return time.strftime("%H:%M", lt)
    return time.strftime("%m-%d %H:%M", lt)
