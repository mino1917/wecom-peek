"""wxSQLite3 (AES-128-CBC) 页级解密，用于企业微信 4.x/5.x 本地库只读解析。

页密钥: page_key = MD5(raw_key || LE32(page_no) || b"sAlT")
页 IV  : z = page_no + 1; 4 次 LCG(MODMULT 52774, 40692, 3791, 2147483399, z);
         initkey = 4 * LE32(z); IV = MD5(initkey)
第 1 页: 文件内布局
    [0:8]   = CBC 链 1 的密文前 8 字节（明文 "SQLite f"）
    [8:16]  = CBC 链 2 首块密文的前 8 字节（明文页头 16..24）
    [16:24] = 明文页头片段（页大小/版本/WAL 标志等）
    [24:32] = CBC 链 2 首块密文的后 8 字节
    [32:]   = 其余密文
  解密：密文流 = page[8:16] + page[24:4096]，AES-CBC(pk1, iv1) 解密 → 明文[16:4096]，
  前面拼回 b"SQLite format 3\\x00"。校验：解密结果[16:24] == page[16:24]。
第 n 页(n>=2): 整页 AES-CBC(pk_n, iv_n) 解密。
"""
import hashlib
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE_SIZE = 4096
SQLITE_MAGIC = b"SQLite format 3\x00"
SALT = b"sAlT"


def page_iv(page_no: int) -> bytes:
    z = page_no + 1
    out = b""
    for _ in range(4):
        q = z // 52774
        z = 40692 * (z - 52774 * q) - 3791 * q
        if z < 0:
            z += 2147483399
        out += struct.pack("<I", z & 0xFFFFFFFF)
    return hashlib.md5(out).digest()


def page_key(raw_key: bytes, page_no: int) -> bytes:
    return hashlib.md5(raw_key + struct.pack("<I", page_no) + SALT).digest()


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return d.update(data) + d.finalize()


def decrypt_page(raw_key: bytes, page_no: int, page: bytes) -> bytes:
    if len(page) != PAGE_SIZE:
        raise ValueError(f"page must be {PAGE_SIZE} bytes, got {len(page)}")
    pk = page_key(raw_key, page_no)
    iv = page_iv(page_no)
    if page_no == 1:
        if page[:16] == SQLITE_MAGIC:
            return page
        frag = page[16:24]
        stream = page[8:16] + page[24:]
        tail = _aes_cbc_decrypt(pk, iv, stream)
        out = SQLITE_MAGIC + tail
        if out[16:24] != frag:
            raise ValueError("page 1 header fragment mismatch (wrong key?)")
        return out
    if page[: len(SQLITE_MAGIC)] == SQLITE_MAGIC:
        return page
    return _aes_cbc_decrypt(pk, iv, page)
