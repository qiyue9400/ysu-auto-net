"""One private Edge context owned by the API worker's asyncio loop."""
import asyncio
import json
import re
from pathlib import Path
import time
from urllib.parse import urlparse,unquote,parse_qs
from api_schema import ApiError,SCRIPTS,ACTIONS
from diagnostics import safe_url
from network import trusted_auth
from safety import protect,check_cancel
from portal import credential_request
from service_guard import read_request_allowed

LOGOUT_WORDS=re.compile(r'logout|logoff|signout|offline|disconnect|kickoff|downline|我要下线|退出登录|登出|注销|断开校园网|下线',re.I)

def logout_request(url,post_data=None):
    """Reject known sign-out routes even when a page triggers them on its own."""
    u=urlparse(unquote(str(url)))
    if LOGOUT_WORDS.search(u.path):return True
    def command(data):
        if not isinstance(data,dict):return False
        for key,value in data.items():
            if LOGOUT_WORDS.search(str(key)):return True
            if str(key).lower() in ('action','method','cmd','operation','op','do','type'):
                if LOGOUT_WORDS.search(str(value)):return True
        return False
    if command(parse_qs(u.query)):return True
    if post_data:
        try:data=json.loads(post_data)
        except (ValueError,TypeError):data=parse_qs(unquote(post_data))
        if command(data):return True
    return False

