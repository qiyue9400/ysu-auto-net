"""Persistent, fail-closed login limits. No network operations in this module."""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from contextlib import contextmanager

VERSION = "3.9.3"
LIMIT = 5  # Includes the first attempt. Intentionally not configurable.
WINDOW = 24 * 3600
BACKOFF = (60, 180, 600, 1800, 3600)


class Denied(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


def check_cancel(stop):
    if stop.is_set():
        raise Cancelled("监控已停止")


def data_dir(test=False):
    # Production always uses the original durable directory. Test overrides
    # must not accidentally divert a real launch into disposable test data.
    if test:
        return Path(os.environ.get('YSU_V3_DATA_DIR') or str(Path(os.environ.get('APPDATA',str(Path.home())))/'YSUAutoNetV3'))
    from storage import stable_home
    return stable_home()


class Ledger:
    """All reservations are committed BEFORE browser activity; no refund on crashes."""
    def __init__(self, path, account, clock=time.time):
        self.path = Path(path)
        self.account = hashlib.sha256(account.strip().encode()).hexdigest()
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS account(
                id TEXT PRIMARY KEY, episode INTEGER NOT NULL DEFAULT 0,
                paused TEXT NOT NULL DEFAULT '', next_at REAL NOT NULL DEFAULT 0,
                last_seen REAL NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS attempts(
                id INTEGER PRIMARY KEY, account TEXT NOT NULL,
                ts REAL NOT NULL, outcome TEXT NOT NULL DEFAULT 'reserved');
              CREATE INDEX IF NOT EXISTS attempts_account ON attempts(account,ts);
              CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, account TEXT NOT NULL, ts REAL NOT NULL,
                kind TEXT NOT NULL, offline INTEGER NOT NULL, message TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS events_account ON events(account,ts);
              CREATE TABLE IF NOT EXISTS connection(
                id TEXT PRIMARY KEY, state INTEGER NOT NULL DEFAULT 0);
            """)
            db.execute("INSERT OR IGNORE INTO account(id) VALUES(?)", (self.account,))
            db.execute("INSERT OR IGNORE INTO connection(id) VALUES(?)", (self.account,))
            if 'source_key' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN source_key TEXT')
            if 'period_end' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN period_end REAL')
            if 'attempt_id' not in {r[1] for r in db.execute('PRAGMA table_info(events)')}:
                db.execute('ALTER TABLE events ADD COLUMN attempt_id INTEGER')
            attempt_columns={r[1] for r in db.execute('PRAGMA table_info(attempts)')}
            for name,definition in (('finished_at','REAL'),('detail',"TEXT NOT NULL DEFAULT ''")):
                if name not in attempt_columns:db.execute(f'ALTER TABLE attempts ADD COLUMN {name} {definition}')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS attempt_event ON events(account,attempt_id,kind) WHERE attempt_id IS NOT NULL')
            connection_columns={r[1] for r in db.execute('PRAGMA table_info(connection)')}
            for name,definition in (('monitor_active','INTEGER NOT NULL DEFAULT 0'),('heartbeat','REAL NOT NULL DEFAULT 0')):
                if name not in connection_columns:db.execute(f'ALTER TABLE connection ADD COLUMN {name} {definition}')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS event_source ON events(source_key) WHERE source_key IS NOT NULL')
            db.execute("INSERT OR IGNORE INTO events(account,ts,kind,offline,message) SELECT ?,?,'recording_started',0,'新版开始记录；更早的历史未纳入统计' WHERE NOT EXISTS(SELECT 1 FROM events WHERE account=?)",
                       (self.account,self.clock(),self.account))

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def status(self):
        with self._db() as db:
            episode, paused, next_at, last = db.execute(
                "SELECT episode,paused,next_at,last_seen FROM account WHERE id=?",
                (self.account,)).fetchone()
            now = max(self.clock(), last)
            used = db.execute("SELECT COUNT(*) FROM attempts WHERE account=? AND ts>?",
                              (self.account, now-WINDOW)).fetchone()[0]
            return dict(episode=episode, paused=paused, next_at=next_at,
                        used=used, remaining=max(0, LIMIT-used), now=now)

    def reserve(self, stop=None):
        if stop is not None:
            check_cancel(stop)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                episode, paused, next_at, last = db.execute(
                    "SELECT episode,paused,next_at,last_seen FROM account WHERE id=?",
                    (self.account,)).fetchone()
                if self.clock() < last-60:
                    raise Denied("系统时间回退，已阻止自动登录，请检查电脑时间")
                now = max(self.clock(), last)
                used = db.execute("SELECT COUNT(*) FROM attempts WHERE account=? AND ts>?",
                                  (self.account, now-WINDOW)).fetchone()[0]
                if paused:
                    raise Denied(paused)
                if episode >= LIMIT or used >= LIMIT:
                    raise Denied("已达 5 次上限；不会自动重试，24 小时配额也不能手动清零")
                if now < next_at:
                    raise Denied(f"重试冷却中，还需 {int(next_at-now)+1} 秒")
                if stop is not None:
                    check_cancel(stop)
                cur = db.execute("INSERT INTO attempts(account,ts) VALUES(?,?)", (self.account, now))
                db.execute("UPDATE account SET episode=episode+1,next_at=?,last_seen=? WHERE id=?",
                           (now+BACKOFF[min(episode, 4)], now, self.account))
                db.execute("INSERT INTO events(account,ts,kind,offline,message,attempt_id) VALUES(?,?,?,?,?,?)",
                           (self.account,now,'retry',1,f"开始自动重连尝试 #{cur.lastrowid}；本次 {episode+1}/5，最近 24 小时 {used+1}/5",cur.lastrowid))
                db.execute("COMMIT")
                return cur.lastrowid
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def finish(self, attempt_id, outcome, pause="", detail=""):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                current=db.execute('SELECT outcome FROM attempts WHERE id=? AND account=?',(attempt_id,self.account)).fetchone()
                if current is None or current[0]!='reserved':
                    db.execute('COMMIT');return False
                row = db.execute("SELECT episode FROM account WHERE id=?", (self.account,)).fetchone()
                now=self.clock()
                db.execute("UPDATE attempts SET outcome=?,finished_at=?,detail=? WHERE id=? AND account=?",
                           (outcome[:80], now, detail, attempt_id, self.account))
                message=f"自动重连尝试 #{attempt_id} 结束："+(detail or outcome)
                db.execute("INSERT INTO events(account,ts,kind,offline,message,attempt_id) VALUES(?,?,?,?,?,?)",
                           (self.account,now,'retry_result',1,message,attempt_id))
                if not pause and outcome != "success" and row[0] >= LIMIT:
                    pause = "已连续尝试 5 次，自动登录已暂停；请人工处理"
                if pause:
                    db.execute("UPDATE account SET paused=? WHERE id=?", (pause, self.account))
                    db.execute("INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)",
                               (self.account,now,'paused',1,pause))
                db.execute("COMMIT")
                return True
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def pause(self, reason):
        with self._db() as db:
            db.execute("UPDATE account SET paused=? WHERE id=?", (reason, self.account))

    def stable_online(self):
        # Called ONLY after a real external response. Keep rolling usage/cooldown.
        with self._db() as db:
            db.execute("UPDATE account SET episode=0,paused='' WHERE id=?", (self.account,))

    def add_event(self, message, kind="info", offline=False):
        with self._db() as db:
            db.execute("INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)",
                       (self.account,self.clock(),kind,int(offline),message))

    def connection_state(self):
        with self._db() as db:
            return db.execute("SELECT state FROM connection WHERE id=?",(self.account,)).fetchone()[0]

    def reserve_wifi_handoff(self, message):
        """Record at most one active handoff within a confirmed outage."""
        with self._db() as db:
            row=db.execute("""
                INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key)
                SELECT e.account,?,'wifi',1,?, 'wifi-handoff:' || e.account || ':' || e.id
                FROM events e JOIN connection c ON c.id=e.account
                WHERE e.account=? AND e.kind='disconnected' AND c.state=-1
                ORDER BY e.ts DESC,e.id DESC LIMIT 1
                """,(self.clock(),message,self.account))
            return row.rowcount==1

    def confirm_connection(self, online):
        """One confirmed outage per transition, including across app restarts."""
        new = 1 if online else -1
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                old=db.execute("SELECT state FROM connection WHERE id=?",(self.account,)).fetchone()[0]
                db.execute("UPDATE connection SET state=? WHERE id=?",(new,self.account))
                changed=(old!=new)
                if changed and (not online or old==-1):
                    kind="recovered" if online else "disconnected"
                    message="网络已恢复（自动、手动或系统恢复）" if online else "连续 3 次检测失败，确认一次断网"
                    db.execute("INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)",
                               (self.account,self.clock(),kind,int(not online),message))
                db.execute("COMMIT")
                return changed,old
            except BaseException:
                db.execute("ROLLBACK");raise

    def statistics(self):
        with self._db() as db:
            disconnected=db.execute("SELECT COUNT(*) FROM events WHERE account=? AND kind='disconnected'",(self.account,)).fetchone()[0]
            recovered=db.execute("SELECT COUNT(*) FROM events WHERE account=? AND kind='recovered'",(self.account,)).fetchone()[0]
            attempts=db.execute("SELECT COUNT(*) FROM attempts WHERE account=?",(self.account,)).fetchone()[0]
            attempts+=db.execute("SELECT COUNT(*) FROM events WHERE account=? AND kind='legacy_attempt'",(self.account,)).fetchone()[0]
            now=self.clock()
            recent={}
            for key,days in (("day",1),("week",7),("month",30)):
                recent[key]=db.execute("SELECT COUNT(*) FROM events WHERE account=? AND kind='disconnected' AND ts>=? AND ts<=?",(self.account,now-days*86400,now)).fetchone()[0]
            since=db.execute("SELECT MIN(ts) FROM events WHERE account=?",(self.account,)).fetchone()[0]
            return dict(disconnected=disconnected,reconnected=attempts,recovered=recovered,
                        maximum=LIMIT,recording_since=since,**recent)

    def query_events(self, start=None, end=None, offline_only=False):
        # Half-open [start,end): a selected end date includes that whole calendar day.
        sql="SELECT ts,kind,offline,message FROM events WHERE account=?"
        params=[self.account]
        if start is not None:sql+=" AND ts>=?";params.append(start)
        if end is not None:sql+=" AND ts<?";params.append(end)
        if offline_only:sql+=" AND offline=1"
        sql+=" ORDER BY ts,id"
        with self._db() as db:
            return db.execute(sql,params).fetchall()

    def outage_timeline(self, start=None, end=None):
        # Pair using the COMPLETE transition history before filtering by overlap.
        # Thus a recovery outside the selected date range is still paired correctly.
        with self._db() as db:
            rows=db.execute("SELECT ts,kind FROM events WHERE account=? AND kind IN ('disconnected','recovered','coverage_gap') ORDER BY ts,id",(self.account,)).fetchall()
            attempts=[row[0] for row in db.execute("SELECT ts FROM attempts WHERE account=? ORDER BY ts",(self.account,))]
            attempts += [row[0] for row in db.execute("SELECT ts FROM events WHERE account=? AND kind='legacy_attempt'",(self.account,))]
        outages=[];current=None
        for ts,kind in rows:
            if kind=="disconnected":
                if current is None:current=ts
            elif current is not None:
                if kind=='coverage_gap':
                    outages.append((current,None,ts,True))
                else:
                    outages.append((current,ts,ts,False))
                current=None
        if current is not None:outages.append((current,None,self.clock(),False))
        result=[]
        for began,recovered,observed_until,missing in outages:
            if start is not None and observed_until<start:continue
            if end is not None and began>=end:continue
            until=observed_until
            retries=sum(1 for ts in attempts if began<=ts<=until)
            result.append(dict(start=began,end=recovered,duration=None if missing else max(0,until-began),
                               attempts=retries,missing_recovery=missing,observed_until=observed_until))
        return list(reversed(result))

    def import_events(self, rows):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                before=db.total_changes
                db.executemany('INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key,period_end) VALUES(?,?,?,?,?,?,?)',
                               [(self.account,*row,*([] if len(row)==6 else [None])) for row in rows])
                added=db.total_changes-before
                db.execute('COMMIT')
                return added
            except BaseException:
                db.execute('ROLLBACK');raise

    def mark_monitor(self,running):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                old=db.execute('SELECT monitor_active FROM connection WHERE id=?',(self.account,)).fetchone()[0]
                if bool(old)!=bool(running):
                    kind='monitor_started' if running else 'monitor_stopped'
                    text='监控开启' if running else '监控关闭期间开始；不推断网络状态'
                    db.execute('INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)',(self.account,self.clock(),kind,0,text))
                    state=db.execute('SELECT state FROM connection WHERE id=?',(self.account,)).fetchone()[0]
                    if not running and state==-1:
                        db.execute('INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)',
                                   (self.account,self.clock(),'coverage_gap',0,'监控关闭期间开始，后续网络通断未记录'))
                db.execute('UPDATE connection SET monitor_active=?,heartbeat=? WHERE id=?',(int(running),self.clock(),self.account))
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK');raise

    def heartbeat(self):
        with self._db() as db:
            db.execute('UPDATE connection SET heartbeat=? WHERE id=?',(self.clock(),self.account))

    def recover_previous_session(self, report_unclean=True):
        # Only called AFTER the cross-process instance lock is acquired.
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                active,last=db.execute('SELECT monitor_active,heartbeat FROM connection WHERE id=?',(self.account,)).fetchone()
                if active:
                    if report_unclean:
                        when=time.strftime('%Y-%m-%d %H:%M:%S',time.localtime(last or self.clock()))
                        db.execute('INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key) VALUES(?,?,?,?,?,?)',
                                   (self.account,self.clock(),'crash',0,f'发现旧版监控未记录正常停止；最后监控心跳 {when}。旧版未保存进程退出标记，退出方式与准确时间未知。',f'legacy-unclean:{self.account}:{last}'))
                    db.execute('INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)',
                               (self.account,last or self.clock(),'monitor_stopped',0,'上次会话结束于最后心跳之后，归入监控关闭期间'))
                    db.execute('UPDATE connection SET monitor_active=0 WHERE id=?',(self.account,))
                    state=db.execute('SELECT state FROM connection WHERE id=?',(self.account,)).fetchone()[0]
                    if state==-1:
                        db.execute('INSERT INTO events(account,ts,kind,offline,message) VALUES(?,?,?,?,?)',
                                   (self.account,last or self.clock(),'coverage_gap',0,'监控关闭期间，最后心跳之后的网络状态未记录'))
                # Repair only evidence already committed to the attempt table.
                # A reserve and its visible start event are atomic from v3.1 on.
                for ident,ts,outcome in db.execute('SELECT id,ts,outcome FROM attempts WHERE account=?',(self.account,)).fetchall():
                    linked=db.execute("SELECT 1 FROM events WHERE account=? AND attempt_id=? AND kind='retry'",(self.account,ident)).fetchone()
                    if not linked:
                        old=db.execute("SELECT id FROM events WHERE account=? AND kind='retry' AND attempt_id IS NULL AND ts>=? AND ts<? ORDER BY ts LIMIT 1",(self.account,ts,ts+5)).fetchone()
                        if old:db.execute('UPDATE events SET attempt_id=? WHERE id=?',(ident,old[0]))
                        else:db.execute('INSERT INTO events(account,ts,kind,offline,message,attempt_id) VALUES(?,?,?,?,?,?)',
                                        (self.account,ts,'retry',1,f'恢复已落盘的自动尝试 #{ident} 开始记录；不补造未知结果',ident))
                    if outcome=='reserved':
                        db.execute("UPDATE attempts SET outcome='interrupted',detail='程序中断，结果未知；计数保留' WHERE id=?",(ident,))
                        db.execute('INSERT OR IGNORE INTO events(account,ts,kind,offline,message,attempt_id) VALUES(?,?,?,?,?,?)',
                                   (self.account,self.clock(),'retry_result',1,f'上次自动尝试 #{ident} 未记录结束，程序已中断；是否提交及结果未知，尝试次数保留',ident))
                db.execute('COMMIT')
            except BaseException:
                db.execute('ROLLBACK');raise

    def axis_items(self,start=None,include_attempts=False):
        result=[]
        for row in self.outage_timeline():
            result.append(dict(kind='outage',start=row['start'],end=row['end'],
                title='断网期间',detail=f"重连尝试 {row['attempts']} 次",
                missing=row['missing_recovery'],duration=row['duration'],
                filter_end=row['observed_until'] if row['missing_recovery'] else (row['end'] or self.clock())))
        kinds=['monitor_started','monitor_stopped','recovered','paused','program_start','program_exit','crash','error','diagnostic','retry_result']
        if include_attempts:kinds+=['retry','legacy_attempt']
        placeholders=','.join('?' for _ in kinds)
        with self._db() as db:
            rows=db.execute(f'SELECT ts,kind,message FROM events WHERE account=? AND kind IN ({placeholders}) ORDER BY ts,id',(self.account,*kinds)).fetchall()
            gaps=db.execute("SELECT ts,period_end,message FROM events WHERE account=? AND kind='coverage_gap' AND source_key IS NOT NULL ORDER BY ts,id",(self.account,)).fetchall()
        for ts,end,message in gaps:
            result.append(dict(kind='off',start=ts,end=end,title='监控关闭期间',detail=message,missing=False,duration=(end-ts) if end is not None else None))
        stopped=None
        labels={'monitor_started':'监控开启','recovered':'网络恢复','paused':'自动登录暂停',
                'program_start':'程序启动','program_exit':'正常退出','crash':'上次异常退出',
                'error':'运行异常','retry':'自动重连尝试','retry_result':'重连结果','legacy_attempt':'旧版重连尝试','diagnostic':'错误诊断已保存'}
        for ts,kind,message in rows:
            if kind=='monitor_stopped':
                if stopped is None:stopped=ts
                continue
            if kind=='monitor_started' and stopped is not None:
                result.append(dict(kind='off',start=stopped,end=ts,title='监控关闭期间',detail='此期间不统计网络通断',missing=False,duration=ts-stopped))
                stopped=None
            result.append(dict(kind=kind,start=ts,end=ts,title=labels.get(kind,kind),detail=message.split('\n')[0],missing=False,duration=0))
        if stopped is not None:
            result.append(dict(kind='off',start=stopped,end=None,title='监控关闭期间',detail='尚未重新开启监控；不推断网络状态',missing=False,duration=max(0,self.clock()-stopped)))
        if start is not None:
            result=[r for r in result if r.get('filter_end',r['end'] if r['end'] is not None else self.clock())>=start]
        return sorted(result,key=lambda r:r['start'],reverse=True)


class SubmitGate:
    """One credential-bearing request per reserved browser attempt."""
    def __init__(self, stop):
        self.stop = stop
        self.sent = False
        self.lock = threading.Lock()

    def take(self):
        with self.lock:
            if self.stop.is_set() or self.sent:
                return False
            self.sent = True
            return True


class InstanceLock:
    """Also hold both legacy names so preserved old programs cannot monitor."""
    NAMES = ("Local\\YSUAutoNetV3", "YSUAutoNetGUI", "YSUAutoNetWatcher")

    def __init__(self):
        self.handles = []

    def acquire(self):
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        k.CreateMutexW.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel = k
        for name in self.NAMES:
            ctypes.set_last_error(0)
            handle = k.CreateMutexW(None, False, name)
            error = ctypes.get_last_error()
            if not handle or error == 183:
                if handle:
                    k.CloseHandle(handle)
                self.release()
                return False
            self.handles.append(handle)
        return True

    def release(self):
        for handle in self.handles:
            self.kernel.CloseHandle(handle)
        self.handles.clear()


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


def protect(raw, decrypt=False):
    """Windows DPAPI: local to the current Windows user, never a cloud service."""
    from ctypes import wintypes
    buf = ctypes.create_string_buffer(raw)
    src = Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    dst = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    if decrypt:
        fn = crypt.CryptUnprotectData
        fn.argtypes = (ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob))
        ok = fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst))
    else:
        fn = crypt.CryptProtectData
        fn.argtypes = (ctypes.POINTER(Blob), wintypes.LPCWSTR, ctypes.c_void_p,
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob))
        ok = fn(ctypes.byref(src), "YSUAutoNetV3", None, None, None, 1, ctypes.byref(dst))
    fn.restype = wintypes.BOOL
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        k = ctypes.WinDLL("kernel32")
        k.LocalFree.argtypes = (ctypes.c_void_p,)
        k.LocalFree(dst.data)


def load_settings(root):
    path = Path(root) / "settings.dat"
    if path.exists():
        return json.loads(protect(path.read_bytes(), decrypt=True))
    legacy = Path(os.environ.get("APPDATA", "")) / "YSUAutoNet" / "config.json"
    cfg = json.loads(legacy.read_text(encoding="utf-8")) if legacy.exists() else {}
    return {"user": str(cfg.get("user", "")), "password": str(cfg.get("password", "")),
            "service": str(cfg.get("service", "中国电信")),
            "wifi_list": [{"ssid": str(w.get("ssid", ""))} for w in cfg.get("wifi_list", [])
                          if w.get("ssid")], "autostart": True, "monitor_enabled": True}


def save_settings(root, cfg):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "settings.dat"
    temp = root / "settings.new"
    temp.write_bytes(protect(json.dumps(cfg, ensure_ascii=False).encode("utf-8")))
    os.replace(temp, path)
