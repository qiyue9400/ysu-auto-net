"""One version-independent data home; additive recovery, never replace a live DB."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import sqlite3
import sys
import time
import uuid


def stable_home():
    return Path.home()/'ysu_auto_net'/'data'


def merge_history(target,source):
    """Merge committed evidence by identity, including colliding old attempt IDs."""
    target,source=Path(target),Path(source)
    if not source.exists() or source.resolve()==target.resolve():return 0
    src=sqlite3.connect(f'{source.as_uri()}?mode=ro',uri=True)
    src.row_factory=sqlite3.Row
    if src.execute('PRAGMA quick_check').fetchone()[0]!='ok':
        src.close();raise sqlite3.DatabaseError('历史来源数据库校验失败')
    if not target.exists():
        dst=sqlite3.connect(target);src.backup(dst);dst.close();src.close();return 1
    dst=sqlite3.connect(target,isolation_level=None);dst.row_factory=sqlite3.Row
    added=0
    try:
        dst.execute('PRAGMA synchronous=FULL');dst.execute('BEGIN IMMEDIATE')
        tables={r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        destination={r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'events' not in tables:return 0
        for table in ('account','connection'):
            if table not in tables:continue
            cols=[r[1] for r in dst.execute('PRAGMA table_info('+table+')')]
            for row in src.execute('SELECT * FROM '+table):
                shared=[k for k in cols if k in row.keys()]
                dst.execute(f'INSERT OR IGNORE INTO {table}({",".join(shared)}) VALUES({",".join("?" for _ in shared)})',[row[k] for k in shared])
                if table=='account':
                    dst.execute('UPDATE account SET next_at=MAX(next_at,?),last_seen=MAX(last_seen,?),episode=MAX(episode,?) WHERE id=?',
                                (row['next_at'],row['last_seen'],row['episode'],row['id']))
        mapping={}
        if 'attempts' in tables:
            cols=[r[1] for r in dst.execute('PRAGMA table_info(attempts)') if r[1]!='id']
            for row in src.execute('SELECT * FROM attempts ORDER BY id'):
                found=dst.execute('SELECT id,outcome FROM attempts WHERE account=? AND ts=?',(row['account'],row['ts'])).fetchone()
                if not found:
                    # A restored text log has whole-second timestamps. Prefer
                    # later recovered DB precision without counting it twice.
                    approx=dst.execute("SELECT id,outcome FROM attempts WHERE account=? AND ts>=? AND ts<=? AND detail LIKE '%原运行文本日志%' ORDER BY ABS(ts-?) LIMIT 1",
                        (row['account'],row['ts']-5,row['ts']+1,row['ts'])).fetchone() if 'detail' in cols else None
                    if approx:
                        found=approx
                        keys=[k for k in ('ts','outcome','finished_at','detail') if k in row.keys() and k in cols]
                        dst.execute('UPDATE attempts SET '+','.join(k+'=?' for k in keys)+' WHERE id=?',(*[row[k] for k in keys],found['id']))
                if found:
                    mapping[row['id']]=found['id']
                    if found['outcome']=='reserved' and row['outcome']!='reserved':
                        keys=[k for k in ('outcome','finished_at','detail') if k in row.keys() and k in cols]
                        dst.execute('UPDATE attempts SET '+','.join(k+'=?' for k in keys)+' WHERE id=?',(*[row[k] for k in keys],found['id']))
                else:
                    shared=[k for k in cols if k in row.keys()]
                    cur=dst.execute(f'INSERT INTO attempts({",".join(shared)}) VALUES({",".join("?" for _ in shared)})',[row[k] for k in shared])
                    mapping[row['id']]=cur.lastrowid;added+=1
        cols=[r[1] for r in dst.execute('PRAGMA table_info(events)') if r[1]!='id']
        for row in src.execute('SELECT * FROM events ORDER BY id'):
            if dst.execute('SELECT 1 FROM events WHERE account=? AND ts=? AND kind=? AND message=?',
                           (row['account'],row['ts'],row['kind'],row['message'])).fetchone():continue
            if row['kind'] in ('disconnected','recovered'):
                approx=dst.execute("SELECT id FROM events WHERE account=? AND kind=? AND ts>=? AND ts<=? AND message LIKE '[原运行文本日志]%' LIMIT 1",
                    (row['account'],row['kind'],row['ts']-1,row['ts']+1)).fetchone()
                if approx:
                    dst.execute('UPDATE events SET ts=?,message=? WHERE id=?',(row['ts'],row['message'],approx['id']))
                    continue
            shared=[k for k in cols if k in row.keys()];values=[row[k] for k in shared]
            if 'attempt_id' in shared and row['attempt_id'] is not None:
                values[shared.index('attempt_id')]=mapping.get(row['attempt_id'])
            cur=dst.execute(f'INSERT OR IGNORE INTO events({",".join(shared)}) VALUES({",".join("?" for _ in shared)})',values)
            added+=cur.rowcount
        if 'run_sessions' in tables and 'run_sessions' in destination:
            cols=[r[1] for r in dst.execute('PRAGMA table_info(run_sessions)')]
            for row in src.execute('SELECT * FROM run_sessions'):
                dst.execute(f'INSERT OR IGNORE INTO run_sessions({",".join(cols)}) VALUES({",".join("?" for _ in cols)})',[row[k] for k in cols])
        dst.execute('COMMIT')
        return added
    except BaseException:
        if dst.in_transaction:dst.execute('ROLLBACK')
        raise
    finally:
        src.close();dst.close()


def prepare_storage(folder,legacy=None,seed=None):
    folder=Path(folder);folder.mkdir(parents=True,exist_ok=True)
    legacy=Path(legacy) if legacy else Path(os.environ.get('APPDATA',str(Path.home())))/'YSUAutoNetV3'
    if seed is None and getattr(sys,'frozen',False):seed=Path(sys.executable).parent/'history-bootstrap.db'
    target=folder/'safety.db';state_path=folder/'storage.json'
    state=json.loads(state_path.read_text('utf-8')) if state_path.exists() else dict(id=uuid.uuid4().hex,sources={})
    for source in (Path(seed) if seed else None,legacy/'safety.db'):
        if not source or not source.exists() or source.resolve()==target.resolve():continue
        # A consistent backup is read before fingerprinting; never copy a DB mid-write.
        snap=folder/'migration-snapshot.db'
        src=sqlite3.connect(f'{source.resolve().as_uri()}?mode=ro',uri=True)
        dst=sqlite3.connect(snap)
        try:src.backup(dst)
        finally:src.close();dst.close()
        try:
            digest=hashlib.sha256(snap.read_bytes()).hexdigest()
            if state['sources'].get(str(source))!=digest:
                merge_history(target,snap.resolve());state['sources'][str(source)]=digest
        finally:snap.unlink(missing_ok=True)
    for name in ('settings.dat','browser-state.dat'):
        if not (folder/name).exists() and (legacy/name).exists():shutil.copy2(legacy/name,folder/name)
    for name in ('diagnostics','recordings'):
        source=legacy/name
        if source.exists() and source.resolve()!=(folder/name).resolve():
            for path in source.rglob('*'):
                if path.is_file():
                    destination=folder/name/path.relative_to(source)
                    if not destination.exists():
                        destination.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(path,destination)
    from diagnostics import durable_write
    durable_write(state_path,json.dumps(state,ensure_ascii=False,indent=2).encode('utf-8'))
    return state['id']


def export_state(folder,path):
    folder=Path(folder)
    db=sqlite3.connect(f'{(folder/"safety.db").resolve().as_uri()}?mode=ro',uri=True)
    result=dict(data_folder=str(folder.resolve()),database_id=os.stat(folder/'safety.db').st_ino,
                storage_id=json.loads((folder/'storage.json').read_text('utf-8'))['id'],
                events=db.execute('SELECT COUNT(*) FROM events').fetchone()[0],
                disconnects=[r[0] for r in db.execute("SELECT ts FROM events WHERE kind='disconnected' ORDER BY ts")],
                attempts=[list(r) for r in db.execute('SELECT ts,outcome FROM attempts ORDER BY ts')],
                integrity=db.execute('PRAGMA quick_check').fetchone()[0])
    db.close()
    from diagnostics import durable_write
    durable_write(path,json.dumps(result,ensure_ascii=False,indent=2).encode('utf-8'))


def recover_runtime_log(ledger,path):
    """Recover only explicit evidence from a separately preserved runtime log."""
    from datetime import datetime
    path=Path(path)
    if not path.exists():return 0
    count=0
    with ledger._db() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            current_attempt=None
            for line in path.read_text('utf-8',errors='replace').splitlines():
                match=re.match(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.*)$',line)
                if not match:continue
                ts=datetime.strptime(match[1],'%Y-%m-%d %H:%M:%S').timestamp();message=match[2]
                key='recovered-runtime:'+hashlib.sha256(line.encode('utf-8')).hexdigest()
                if db.execute('SELECT 1 FROM events WHERE source_key=?',(key,)).fetchone():continue
                kind='recovered_text';offline=0;attempt_id=None
                if '开始自动尝试 #' in message:
                    found=db.execute('SELECT id FROM attempts WHERE account=? AND ts>=? AND ts<? ORDER BY ts LIMIT 1',
                                     (ledger.account,ts-1,ts+5)).fetchone()
                    if found:current_attempt=found[0]
                    else:
                        cur=db.execute("INSERT INTO attempts(account,ts,outcome,detail) VALUES(?,?,'interrupted','从原运行文本日志恢复：已明确开始，是否提交及最终结果未知；次数保留')",(ledger.account,ts))
                        current_attempt=cur.lastrowid
                    if not db.execute("SELECT 1 FROM events WHERE account=? AND kind='retry' AND attempt_id=?",(ledger.account,current_attempt)).fetchone():
                        kind='retry';attempt_id=current_attempt
                    offline=1
                elif '登录流程安全暂停：' in message and current_attempt:
                    db.execute("UPDATE attempts SET outcome='exception',finished_at=?,detail='原运行文本日志明确记录认证流程异常；已保留错误类型，原截图不存在' WHERE id=? AND outcome='interrupted'",(ts,current_attempt))
                    kind='error';offline=1
                elif '连续 3 次检测失败，确认一次断网' in message:
                    if not db.execute("SELECT 1 FROM events WHERE account=? AND kind='disconnected' AND ts>=? AND ts<?",(ledger.account,ts-1,ts+2)).fetchone():kind='disconnected'
                    offline=1
                elif '网络已恢复（自动、手动或系统恢复）' in message:
                    if not db.execute("SELECT 1 FROM events WHERE account=? AND kind='recovered' AND ts>=? AND ts<?",(ledger.account,ts-1,ts+2)).fetchone():kind='recovered'
                count+=db.execute('INSERT OR IGNORE INTO events(account,ts,kind,offline,message,source_key,attempt_id) VALUES(?,?,?,?,?,?,?)',
                    (ledger.account,ts,kind,offline,'[原运行文本日志] '+message,key,attempt_id)).rowcount
            db.execute('COMMIT')
        except BaseException:db.execute('ROLLBACK');raise
    return count