class ApiBrowser:
    def __init__(self,controller):
        self.c=controller;self.pw=None;self.browser=None;self.ctx=None;self.page=None
        self.snapshot=dict(open=False);self.form_used=False;self.service_used=False
    async def open(self,url=None):
        from network import PORTAL
        from playwright.async_api import async_playwright
        if self.page and not self.page.is_closed():return await self.navigate(url) if url else await self.inspect()
        self.c.require_control()
        self.pw=await async_playwright().start()
        try:
            self.browser=await self.pw.chromium.launch(channel='msedge',headless=False,args=['--no-proxy-server'],timeout=12000)
            kw=dict(locale='zh-CN',viewport={'width':1280,'height':800},service_workers='block',accept_downloads=False)
            session=self.c.folder/'browser-state.dat'
            if session.exists():kw['storage_state']=json.loads(protect(session.read_bytes(),decrypt=True))
            self.ctx=await self.browser.new_context(**kw);await self.ctx.route('**/*',self.route)
            self.page=await self.ctx.new_page();self.page.set_default_timeout(4000)
            self.ctx.on('page',lambda page:asyncio.create_task(page.close()) if page!=self.page else None)
            self.page.on('dialog',lambda dialog:dialog.dismiss())
            self.page.on('requestfailed',lambda req:self.c.portal.network_event(req) if self.c.portal else None)
            self.page.on('response',lambda res:self.c.portal.network_event(res.request,res.status) if self.c.portal and res.status>=400 else None)
            self.page.on('framenavigated',lambda frame:self.c.action('API 认证页面跳转','完成',url=frame.url) if self.page and frame==self.page.main_frame else None)
            if self.c.recording:await self.c.recording.attach(self.page)
            self.c.action('API 打开独立浏览器','完成')
            return await self.navigate(url or PORTAL)
        except BaseException:
            await self.close();raise
    async def route(self,route):
        req=route.request
        if not self.c.control_valid() or self.c.cancel.is_set():await route.abort();return
        if logout_request(req.url,req.post_data):
            self.c.action('API 校园网下线保护','拦截',detail='下线请求未发送')
            await route.abort();return
        if self.c.portal:
            # Explicit service auth paths also share a single gate. setService
            # goes through Portal's checkbox + rememberService=true gate.
            path=urlparse(req.url).path.lower()
            if req.method=='POST' and path in ('/eportal/network/servicelogin','/eportal/network/operatorlogin'):
                portal=self.c.portal
                if not trusted_auth(req.url) or not portal.service_gate.take():
                    portal.route_rejected=True;await route.abort();return
            if req.method not in ('GET','HEAD') and not trusted_auth(req.url):await route.abort();return
            await self.c.portal.guard_route(route)
        elif (read_request_allowed(req.method,req.url) or
              req.method in ('GET','HEAD') and urlparse(req.url).scheme in ('http','https') and
              not trusted_auth(req.url) and not credential_request(req.method,req.url,req.post_data)):
            await route.continue_()
        else:
            self.c.action('API 浏览器读取保护','拦截',detail='未预留认证额度，不放行认证或服务修改请求')
            await route.abort()
    def checked_page(self,mutating=False):
        self.c.require_control()
        if not self.page or self.page.is_closed():raise ApiError(409,'browser_closed','请先 browser/open')
        if mutating and not self.c.portal:raise ApiError(409,'attempt_required','操作页面前请先 auth/attempts/begin；只读 inspect 不需要额度')
        return self.page
    async def navigate(self,url):
        u=urlparse(str(url or ''))
        if u.scheme not in ('http','https') or not u.hostname or u.username or u.password:
            raise ApiError(400,'invalid_url','仅支持不含用户名密码的 HTTP/HTTPS URL')
        if logout_request(url):raise ApiError(403,'campus_logout_disabled','已禁用校园网登出、下线操作')
        page=self.checked_page()
        self.c.action('API 浏览器导航','开始',url=url)
        try:await page.goto(url,wait_until='domcontentloaded',timeout=12000)
        finally:
            self.snapshot=dict(open=not page.is_closed(),url=safe_url(page.url))
        self.c.require_control();return await self.inspect()
    async def inspect(self):
        page=self.checked_page()
        # Constant source only; caller input is never passed as JavaScript code.
        data=await page.evaluate('''() => {
          const visible=e=>!!(e.getBoundingClientRect().width&&e.getBoundingClientRect().height);
          const nodes=Array.from(document.querySelectorAll('input,button,a,select,textarea,[role=button],[role=checkbox]')).filter(visible).slice(0,160).map((e,index)=>({
            index,tag:e.tagName.toLowerCase(),id:e.id,name:e.getAttribute('name')||'',role:e.getAttribute('role')||'',
            type:e.getAttribute('type')||'',text:(e.innerText||e.getAttribute('aria-label')||'').trim().slice(0,180),
            placeholder:e.getAttribute('placeholder')||'',checked:!!e.checked,disabled:!!e.disabled,
            value:''}));
          return {title:document.title,text:(document.body?.innerText||'').slice(0,20000),elements:nodes};
        }''')
        data.update(open=True,url=safe_url(page.url),attempt_id=self.c.attempt_id)
        self.snapshot=data;return data
    async def locator(self,spec):
        page=self.checked_page(True)
        if not isinstance(spec,dict):raise ApiError(400,'invalid_selector','selector 必须是对象')
        exact=spec.get('exact',True)
        if not isinstance(exact,bool):raise ApiError(400,'invalid_selector','exact 必须为布尔值')
        if 'css' in spec:node=page.locator(str(spec['css']))
        elif 'text' in spec:node=page.get_by_text(str(spec['text']),exact=exact)
        elif 'label' in spec:node=page.get_by_label(str(spec['label']),exact=exact)
        elif 'placeholder' in spec:node=page.get_by_placeholder(str(spec['placeholder']),exact=exact)
        elif 'role' in spec:
            options={'name':str(spec['name']),'exact':exact} if 'name' in spec else {}
            node=page.get_by_role(str(spec['role']),**options)
        else:raise ApiError(400,'invalid_selector','支持 css/text/label/placeholder/role 定位')
        count=await node.count()
        index=spec.get('index')
        if index is not None:
            if type(index) is not int or not 0<=index<count:raise ApiError(400,'invalid_index','index 超出当前匹配范围')
            node=node.nth(index)
        elif count!=1:raise ApiError(409,'ambiguous_selector',f'匹配到 {count} 个控件；请提供唯一定位或 index')
        return node
    async def reject_logout_control(self,node,include_active=False):
        # Caller cannot supply JavaScript. Inspect the real target and, for a
        # key press, the focused target too; the network guard is the backstop.
        targets=await node.evaluate('''(e,active) => {
          const read=n=>{const p=n.closest('a,button,input,[role=button]')||n;
            return {text:(p.innerText||p.textContent||'').slice(0,1000),
              label:p.getAttribute('aria-label')||'',title:p.getAttribute('title')||'',
              id:p.id||'',name:p.getAttribute('name')||'',
              value:/^(button|submit)$/i.test(p.type||'')?p.value:'',
              href:p.getAttribute('href')||'',formaction:p.getAttribute('formaction')||'',
              onclick:p.getAttribute('onclick')||''};};
          return [read(e),...(active&&document.activeElement?[read(document.activeElement)]:[])];
        }''',include_active)
        for target in targets:
            if any(LOGOUT_WORDS.search(str(v)) for v in target.values()):
                self.c.action('API 校园网下线保护','拦截',detail='下线控件未点击')
                raise ApiError(403,'campus_logout_disabled','已禁用校园网登出、下线按钮')
    async def action(self,body):
        op=body.get('action')
        if op not in ACTIONS:raise ApiError(400,'unknown_action','不支持的动作；见 browser/scripts')
        self.c.require_control()
        if op=='navigate':return await self.navigate(body.get('url'))
        if op=='inspect':return await self.inspect()
        if op=='screenshot':return await self.screenshot()
        if op=='wait':
            if 'selector' in body:
                node=await self.locator(body['selector']);await node.wait_for(state='visible',timeout=5000)
            else:
                ms=body.get('milliseconds',500)
                if type(ms) is not int or not 0<=ms<=5000:raise ApiError(400,'invalid_wait','等待应为 0~5000 毫秒')
                await asyncio.sleep(ms/1000)
        elif op=='scroll':
            page=self.checked_page(True);delta=body.get('delta_y',500)
            if type(delta) is not int or abs(delta)>5000:raise ApiError(400,'invalid_scroll','delta_y 应在 -5000~5000')
            await page.mouse.wheel(0,delta)
        else:
            node=await self.locator(body.get('selector'))
            if op in ('click','press','check','select'):await self.reject_logout_control(node,op=='press')
            if op=='click':await node.click(timeout=4000,no_wait_after=True)
            elif op=='fill':
                credential=body.get('credential')
                if credential is not None:
                    if credential not in ('user','password') or not trusted_auth(self.page.url):
                        raise ApiError(403,'credential_forbidden','已保存账号密码仅能填写到学校 HTTPS 页面；credential 使用 user/password')
                    value=self.c.app.cfg.get(credential,'')
                else:value=body.get('value','')
                if not isinstance(value,str) or len(value)>4096:raise ApiError(400,'invalid_value','value 必须为不超过 4096 字符的文本')
                if await node.get_attribute('type')=='password' and not trusted_auth(self.page.url):
                    raise ApiError(403,'untrusted_form','密码仅可填写到认可的学校 HTTPS 页面')
                await node.fill(value,timeout=4000)
            elif op=='press':
                key=body.get('key')
                if not isinstance(key,str) or len(key)>80:raise ApiError(400,'invalid_key','需要 key，例如 Enter/Tab')
                await node.press(key,timeout=4000)
            elif op=='check':
                checked=body.get('checked',True)
                if not isinstance(checked,bool):raise ApiError(400,'invalid_check','checked 必须是布尔值')
                await node.set_checked(checked,timeout=4000)
            elif op=='select':await node.select_option(str(body.get('value','')),timeout=4000)
        self.c.action('API 浏览器动作','完成',detail=op+'；不记录填写内容')
        self.c.require_control()
        if self.c.portal and self.c.portal.route_rejected:raise ApiError(409,'request_blocked','异常或重复认证请求已拦截，请结束本轮并查看日志')
        return dict(action=op,completed=True,url=safe_url(self.page.url))
    async def script(self,body):
        name=body.get('script')
        if name=='school_login':
            self.checked_page(True)
            if self.form_used or self.c.portal.gate.sent:raise ApiError(409,'already_submitted','本轮已执行过登录，不重复提交')
            self.form_used=True
            result=await self.c.portal.drive(self.page,self.ctx,self.c.folder/'browser-state.dat')
            return await self.c.finish_result(result)
        if name=='select_service':return await self.select_service()
        steps=body.get('steps') if not name else SCRIPTS.get(name,{}).get('steps')
        if not isinstance(steps,list) or not 1<=len(steps)<=40:raise ApiError(400,'invalid_script','需要有效内置脚本，或 1~40 步 steps')
        results=[]
        async with asyncio.timeout(60):
            for step in steps:
                self.c.require_control()
                if not isinstance(step,dict):raise ApiError(400,'invalid_step','每一步必须为动作对象')
                results.append(await self.action(step))
        return dict(results=results)
    async def login(self):
        page=self.checked_page(True)
        if self.form_used or self.c.portal.gate.sent:raise ApiError(409,'already_submitted','本轮已执行过登录，不重复提交')
        self.form_used=True
        result=await self.c.portal.fill_form(page)
        if result:return await self.c.finish_result(result)
        return dict(submitted=True,attempt_id=self.c.attempt_id,detail='已执行本轮唯一登录，使用 inspect 核实页面后 finish')
    async def captcha(self):
        page=self.checked_page(True)
        image=page.locator('#captchaImg:visible,img[src*="getCaptcha"]:visible')
        if await image.count()!=1:raise ApiError(409,'captcha_not_found','未找到唯一验证码图片')
        await image.evaluate('img => img.decode()')
        raw=await image.screenshot(timeout=3000)
        answer=await asyncio.to_thread(self.c.ocr.recognize,raw)
        self.c.action('API 本地验证码识别','确定' if answer else '不确定',detail='图片与识别内容不写入动作日志')
        return dict(recognized=bool(answer),answer=answer or '',local_only=True)
    async def select_service(self):
        page=self.checked_page(True)
        if self.service_used:raise ApiError(409,'already_selected','本轮已纠正一次服务，不循环切换')
        self.service_used=True
        okay=await self.c.portal.change_service(page,self.c.app.cfg.get('service','中国电信'))
        if not okay:raise ApiError(409,'service_change_unconfirmed','未安全完成服务选择或记住选择，未重复确认；查看本轮诊断')
        return dict(selected=True,remember_choice=True,detail='已确认一次；请重新核实运营商并 finish')
    async def screenshot(self):
        page=self.checked_page();raw=await page.screenshot(type='png',timeout=5000,animations='disabled')
        return self.c.save_capture(raw,'browser')
    async def minimize(self):
        page=self.checked_page();cdp=await self.ctx.new_cdp_session(page)
        try:
            info=await cdp.send('Browser.getWindowForTarget')
            await cdp.send('Browser.setWindowBounds',{'windowId':info['windowId'],'bounds':{'windowState':'minimized'}})
        finally:await cdp.detach()
        return dict(minimized=True)
    async def close(self):
        try:
            if self.c.recording and self.page:await self.c.recording.detach(self.page)
            if self.browser:await self.browser.close()
        finally:
            if self.pw:await self.pw.stop()
            self.pw=self.browser=self.ctx=self.page=None;self.snapshot=dict(open=False)
            self.form_used=False;self.service_used=False
