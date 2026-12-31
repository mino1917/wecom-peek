"""企业微信未读消息数据源：只读解密本地库，提供未读会话与未读消息正文。

工作方式（不注入、不改企业微信、不发任何网络请求）：
  - 识别当前主窗口进程对应的账号（进程打开的文件句柄 → WXWork\\<账号>\\Data）
  - 首次使用：从该进程内存扫描 16 字节 raw key（校验 session.db 第 1 页），缓存到 key_store.json
  - 后台线程只做廉价工作：session.db 小库快照取未读状态；message.db 的 WAL 增量叠加；
    维护本地 sidecar 索引 message_idx.db（conversation_id, server_id → message_id，按 message_id 增量追新）
  - 不主动扫描 message_table 正文；悬停某会话达一定停留时间后，UI 调用 get_messages() 按索引点查取正文
"""
import difflib
import json
import os
import re
import sqlite3
import struct
import threading
import time

import dbcrypto as dc
import keyfind
import msgdecode as md
import runtime
import winutil as wu

APP = os.path.dirname(os.path.abspath(__file__))
WORKROOT = runtime.WORKROOT
KEYSTORE = runtime.KEYSTORE
LEGACY_KEYSTORE = os.path.join(APP, "key_store.json")   # 旧版本缓存位置，自动迁移
PAGE = dc.PAGE_SIZE


def parse_wal(wal_path):
    """返回 dict(salt=bytes, frames=[(pgno, page_bytes)], committed=n)；无效/不存在返回 None。"""
    try:
        with open(wal_path, "rb") as f:
            wal = f.read()
    except OSError:
        return None
    if len(wal) < 32 or wal[:4] not in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
        return None
    if struct.unpack(">I", wal[8:12])[0] != PAGE:
        return None
    salt = wal[16:24]
    off = 32
    frames = []
    committed = 0
    idx = 0
    while off + 24 + PAGE <= len(wal):
        fh = wal[off:off + 24]
        pgno, commit = struct.unpack(">II", fh[:8])
        if fh[8:16] != salt or pgno == 0 or pgno > 10_000_000:
            break
        frames.append((pgno, wal[off + 24:off + 24 + PAGE]))
        idx += 1
        if commit > 0:
            committed = idx
        off += 24 + PAGE
    return dict(salt=salt, frames=frames, committed=committed)


def snapshot_small(data_dir, name, key, workdir):
    """解出小库（session.db / user.db）的最新明文快照，含已提交 WAL 帧。失败抛出异常。"""
    os.makedirs(workdir, exist_ok=True)
    src = os.path.join(data_dir, name)
    dst = os.path.join(workdir, name + ".plain")
    npages = os.path.getsize(src) // PAGE
    with open(src, "rb") as f, open(dst, "wb") as g:
        for i in range(1, npages + 1):
            g.write(dc.decrypt_page(key, i, f.read(PAGE)))
    wal = parse_wal(src + "-wal")
    if wal and wal["committed"]:
        with open(dst, "r+b") as g:
            for pgno, page in wal["frames"][:wal["committed"]]:
                if pgno <= npages:
                    g.seek((pgno - 1) * PAGE)
                    g.write(dc.decrypt_page(key, pgno, page))
    con = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    try:
        qc = con.execute("pragma quick_check(1)").fetchone()[0]
    finally:
        con.close()
    if qc != "ok":
        raise RuntimeError(f"{name} snapshot quick_check failed")
    return dst


