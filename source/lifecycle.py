"""Durable process lifecycle, independent of Tk and browser progress."""
from contextlib import contextmanager
from datetime import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid


class DurableLogHandler(RotatingFileHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()
        os.fsync(self.stream.fileno())

    def handleError(self, record):
        raise OSError("实时日志文件写入失败") from None


def setup_logging(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("YSUAutoNetV3")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in logger.handlers[:]:
        handler.close()
        logger.removeHandler(handler)
    handler = DurableLogHandler(folder / "app.log", maxBytes=2_000_000,
                                backupCount=7, encoding="utf-8")
    handler.setFormatter(logging.Formatter(
        "[%(asctime)s] pid=%(process)d %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    return logger


class RunSession:
    """Only a completed quit writes normal=1. Kills leave a durable dirty row."""
    def __init__(self, path, version, clock=time.time, pid=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.version, self.clock = version, clock
        self.id = uuid.uuid4().hex
        self.account = None
        self.last_heartbeat = self.clock()
        self.failed = threading.Event()
        self.stop = threading.Event()
        self.thread = None
        self.on_error = None
        self.closed = False
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS run_sessions(
                id TEXT PRIMARY KEY, version TEXT NOT NULL, pid INTEGER NOT NULL,
                started REAL NOT NULL, heartbeat REAL NOT NULL, ended REAL,
                normal INTEGER NOT NULL DEFAULT 0, reported INTEGER NOT NULL DEFAULT 0,
                account TEXT, error TEXT NOT NULL DEFAULT '')""")
            db.execute("BEGIN IMMEDIATE")
            try:
                self.had_unclean = bool(db.execute(
                    "SELECT 1 FROM run_sessions WHERE normal=0 AND reported=0 LIMIT 1").fetchone())
                db.execute("UPDATE run_sessions SET ended=? WHERE ended IS NULL AND normal=0",
                           (self.last_heartbeat,))
                db.execute("INSERT INTO run_sessions(id,version,pid,started,heartbeat) VALUES(?,?,?,?,?)",
                           (self.id, version, pid or os.getpid(), self.last_heartbeat, self.last_heartbeat))
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            yield db
        finally:
            db.close()

    def attach(self, ledger):
        self.account = ledger.account
        reports = []
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE run_sessions SET account=? WHERE id=?", (self.account,self.id))
                rows = db.execute("SELECT id,version,started,heartbeat,account,error FROM run_sessions WHERE normal=0 AND reported=0 AND id!=?",
                                  (self.id,)).fetchall()
                for ident,version,started,last,account,error in rows:
                    account = account or self.account
                    when = datetime.fromtimestamp(last).strftime("%Y-%m-%d %H:%M:%S")
                    began = datetime.fromtimestamp(started).strftime("%Y-%m-%d %H:%M:%S")
                    message = (f"检测到上次程序未正常退出（v{version}）；启动于 {began}，最后心跳 {when}。"
                               "可能为闪退、强制结束或系统关机；准确退出时间未知，空白期间不补造重连。")
                    if error: message += " 已保存异常类型：" + error
                    state = db.execute("SELECT state FROM connection WHERE id=?", (account,)).fetchone()
                    db.execute("INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key) VALUES(?,?,?,?,?,?)",
                               (account,self.clock(),"crash",int(bool(state and state[0]==-1)),message,"run:"+ident+":crash"))
                    db.execute("UPDATE run_sessions SET reported=1 WHERE id=?",(ident,))
                    reports.append(message)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return reports

    def pulse(self):
        now = self.clock()
        with self._db() as db:
            db.execute("UPDATE run_sessions SET heartbeat=? WHERE id=? AND normal=0 AND ended IS NULL",
                       (now,self.id))
        self.last_heartbeat = now

    def start_heartbeat(self):
        def loop():
            while not self.stop.wait(5):
                try: self.pulse()
                except Exception:
                    self.failed.set()
                    if self.on_error: self.on_error()
                    return
        self.thread = threading.Thread(target=loop,name="durable-heartbeat",daemon=True)
        self.thread.start()

    def stop_heartbeat(self):
        self.stop.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(10)
            if self.thread.is_alive(): raise RuntimeError("心跳线程未结束")

    def record_error(self, error_type):
        # Exception values, locals and request bodies may contain credentials.
        error_type = str(error_type)[:100]
        with self._db() as db:
            db.execute("UPDATE run_sessions SET error=?,normal=0,reported=0 WHERE id=?",(error_type,self.id))

    def clean_exit(self):
        self.stop_heartbeat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                now=self.clock()
                if self.account:
                    db.execute("INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key) VALUES(?,?,?,?,?,?)",
                               (self.account,now,"program_exit",0,"程序正常退出；监控线程已结束，日志已同步保存","run:"+self.id+":exit"))
                db.execute("UPDATE run_sessions SET normal=1,ended=?,heartbeat=? WHERE id=?",
                           (now,now,self.id))
                db.execute("COMMIT")
                self.closed=True
            except BaseException:
                db.execute("ROLLBACK")
                raise
