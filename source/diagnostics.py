"""Local, durable failure evidence. Never store request bodies or session data."""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import traceback
from urllib.parse import urlsplit
import uuid

from safety import VERSION


def safe_url(value):
    try:
        u=urlsplit(value)
        if u.scheme not in ('http','https'):return u.scheme+':<internal>'
        # Only known static portal paths are useful; other paths may carry tickets.
        path=u.path if re.fullmatch(r'/(?:authserver/login|portal/portal-main|eportal/redirect\.jsp|redirect|index\.html)?',u.path) else '/<path>'
        return f'{u.scheme}://{u.hostname or "<unknown>"}{path}'
    except Exception:return '<unavailable>'


def exception_info(exc):
    if exc is None:return None
    # Playwright messages can include request data and full URLs. Keep only
    # recognized network codes, the type and stack locations, never raw values.
    codes=sorted(set(re.findall(r'(?:net::)?ERR_[A-Z0-9_]+|WinError \d+|\bHTTP [45]\d\d\b',str(exc))))
    descriptions={'ERR_EMPTY_RESPONSE':'连接未返回页面数据，需核查认证入口与代理/TUN 路径','ERR_NAME_NOT_RESOLVED':'域名解析失败','ERR_CONNECTION_TIMED_OUT':'连接超时',
        'ERR_CONNECTION_REFUSED':'连接被拒绝','ERR_CONNECTION_RESET':'连接被重置',
        'ERR_INTERNET_DISCONNECTED':'系统报告网络已断开','ERR_TUNNEL_CONNECTION_FAILED':'代理隧道连接失败',
        'ERR_PROXY_CONNECTION_FAILED':'代理连接失败','ERR_ABORTED':'页面请求中止'}
    summary='；'.join(descriptions[c.removeprefix('net::')] for c in codes if c.removeprefix('net::') in descriptions)
    if not summary:
        if 'Timeout' in type(exc).__name__:summary='操作等待超时'
        elif 'Executable doesn\'t exist' in str(exc):summary='浏览器可执行文件不存在'
        elif 'Target page, context or browser has been closed' in str(exc):summary='浏览器页面或进程已关闭'
        else:summary='查看异常类型、失败阶段与调用位置'
    return dict(type=type(exc).__name__,codes=codes,summary=summary,
                frames=[dict(file=Path(f.filename).name,line=f.lineno,function=f.name)
                        for f in traceback.extract_tb(exc.__traceback__)[-12:]])


def durable_write(path,raw):
    path=Path(path);temp=path.with_suffix(path.suffix+'.new')
    try:
        with temp.open('wb') as out:
            out.write(raw);out.flush();os.fsync(out.fileno())
        os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)


class Diagnostics:
    def __init__(self,root,cfg=None,attempt_id=None):
        self.root=Path(root);self.cfg=cfg or {};self.attempt_id=attempt_id

    def begin(self,kind,detail,stage,exc=None,url='',network=()):
        now=datetime.now()
        ident=now.strftime('%Y%m%d-%H%M%S-%f')+'-'+uuid.uuid4().hex[:6]
        folder=self.root/'diagnostics'/now.strftime('%Y-%m-%d')/ident
        folder.mkdir(parents=True,exist_ok=False)
        record=dict(version=VERSION,id=ident,time=now.astimezone().isoformat(),
                    attempt_id=self.attempt_id,kind=kind,detail=detail,stage=stage,
                    url=safe_url(url) if url else '',exception=exception_info(exc),
                    network=list(network)[-30:],screenshot=None,
                    screenshot_status='pending',privacy='按用户要求原样保存认证页面；结构化日志不收集请求正文、Cookie 或会话票据')
        record['authentication_target']=self.cfg.get('service','中国电信')
        record['wifi_priorities']=[str(item.get('ssid','')) for item in self.cfg.get('wifi_list',[])]
        try:
            from network_status import wlan_snapshot
            state=wlan_snapshot()
            record['local_connection']={key:state.get(key) for key in ('ssid','profile','signal','channel','rx_link','tx_link','error')}
        except Exception as local_exc:record['local_connection']={'error':type(local_exc).__name__}
        self.write(folder,record)
        return folder,record

    def write(self,folder,record):
        durable_write(folder/'error.json',json.dumps(record,ensure_ascii=False,indent=2).encode('utf-8'))

    def no_page(self,kind,detail,stage,exc=None):
        folder,record=self.begin(kind,detail,stage,exc)
        record['screenshot_status']='unavailable: 未创建可截图的认证页面（不会截取桌面）'
        self.write(folder,record)
        return str(folder.relative_to(self.root)).replace('\\','/')

    async def capture(self,page,kind,detail,stage,exc=None,network=()):
        folder,record=self.begin(kind,detail,stage,exc,page.url if page else '',network)
        try:
            if page is None or page.is_closed():
                record['screenshot_status']='unavailable: 浏览器页面已关闭或尚未创建'
            else:
                # User explicitly requests the page as shown, with no extra masks.
                png=await page.screenshot(type='png',full_page=False,timeout=5000,
                    animations='disabled')
                durable_write(folder/'page.png',png)
                record['screenshot']='page.png';record['screenshot_status']='saved: 按页面原样保存，未额外遮挡'
        except Exception as capture_exc:
            record['screenshot_status']='failed: '+type(capture_exc).__name__
            record['screenshot_exception']=exception_info(capture_exc)
        finally:
            self.write(folder,record)
        return str(folder.relative_to(self.root)).replace('\\','/')