class MessageStore:
    """message.db：解密基线副本 + WAL 增量同步 + sidecar 索引。"""

    def __init__(self, data_dir, key, workdir, log=print):
        self.data_dir = data_dir
        self.key = key
        self.dir = workdir
        self.path = os.path.join(workdir, "message.db")
        self.idx_path = os.path.join(workdir, "message_idx.db")
        self.meta_path = os.path.join(workdir, "message_meta.json")
        self.log = log
        self.meta = None
        self._load_meta()

    def _load_meta(self):
        try:
            self.meta = json.load(open(self.meta_path))
        except Exception:
            self.meta = None

    def _save_meta(self):
        json.dump(self.meta, open(self.meta_path, "w"))

    def exists(self):
        return (os.path.exists(self.path) and self.meta
                and os.path.getsize(self.path) == self.meta.get("npages", -1) * PAGE)

    def rebuild(self):
        """从原始主库直接解密（串行，本机实测约 19s，快于多进程），quick_check 校验后替换基线。"""
        t0 = time.time()
        src = os.path.join(self.data_dir, "message.db")
        npages = (os.path.getsize(src) + PAGE - 1) // PAGE
        tmp = self.path + ".tmp"
        with open(src, "rb") as f, open(tmp, "wb") as g:
            for i in range(1, npages + 1):
                p = f.read(PAGE)
                if len(p) < PAGE:
                    p = p + b"\x00" * (PAGE - len(p))
                g.write(dc.decrypt_page(self.key, i, p))
        con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            qc = con.execute("pragma quick_check(1)").fetchone()[0]
        finally:
            con.close()
        if qc != "ok":
            os.remove(tmp)
            raise RuntimeError("message.db baseline quick_check failed")
        os.replace(tmp, self.path)
        self.meta = {"salt": "", "applied": 0, "npages": npages}
        self._save_meta()
        self.log(f"message.db baseline rebuilt: {npages} pages in {time.time() - t0:.1f}s")

    def _patch(self, frames):
        npages = self.meta["npages"]
        with open(self.path, "r+b") as g:
            for pgno, page in frames:
                if pgno > npages:
                    g.seek(npages * PAGE)
                    g.write(b"\x00" * (pgno - npages) * PAGE)
                    npages = pgno
                g.seek((pgno - 1) * PAGE)
                g.write(dc.decrypt_page(self.key, pgno, page))
        self.meta["npages"] = npages

    def sync(self):
        """把本地明文副本同步到企业微信当前状态。必要时重建基线。"""
        rebuilt = False
        if not self.exists():
            self.rebuild()
            rebuilt = True
        for _ in range(4):
            wal = parse_wal(os.path.join(self.data_dir, "message.db-wal"))
            if not wal or wal["committed"] == 0:
                if self.meta.get("salt") and wal is None:
                    self.rebuild()
                    rebuilt = True
                    continue
                return rebuilt
            salt_hex = wal["salt"].hex()
            if self.meta.get("salt") in ("", salt_hex):
                start = self.meta["applied"] if self.meta.get("salt") == salt_hex else 0
                if start > wal["committed"]:
                    self.rebuild()
                    rebuilt = True
                    continue
                new_frames = wal["frames"][start:wal["committed"]]
                if new_frames:
                    self._patch(new_frames)
                self.meta["salt"] = salt_hex
                self.meta["applied"] = wal["committed"]
                self._save_meta()
                return rebuilt
            # WAL 换代（发生 checkpoint 重置）：基线可能是旧世代，重建
            self.rebuild()
            rebuilt = True
        return rebuilt

    # ---------- sidecar 索引 ----------
    def idx_sync(self):
        """维护 message_idx.db：首次全量建立，之后按 message_id 增量追新。返回新增条数（首次为总量）。"""
        con = sqlite3.connect(self.idx_path)
        con.execute("pragma temp_store = memory")
        try:
            con.execute("create table if not exists idx(conversation_id text, server_id integer, message_id integer)")
            con.execute("create table if not exists meta(key text primary key, value integer)")
            row = con.execute("select value from meta where key='last_md'").fetchone()
            main = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            try:
                if row is None:
                    con.execute("delete from idx")
                    batch = []
                    last = 0
                    n = 0
                    for md_, sid, conv in main.execute(
                            "select message_id, server_id, conversation_id from message_table order by message_id"):
                        batch.append((conv, sid, md_))
                        last = md_
                        n += 1
                        if len(batch) >= 20000:
                            con.executemany("insert into idx(conversation_id, server_id, message_id) values(?,?,?)", batch)
                            con.commit()
                            batch.clear()
                    if batch:
                        con.executemany("insert into idx(conversation_id, server_id, message_id) values(?,?,?)", batch)
                    con.execute("create index if not exists idx_cs on idx(conversation_id, server_id)")
                    con.execute("insert or replace into meta(key, value) values('last_md', ?)", (last,))
                    con.commit()
                    return n
                last = row[0]
                n = 0
                while True:
                    rows = main.execute(
                        "select message_id, server_id, conversation_id from message_table where message_id > ? "
                        "order by message_id limit 5000", (last,)).fetchall()
                    if not rows:
                        break
                    con.executemany("insert into idx(conversation_id, server_id, message_id) values(?,?,?)",
                                    [(r[2], r[1], r[0]) for r in rows])
                    last = rows[-1][0]
                    n += len(rows)
                    if len(rows) < 5000:
                        break
                if n:
                    con.execute("insert or replace into meta(key, value) values('last_md', ?)", (last,))
                    con.commit()
                return n
            finally:
                main.close()
        finally:
            con.close()

    def fetch_conv(self, conv, begin, cur):
        """按索引点查某会话在 [begin, cur] 内的未读消息正文（毫秒级）。
        返回 [(server_id, sender_id, conversation_id, content_type, send_time, content)]"""
        idx = sqlite3.connect(f"file:{self.idx_path}?mode=ro", uri=True)
        idx.execute("pragma temp_store = memory")
        try:
            ids = [r[0] for r in idx.execute(
                "select message_id from idx where conversation_id = ? and server_id between ? and ? order by server_id",
                (conv, begin, cur))]
        finally:
            idx.close()
        if not ids:
            return []
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        con.execute("pragma temp_store = memory")
        try:
            out = []
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                q = ("select server_id, sender_id, conversation_id, content_type, send_time, content "
                     "from message_table where message_id in (%s)" % ",".join("?" * len(chunk)))
                out.extend(con.execute(q, chunk).fetchall())
        finally:
            con.close()
        out.sort(key=lambda r: r[0])
        return out


