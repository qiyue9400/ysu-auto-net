"""School-only read-only service proof and a durable one-correction guard."""
import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import urlparse
from diagnostics import durable_write
from network import PORTAL,trusted_auth
from network_status import SERVICES
from safety import protect,check_cancel,Cancelled

READ_POSTS=frozenset(('/sam/api/protected/eportal/getCustomizedPageConfigByExternalId',
    '/sam/api/protected/eportal/querySuccessPageCustomizedPageConfig',
    '/sam/api/protected/samconfig/getOtherConfig','/eportal/workFlow/getCurrentNode'))

def read_request_allowed(method,url):
    u=urlparse(url);path=u.path.lower()
    if not trusted_auth(url):return False
    if any(s in path for s in ('/logout','/logoff','/offline','/disconnect','/setservice','/servicelogin','/operatorlogin','/useronline')):return False
    return method in ('GET','HEAD') or method=='POST' and u.path in READ_POSTS

def service_proof(data,user=''):
    if not isinstance(data,dict) or data.get('code') not in (200,'200'):return None
    payload=data.get('data',{})
    if not isinstance(payload,dict):return None
    info=payload.get('portalOnlineUserInfo',{})
    if not isinstance(info,dict) or not payload.get('onlineUser'):return None
    service=info.get('service','')
    if service not in SERVICES:return None
    matches=bool(user and any(str(info.get(k,'')).strip().casefold()==user.strip().casefold() for k in ('userId','userName')))
    return dict(service=service,account_matches=matches,source='学校在线信息接口 / 我的运营商')

async def recognize_entry(page,target):
    """Classify the rendered school page without clicking or filling anything."""
    from portal import error_kind,confirmed_service
    if not trusted_auth(page.url):return {}
    text=await page.locator('body').inner_text(timeout=2000)
    if error_kind(text) in ('locked','password'):return {'limited':True}
    if '我要下线' in text or confirmed_service(text):return {}
    if '抱歉，你访问的页面不存在' in text or ('404' in text and '页面不存在' in text):
        return {'missing_page':True,'reason':'页面不存在(404)'}
    u=urlparse(page.url)
    if (u.hostname=='auth1.ysu.edu.cn' and '请选择服务' in text and
            await page.get_by_text(target,exact=True).filter(visible=True).count()==1):
        return {'page':'请选择服务'}
    if (await page.locator('input[type=password]:visible').count()==1 and
            await page.locator('#username:visible,input[name=username]:visible').count()==1):
        return {'page':'账号登录'}
    if (u.hostname=='cer.ysu.edu.cn' and '/authserver/login' in u.path and
            await page.get_by_text('账号登录',exact=True).filter(visible=True).count()>=1):
        return {'page':'账号登录'}
    return {}

async def read_current_service(folder,stop,user='',*,fresh=False,entry_url=PORTAL,entry_state=None,target='中国电信'):
    """No login, logout, service change, password fill, or cookie persistence."""
    from playwright.async_api import async_playwright
    check_cancel(stop);proof=None
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True,args=['--no-proxy-server'],timeout=10000)
        try:
            kwargs=dict(service_workers='block',locale='zh-CN')
            saved=Path(folder)/'browser-state.dat'
            if not fresh and saved.exists():kwargs['storage_state']=json.loads(protect(saved.read_bytes(),decrypt=True))
            ctx=await browser.new_context(**kwargs)
            async def guard(route):
                if stop.is_set() or not read_request_allowed(route.request.method,route.request.url):await route.abort()
                else:await route.continue_()
            async def response(res):
                nonlocal proof
                if entry_state is not None and trusted_auth(res.url) and res.status in (423,429):
                    entry_state['limited']=True
                if trusted_auth(res.url) and urlparse(res.url).path=='/eportal/adaptor/getOnlineUserInfo':
                    try:proof=service_proof(await res.json(),user)
                    except Exception:pass
            await ctx.route('**/*',guard);page=await ctx.new_page();page.on('response',response)
            if not read_request_allowed('GET',entry_url):return None
            await page.goto(entry_url,wait_until='domcontentloaded',timeout=12000)
            for _ in range(60):
                check_cancel(stop)
                if proof:return proof
                if entry_state is not None and entry_state.get('limited'):return None
                await asyncio.sleep(.2)
            if entry_state is not None:entry_state.update(await recognize_entry(page,target))
            return None
        finally:await browser.close()

class CorrectionGuard:
    def __init__(self,folder,account,ssid,target):
        self.path=Path(folder)/'service-correction.json'
        self.key=hashlib.sha256(json.dumps([account,ssid,target],ensure_ascii=False).encode()).hexdigest()
    def pending(self):
        try:return json.loads(self.path.read_text('utf-8')).get('key')==self.key
        except FileNotFoundError:return False
        except (OSError,ValueError):return True
    def mark(self,attempt_id):
        durable_write(self.path,json.dumps(dict(key=self.key,attempt_id=attempt_id),ensure_ascii=False).encode())
    def clear(self):
        if self.pending():self.path.unlink(missing_ok=True)
