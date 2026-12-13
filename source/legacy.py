"""Import existing legacy records only. Never fabricate unobserved timestamps."""
from collections import Counter
from datetime import datetime
import hashlib
from pathlib import Path
import re
import time

STAMP=re.compile(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s?(.*)$')
ATTEMPT=re.compile(r'第\s*\d+/\d+\s*次尝试登录')
ONLINE=re.compile(r'网络正常|二次校验[：:]\s*通过|切换后重连成功|启动登录成功')
OFFLINE=re.compile(r'外网不可达|启动时即不在线|二次校验[：:]\s*仍不可达')
GAP=1800  # Lack of records is not evidence of an uninterrupted outage.


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def parse_file(path,label):
    path=Path(path)
    if not path.exists():return []
    records=[];current=None
    for line in path.read_text(encoding='utf-8',errors='replace').splitlines():
        match=STAMP.match(line)
        if match:
            if current is not None:records.append(current)
            try:ts=datetime.strptime(match[1],'%Y-%m-%d %H:%M:%S').timestamp()
            except ValueError:current=None;continue
            current=[ts,match[2]]
        elif current is not None:
            current[1]+='\n'+line
    if current is not None:records.append(current)
    occurrences=Counter();result=[]
    for ts,message in records:
        identity=f'{ts}|{message}';occurrences[identity]+=1
        key=digest(str(path.resolve()).casefold()+'|'+identity+'|'+str(occurrences[identity]))
        # Preserve diagnostics while redacting any accidentally logged secret query value.
        message=re.sub(r'(?i)((?:password|token|ticket|execution|secret)=)[^&\s]+',r'\1[已隐藏]',message)
        result.append((ts,message,label,key))
    return result


def prepare_import(sources,now=None):
    records=[]
    for path,label in sources:records.extend(parse_file(path,label))
    records.sort(key=lambda r:r[0])
    output=[];state=None;opened=False;previous=None
    def marker(ts,kind,message,offline,key,end=None):
        output.append((ts,kind,int(offline),message,'legacy-marker:'+digest(key),end))
    for ts,message,label,key in records:
        if previous is not None and ts-previous>GAP:
            marker(previous,'coverage_gap','监控关闭期间：旧版无记录时段，未推断网络通断',False,f'gap|{previous}|{ts}',ts)
            state=None;opened=False
        if ONLINE.search(message):
            if state is False and opened:
                marker(ts,'recovered','旧版日志确认网络恢复',False,'recovered|'+key)
            state=True;opened=False
        elif OFFLINE.search(message):
            if state is True:
                marker(ts,'disconnected','旧版日志确认一次断网（此前有正常联网记录）',True,'disconnected|'+key)
                opened=True
            state=False
        is_attempt=bool(ATTEMPT.search(message))
        offline=(state is False) or is_attempt
        output.append((ts,'legacy_attempt' if is_attempt else 'legacy',int(offline),f'[{label}] '+message,'legacy:'+key))
        previous=ts
    now=time.time() if now is None else now
    if previous is not None and now-previous>GAP:
        marker(previous,'coverage_gap','监控关闭期间：旧版记录结束至新版启用，不推断网络通断',False,f'end-gap|{previous}',now)
    return output,len(records)


def import_legacy(ledger,sources):
    rows,total=prepare_import(sources)
    return ledger.import_events(rows),total
