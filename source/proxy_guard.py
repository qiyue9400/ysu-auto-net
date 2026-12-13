"""Read-only loopback verification; no proxy toggles or login requests."""
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.request

CLASH_DIR='io.github.clash-verge-rev.clash-verge-rev'
RULES=('DOMAIN-SUFFIX,ysu.edu.cn,DIRECT','IP-CIDR,124.124.124.124/32,DIRECT,no-resolve')


async def owned_call(function):
    import asyncio
    task=asyncio.create_task(asyncio.to_thread(function))
    try:return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A cancelled await must not abandon a thread that is changing TUN.
        try:await task
        except Exception:pass
        raise


def setting(text,key):
    found=re.search(r'^'+re.escape(key)+r':\s*([^\r\n]*)',text,re.M)
    if not found:return ''
    value=found[1].strip()
    if value.startswith('"'):return json.loads(value)
    if value.startswith("'") and value.endswith("'"):return value[1:-1].replace("''", "'")
    return value.split(' #',1)[0].strip()


def controller(folder):
    text=(Path(folder)/'clash-verge.yaml').read_text('utf-8')
    address=setting(text,'external-controller')
    # Credentials may only be sent to this local app's loopback controller.
    match=re.fullmatch(r'(?:127\.0\.0\.1|localhost):(\d{1,5})',address)
    if not match or not 1<=int(match[1])<=65535:raise ValueError('无可用的本机控制接口')
    return 'http://127.0.0.1:'+match[1],setting(text,'secret')


def api(folder,path,method='GET',payload=None):
    base,secret=controller(folder)
    if path not in ('/configs','/rules','/configs?force=true'):raise ValueError('接口不在允许范围')
    headers={'Authorization':'Bearer '+secret,'Content-Type':'application/json'}
    data=json.dumps(payload).encode() if payload is not None else None
    request=urllib.request.Request(base+path,data=data,headers=headers,method=method)
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):raise ValueError('控制接口不可重定向')
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    with opener.open(request,timeout=3) as response:
        raw=response.read(4_000_000)
        return json.loads(raw) if raw else {}


def inspect(folder=None):
    folder=Path(folder) if folder else Path(os.environ.get('APPDATA',''))/CLASH_DIR
    if not folder.is_dir():return dict(ready=True,tun=False,detail='未检测到 Clash Verge 配置')
    try:
        text=(folder/'verge.yaml').read_text('utf-8')
        enabled=setting(text,'enable_tun_mode')=='true'
        configs=api(folder,'/configs')
        tun=configs.get('tun',{}).get('enable',enabled)
        if not tun:return dict(ready=True,tun=False,detail='TUN 已关闭；认证浏览器与外网检测绕过系统代理')
        rows=api(folder,'/rules').get('rules',[])
        first=rows[:2]
        domain=any(r.get('type')=='DomainSuffix' and r.get('payload')=='ysu.edu.cn' and r.get('proxy')=='DIRECT' for r in first)
        address=any(r.get('type')=='IPCIDR' and r.get('payload')=='124.124.124.124/32' and r.get('proxy')=='DIRECT' for r in first)
        ready=domain and address and configs.get('mode','rule').lower()=='rule'
        return dict(ready=ready,tun=True,controllable=True,detail='TUN 已开启，学校专用直连规则已核实；认证期间可临时关闭并恢复' if ready else 'TUN 已开启；认证期间将临时关闭并恢复，学校直连规则尚未核实')
    except Exception:
        try:enabled=setting((folder/'verge.yaml').read_text('utf-8'),'enable_tun_mode')=='true'
        except OSError:enabled=False
        return dict(ready=not enabled,tun=enabled,detail='TUN 状态无法通过本机接口核实；等待 Clash 恢复或关闭 TUN' if enabled else '未启用 TUN；本机控制接口不可用，保持普通直连认证')


class TunLease:
    """One bounded authentication owns a durable, reversible TUN suspension."""
    def __init__(self,root,action,folder=None):
        self.path=Path(root)/'tun-restore.json';self.action=action
        self.folder=Path(folder) if folder else Path(os.environ.get('APPDATA',''))/CLASH_DIR

    def _event(self,label,result,**kw):self.action(label,result,**kw)

    def restore(self):
        if not self.path.exists():return True
        try:
            row=json.loads(self.path.read_text('utf-8'))
            # A deliberate user change in the GUI overrides our previous mode.
            current_pref=setting((self.folder/'verge.yaml').read_text('utf-8'),'enable_tun_mode')
            if current_pref!=row['preference']:
                self._event('恢复 Clash TUN','跳过',detail='用户在认证期间修改了 TUN 开关，保留用户选择')
                self.path.unlink();return True
            active=bool(api(self.folder,'/configs').get('tun',{}).get('enable'))
            if active!=row['previous']:
                self._event('恢复 Clash TUN','开始')
                api(self.folder,'/configs','PATCH',{'tun':{'enable':row['previous']}})
                active=bool(api(self.folder,'/configs').get('tun',{}).get('enable'))
                if active!=row['previous']:raise RuntimeError('TUN 恢复状态未确认')
            self._event('恢复 Clash TUN','完成',detail='已恢复认证前的 TUN 状态')
            self.path.unlink();return True
        except Exception as exc:
            self._event('恢复 Clash TUN','失败',detail='恢复标记已保留，下次监控继续恢复；也可手动开启',error=exc)
            return False

    def acquire(self):
        from diagnostics import durable_write
        if not self.restore():raise RuntimeError('上次 TUN 恢复尚未完成')
        if not self.folder.is_dir():
            self._event('检查 Clash','完成',detail='未检测到 Clash，无须切换');return False
        try:configs=api(self.folder,'/configs')
        except Exception:
            state=inspect(self.folder)
            if state['tun']:raise RuntimeError('无法控制正在运行的 TUN，停止本次认证')
            self._event('检查 Clash','完成',detail=state['detail']);return False
        if not configs.get('tun',{}).get('enable'):
            self._event('检查 Clash TUN','完成',detail='TUN 原本关闭，保持原状态');return False
        preference=setting((self.folder/'verge.yaml').read_text('utf-8'),'enable_tun_mode')
        row=dict(previous=True,preference=preference,pid=os.getpid(),created_at=time.time())
        durable_write(self.path,json.dumps(row).encode())
        self._event('临时关闭 Clash TUN','开始',detail='恢复标记已落盘；只改变本次认证期间的 TUN 开关')
        try:
            api(self.folder,'/configs','PATCH',{'tun':{'enable':False}})
            if api(self.folder,'/configs').get('tun',{}).get('enable'):raise RuntimeError('TUN 关闭状态未确认')
            # Discard synthetic DNS addresses cached while TUN was active.
            completed=subprocess.run([str(Path(os.environ.get('SystemRoot','C:/Windows'))/'System32/ipconfig.exe'),'/flushdns'],
                capture_output=True,creationflags=0x08000000,timeout=5)
            self._event('清理旧 DNS 缓存','完成' if completed.returncode==0 else '未完成',detail='不修改 DNS 服务器配置')
            self._event('临时关闭 Clash TUN','完成');return True
        except BaseException:
            self.restore();raise
