"""在 WXWork.exe 进程内存中定位当前账号的 wxSQLite3 raw key（16 字节）。

校验：session.db 第 1 页偏移 8..16 + 24..32 是首块密文，明文是页头 16..24 字节；
加密下 D_k(page_key, C)[:8] == 明文[:8] XOR IV1[:8]。命中即正确密钥。
"""
import ctypes
import hashlib
import multiprocessing as mp
import os
import re
import struct
import sys
import time
from ctypes import wintypes

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dbcrypto as dc  # noqa: E402

SUFFIX = struct.pack("<I", 1) + b"sAlT"
STEP = 8


def load_target(session_db):
    with open(session_db, "rb") as f:
        head = f.read(32)
    c1 = head[8:16] + head[24:32]
    frag = head[16:24]
    iv1 = dc.page_iv(1)
    target = bytes(a ^ b for a, b in zip(frag[:8], iv1[:8]))
    return c1, target


def get_regions(pid):
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0010 | 0x0400, False, pid)
    if not h:
        raise OSError(f"OpenProcess failed: {k32.GetLastError()}")

    class MBI(ctypes.Structure):
        _fields_ = [("BaseAddress", ctypes.c_uint64), ("AllocationBase", ctypes.c_uint64),
                    ("AllocationProtect", wintypes.DWORD), ("__alignment1", wintypes.DWORD),
                    ("RegionSize", ctypes.c_uint64), ("State", wintypes.DWORD),
                    ("Protect", wintypes.DWORD), ("Type", wintypes.DWORD), ("__alignment2", wintypes.DWORD)]

    k32.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_uint64, ctypes.POINTER(MBI), ctypes.c_size_t]
    k32.VirtualQueryEx.restype = ctypes.c_size_t
    mbi = MBI()
    addr = 0
    out = []
    while addr < 0xFFFFFFFF:
        if not k32.VirtualQueryEx(h, addr, ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        if (mbi.State == 0x1000 and mbi.Type == 0x20000 and (mbi.Protect & 0xFF) in (0x04, 0x08, 0x40, 0x80)
                and not (mbi.Protect & 0x100) and mbi.RegionSize >= 4096):
            out.append((mbi.BaseAddress, mbi.RegionSize))
        addr = mbi.BaseAddress + mbi.RegionSize
        if mbi.RegionSize == 0:
            break
    k32.CloseHandle(h)
    return out


def _read_region(pid, base, size):
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x0010, False, pid)
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    k32.ReadProcessMemory.restype = wintypes.BOOL
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    ok = k32.ReadProcessMemory(h, base, buf, size, ctypes.byref(got))
    k32.CloseHandle(h)
    return buf.raw[:got.value] if ok else b""


def _scan(task):
    pid, base, size, c1, target = task
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    data = _read_region(pid, base, size)
    n = len(data) - 16
    if n <= 0:
        return []
    md5 = hashlib.md5
    ecb = modes.ECB()
    out = []
    off = (-base) % STEP
    for o in range(off, n, STEP):
        k = data[o:o + 16]
        pk = md5(k + SUFFIX).digest()
        dec = Cipher(algorithms.AES(pk), ecb).decryptor().update(c1)
        if dec[:8] == target:
            out.append((base + o, k.hex()))
    for m in re.finditer(rb"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", data):
        try:
            k = bytes.fromhex(m.group().decode())
        except Exception:
            continue
        pk = md5(k + SUFFIX).digest()
        dec = Cipher(algorithms.AES(pk), ecb).decryptor().update(c1)
        if dec[:8] == target:
            out.append((base + m.start(), k.hex()))
    return out


def find_key(pid, session_db, log=print, timeout=120):
    """返回 key bytes（hex 32 字符对应的 16 字节），找不到返回 None。"""
    c1, target = load_target(session_db)
    regions = sorted(get_regions(pid), key=lambda r: -r[1])
    t0 = time.time()
    nproc = max(1, min(os.cpu_count() or 4, 8))
    pool = mp.Pool(nproc)
    try:
        tasks = [(pid, b, s, c1, target) for b, s in regions]
        for hits in pool.imap_unordered(_scan, tasks, chunksize=1):
            if hits:
                addr, khex = hits[0]
                log(f"key found in {time.time() - t0:.1f}s at {hex(addr)}")
                return bytes.fromhex(khex)
            if time.time() - t0 > timeout:
                break
    finally:
        pool.terminate()
        pool.join()
    return None