_TAG_SUFFIX = re.compile(r"(外部|@微信|微信|@企业微信|企业)+$")


def _norm(s):
    t = (s or "").strip().lower().replace(" ", "")
    for _ in range(3):
        t = re.sub(r"[\s\.．。…·・•∙]+$", "", t)
        t = _TAG_SUFFIX.sub("", t)
    return t


def _core(s):
    return re.sub(r"[（(].*?[)）]", "", s or "").strip()


class DataSource:
    def __init__(self, log=print):
        self.log = log
        self.lock = threading.RLock()
        self.status = "启动中…"
        self.account = None
        self.self_id = None
        self.msgs_ready = False
        self._key = None
        self._data_dir = None
        self._workdir = None
        self._msgstore = None
        self._names = {}
        self._member_nicks = {}
        self._conv_names = {}
        self.unread = {}
        self._conv_msgs = {}     # conv -> [msg...]，仅悬停时按需填充
        self._unread_sig = None
        self._stat_sig = None
        self._idx_ready = False
        self.last_refresh = 0

    # ---------- 线程入口 ----------
    def run(self, stop):
        while not stop.is_set():
            t0 = time.time()
            try:
                self._cycle()
            except Exception as e:
                self.log("db cycle error", repr(e))
            stop.wait(max(0.15, 0.5 - (time.time() - t0)))

    def _set_status(self, s):
        if self.status != s:
            self.status = s
            self.log("status:", s)

    def _cycle(self):
        main = wu.find_main()
        if not main:
            self._set_status("未找到企业微信窗口")
            self._acct_cache = None
            return
        # 枚举进程打开的文件（psutil open_files）约 0.4s/次，按 PID 缓存 30 秒，避免每 0.5s 重复扫
        now = time.time()
        ent = getattr(self, "_acct_cache", None)
        if ent and ent[0] == main["pid"] and now - ent[1] < 30.0:
            acct, data_dir = ent[2], ent[3]
        else:
            acct, data_dir = wu.account_for_pid(main["pid"])
            self._acct_cache = (main["pid"], now, acct, data_dir) if acct else None
        if not acct:
            self._set_status("未识别到企业微信账号数据目录")
            return
        if acct != self.account:
            self._switch(acct, data_dir, main["pid"])
        if self.account:
            self._refresh()

    # ---------- 账号/密钥/基线 ----------
    def _load_keystore(self):
        try:
            return json.load(open(KEYSTORE))
        except Exception:
            pass
        try:
            if os.path.exists(LEGACY_KEYSTORE):   # 迁移旧缓存
                ks = json.load(open(LEGACY_KEYSTORE))
                os.makedirs(os.path.dirname(KEYSTORE), exist_ok=True)
                json.dump(ks, open(KEYSTORE, "w"))
                return ks
        except Exception:
            pass
        return {}

    def _switch(self, acct, data_dir, pid):
        self.account = None
        self._stat_sig = None
        self._unread_sig = None
        self._idx_ready = False
        self.msgs_ready = False
        with self.lock:
            self._conv_msgs = {}
        self._set_status(f"账号 {acct}：准备中…")
        workdir = os.path.join(WORKROOT, acct)
        os.makedirs(workdir, exist_ok=True)
        ks = self._load_keystore()
        key = bytes.fromhex(ks[acct]) if acct in ks else None
        if key is None:
            self._set_status("首次使用：从进程内存取密钥…")
            try:
                key = keyfind.find_key(pid, os.path.join(data_dir, "session.db"), self.log)
            except Exception as e:
                self.log("keyfind error", repr(e))
                key = None
            if key is None:
                self._set_status("取密钥失败，稍后重试")
                return
            ks[acct] = key.hex()
            os.makedirs(os.path.dirname(KEYSTORE), exist_ok=True)
            json.dump(ks, open(KEYSTORE, "w"))
        self._key = key
        self._data_dir = data_dir
        self._workdir = workdir
        self.self_id = int(acct)
        self._load_names()
        self._msgstore = MessageStore(data_dir, key, workdir, self.log)
        if not self._msgstore.exists():
            self._set_status("首次解密消息库（约 10–30 秒）…")
            self._msgstore.rebuild()
        self.account = acct

    def _load_names(self):
        names = {}
        try:
            path = snapshot_small(self._data_dir, "user.db", self._key, self._workdir)
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            con.text_factory = lambda b: b.decode("utf-8", "replace")
            for uid, name, en in con.execute("select id, name, english_name from user_table"):
                nm = (name or "").strip()
                en = (en or "").strip()
                if nm:
                    names[int(uid)] = f"{nm}({en})" if en else nm
            for uid, nick in con.execute("select user_id, nick_name from wx_friend where nick_name != ''"):
                names.setdefault(int(uid), nick)
            try:
                for uid, remarks, real in con.execute("select user_id, remarks, real_remarks from external_user_relation_v3"):
                    v = (remarks or "").strip() or (real or "").strip()
                    if v:
                        names.setdefault(int(uid), v)
            except Exception:
                pass
            con.close()
        except Exception as e:
            self.log("load names error", repr(e))
        with self.lock:
            self._names = names

    # ---------- 后台刷新（廉价路径，不扫正文表） ----------
    def _stat_now(self):
        sig = []
        for p in (os.path.join(self._data_dir, "session.db"), os.path.join(self._data_dir, "session.db-wal"),
                  os.path.join(self._data_dir, "message.db-wal")):
            try:
                st = os.stat(p)
                sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append(None)
        return tuple(sig)

    def _refresh_session_files(self):
        try:
            path = snapshot_small(self._data_dir, "session.db", self._key, self._workdir)
        except Exception as e:
            self.log("session snapshot error", repr(e))
            return None
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        try:
            conv_names = {}
            for cid, name in con.execute("select id, name from conversation_table"):
                nm = (name or "").strip()
                if not nm and cid.startswith("S:"):
                    ids = [int(part) for part in cid[2:].split("_") if part.isdigit()]
                    peer = next((i for i in ids if i != self.self_id), None)
                    if peer is None and ids:
                        peer = self.self_id  # 自聊会话 S:self_self
                    if peer is not None:
                        nm = self._names.get(peer, "")
                if nm:
                    conv_names[cid] = nm
            unread = {}
            for cid, cnt, beg, cur, lmt in con.execute(
                    "select u.conversation_id, u.unread_count, u.begin_cursor, u.current_cursor, c.last_message_time "
                    "from unread_conversation_table u left join conversation_table c on c.id = u.conversation_id "
                    "where u.unread_count > 0"):
                nm = conv_names.get(cid)
                if not nm:
                    continue  # 文档/机器人等无名称会话不预览
                unread[cid] = dict(name=nm, count=int(cnt), begin=int(beg), cur=int(cur), last_time=lmt or 0)
            nicks = {}
            for cid, uid, nn in con.execute("select conversation_id, user_id, nick_name from conversation_user_table where nick_name != ''"):
                nicks[(cid, int(uid))] = nn
        finally:
            con.close()
        return conv_names, unread, nicks

    def _sender(self, conv, sender):
        try:
            sender = int(sender)
        except Exception:
            return str(sender)
        if sender == self.self_id:
            return "我"
        nm = self._names.get(sender) or self._member_nicks.get((conv, sender))
        return nm or ("成员" + str(sender)[-4:])

    def _mk_msg(self, row):
        sid, sender, conv, ctype, ts, content = row
        text, has_text = md.decode_text(content, ctype)
        return dict(sid=sid, ts=ts, time=md.fmt_ts(ts), sender=self._sender(conv, sender),
                    text=text, has_text=has_text)

    def _refresh(self):
        sig_stat = self._stat_now()
        if sig_stat == self._stat_sig and self._unread_sig is not None and self._idx_ready:
            return  # 企业微信的会话/消息文件都没变
        parsed = self._refresh_session_files()
        if parsed is None:
            return
        conv_names, unread, nicks = parsed
        with self.lock:
            self._conv_names = conv_names
            self._member_nicks = nicks
        # message.db：WAL 增量同步（约 70ms）
        try:
            self._msgstore.sync()
        except sqlite3.DatabaseError as e:
            self.log("msgstore sync error, rebuild:", repr(e))
            self._msgstore.rebuild()
            self._msgstore.sync()
        # sidecar 索引：首次全量建立（约几秒），之后按 message_id 增量（约 1ms）
        if not self._idx_ready:
            self._set_status("建立消息索引…")
            t0 = time.time()
            n = self._msgstore.idx_sync()
            self._idx_ready = True
            self.msgs_ready = True
            self.log(f"message index built: {n} rows in {time.time() - t0:.1f}s")
        else:
            self._msgstore.idx_sync()
        sig_unread = {cid: (u["count"], u["begin"], u["cur"]) for cid, u in unread.items()}
        if sig_unread != self._unread_sig:
            old = self._unread_sig or {}
            with self.lock:
                for cid in list(self._conv_msgs):
                    u = unread.get(cid)
                    if not u or old.get(cid) != (u["count"], u["begin"], u["cur"]):
                        self._conv_msgs.pop(cid, None)  # 已读或区间变化：作废缓存，下次悬停再取
            self._unread_sig = sig_unread
        with self.lock:  # 未读状态与正文缓存同锁发布
            self.unread = unread
            self._set_status("运行中")
            self.last_refresh = time.time()
        self._stat_sig = sig_stat

    # ---------- 按需取正文（悬停停留后由 UI 线程调用） ----------
    def get_messages(self, conv):
        """按 sidecar 索引点查该会话未读正文并写入缓存；返回消息列表。索引未就绪返回 None。"""
        if not self.msgs_ready:
            return None
        with self.lock:
            u = self.unread.get(conv)
        if not u:
            return []
        try:
            rows = self._msgstore.fetch_conv(conv, u["begin"], u["cur"])
        except sqlite3.Error as e:
            self.log("fetch_conv error", repr(e))
            return None
        msgs = [self._mk_msg(r) for r in rows]
        with self.lock:
            cur_u = self.unread.get(conv)
            if cur_u and (cur_u["count"], cur_u["begin"], cur_u["cur"]) == (u["count"], u["begin"], u["cur"]):
                self._conv_msgs[conv] = msgs
        return msgs

    # ---------- 查询（供悬停卡片调用） ----------
    def lookup(self, ocr_name):
        info, _ = self.lookup_scored(ocr_name)
        return info

    def lookup_scored(self, ocr_name):
        """把一段 OCR 文本匹配到本地会话名。返回 (info 或 None, score)；score 越小越可信：0 完全一致 / 1 去括号一致 / 2 前缀 / 3 相似度。"""
        k = _norm(ocr_name)
        if not k:
            return None, None
        with self.lock:
            names = dict(self._conv_names)
            unread = dict(self.unread)
            msgs_cache = dict(self._conv_msgs)
            status = self.status
            ready = self.account is not None
        if not names:
            return None, None

        def rank(cid):
            u = unread.get(cid)
            return (0 if u else 1, -(u["last_time"] if u else 0))

        kc = _norm(_core(k))

        def score(nm):
            n = _norm(nm)
            if n == k:
                return 0
            if _norm(_core(nm)) == kc:
                return 1
            if len(k) >= 3 and (n.startswith(k) or (k.startswith(n) and len(n) >= 3)):
                return 2
            return None

        scored = [(s, cid) for cid, nm in names.items() if (s := score(nm)) is not None]
        cands = [(s, cid) for s, cid in sorted(scored, key=lambda t: (t[0], rank(t[1])))]
        if not cands and len(k) >= 4:
            pool = {_norm(nm): cid for cid, nm in names.items()}
            close = difflib.get_close_matches(k, list(pool), n=1, cutoff=0.78)
            if close:
                cands = [(3, pool[close[0]])]
        if not cands:
            return None, None
        sc, cid = cands[0]
        u = unread.get(cid)
        info = dict(conv=cid, name=names[cid], unread=u["count"] if u else 0,
                    msgs=msgs_cache.get(cid) if u else [], is_unread=bool(u), ready=ready, status=status)
        return info, sc
