import asyncio
import json
from pathlib import Path
import types
import unittest
from unittest.mock import Mock,AsyncMock
from api_browser import ApiBrowser,logout_request
from api_schema import ApiError

class BrowserApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncSetUp(self)
        self.actions=[]
        self.c=types.SimpleNamespace(app=types.SimpleNamespace(cfg=self.cfg),folder=self.root,portal=self.portal,
            recording=None,attempt_id=1,ocr=self.portal.ocr,cancel=self.stop,
            require_control=lambda *a:None,control_valid=lambda:True,
            action=lambda *a,**kw:self.actions.append((a,kw)),
            finish_result=AsyncMock(side_effect=lambda r:dict(kind=r.kind,detail=r.detail)))
        self.b=ApiBrowser(self.c)
    async def asyncTearDown(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncTearDown(self)
    async def page(self,html):
        async def fake(route):
            if route.request.method=='POST':self.posts.append(route.request.url)
            await route.fulfill(status=200,content_type='text/html; charset=utf-8',body=html)
        async def guard(route):
            # The production continue_ is the final network transport. Replace
            # only that transport with the offline fixture underneath this guard.
            wrapper=types.SimpleNamespace(request=route.request,abort=route.abort,
                continue_=route.fallback,fallback=route.fallback)
            await self.b.route(wrapper)
        await self.ctx.route('**/*',fake)
        await self.ctx.route('**/*',guard)
        self.b.ctx=self.ctx;self.b.page=await self.ctx.new_page()
        await self.b.page.goto('https://cer.ysu.edu.cn/authserver/login',wait_until='domcontentloaded')
        return self.b.page
    async def test_inspect_returns_controls_without_password_or_query_ticket(self):
        page=await self.page('<input id=username value=student><input id=p type=password value=private-fixture><button>登录</button>')
        await page.evaluate("history.replaceState({},'', '?ticket=private-ticket')")
        result=await self.b.inspect();raw=json.dumps(result)
        self.assertNotIn('private-fixture',raw);self.assertNotIn('private-ticket',raw)
        self.assertEqual(len(result['elements']),3)
    async def test_unknown_javascript_action_not_executed(self):
        page=await self.page('<body>fixture</body>')
        with self.assertRaises(ApiError):await self.b.action({'action':'evaluate','code':'window.bad=1'})
        self.assertIsNone(await page.evaluate('window.bad'))
    async def test_ambiguous_selector_requires_explicit_index(self):
        page=await self.page('<button>同名</button><button onclick="window.clicked=1">同名</button>')
        with self.assertRaises(ApiError):await self.b.action({'action':'click','selector':{'text':'同名'}})
        await self.b.action({'action':'click','selector':{'text':'同名','index':1}})
        self.assertEqual(await page.evaluate('window.clicked'),1)
    async def test_mutating_actions_require_reserved_attempt(self):
        await self.page('<input id=user>');self.c.portal=None
        with self.assertRaises(ApiError):await self.b.action({'action':'fill','selector':{'css':'#user'},'value':'x'})
        self.assertEqual(self.posts,[])
    async def test_readonly_browser_blocks_automatic_login_posts(self):
        self.c.portal=None
        page=await self.page('<body>fixture</body>')
        await page.evaluate("fetch('/authserver/login',{method:'POST',body:'password=fixture'}).catch(()=>null)")
        await page.wait_for_timeout(300);self.assertEqual(self.posts,[])
    async def test_logout_buttons_and_child_targets_are_never_clicked(self):
        page=await self.page('<button onclick="window.bad=1"><span id=child>我要下线</span></button>')
        with self.assertRaises(ApiError):await self.b.action({'action':'click','selector':{'css':'#child'}})
        self.assertIsNone(await page.evaluate('window.bad'))
    async def test_keyboard_cannot_activate_focused_logout_button(self):
        page=await self.page('<body tabindex=0><button onclick="window.bad=1">退出登录</button></body>')
        await page.locator('button').focus()
        with self.assertRaises(ApiError):await self.b.action({'action':'press','selector':{'css':'body'},'key':'Enter'})
        self.assertIsNone(await page.evaluate('window.bad'))
    async def test_automatic_logout_requests_are_blocked_with_and_without_attempt(self):
        page=await self.page('<body>fixture</body>')
        for portal in (self.portal,None):
            self.c.portal=portal
            for method in ('GET','POST'):
                await page.evaluate("method=>fetch('/eportal/network/offline',{method}).catch(()=>null)",method)
        self.assertEqual(self.posts,[])
        self.assertEqual(len([a for a in self.actions if a[0][0]=='API 校园网下线保护']),4)
    async def test_direct_logout_navigation_is_rejected(self):
        page=await self.page('<body>fixture</body>');previous=page.url
        with self.assertRaises(ApiError):await self.b.navigate('https://auth1.ysu.edu.cn/eportal/network/logout')
        self.assertEqual(page.url,previous)
    async def test_logout_url_and_command_variants(self):
        for path in ('/logout','/logOff.do','/userOffline','/api?action=logout','/%6c%6f%67out'):
            self.assertTrue(logout_request('https://auth1.ysu.edu.cn'+path))
        self.assertTrue(logout_request('https://auth1.ysu.edu.cn/api','{"method":"offline"}'))
        self.assertFalse(logout_request('https://cer.ysu.edu.cn/authserver/login','password=fixture'))
    async def test_saved_credential_reference_fills_school_form_without_returning_it(self):
        page=await self.page('<input id=changed-account><input id=changed-secret type=password>')
        result=await self.b.action({'action':'fill','selector':{'css':'#changed-secret'},'credential':'password'})
        self.assertEqual(await page.locator('#changed-secret').input_value(),self.cfg['password'])
        self.assertNotIn(self.cfg['password'],json.dumps(result));self.assertNotIn(self.cfg['password'],json.dumps(self.actions))
    async def test_untrusted_page_never_receives_saved_credentials(self):
        page=await self.page('<input id=secret type=password>')
        await page.goto('https://example.test/')
        with self.assertRaises(ApiError):await self.b.action({'action':'fill','selector':{'css':'#secret'},'credential':'password'})
    async def test_only_one_password_request_is_allowed_in_manual_attempt(self):
        page=await self.page('<input id=account><input type=password>')
        self.portal.post_armed=True
        await page.evaluate("fetch('/authserver/login',{method:'POST',body:'password=fixture'}).catch(()=>null)")
        await page.evaluate("fetch('/authserver/login',{method:'POST',body:'password=fixture'}).catch(()=>null)")
        self.assertEqual(len(self.posts),1);self.assertTrue(self.portal.route_rejected)
    async def test_only_one_service_login_request_is_allowed(self):
        page=await self.page('<body>fixture</body>')
        await page.goto('https://auth1.ysu.edu.cn/portal/')
        for _ in range(2):await page.evaluate("fetch('/eportal/network/serviceLogin',{method:'POST',body:'ticket=fixture'}).catch(()=>null)")
        self.assertEqual(len(self.posts),1)
    async def test_stop_blocks_late_authentication(self):
        page=await self.page('<body>fixture</body>');self.portal.post_armed=True;self.stop.set()
        await page.evaluate("fetch('/authserver/login',{method:'POST',body:'password=fixture'}).catch(()=>null)")
        self.assertEqual(self.posts,[])
    async def test_script_step_count_and_wait_are_bounded(self):
        await self.page('<body>fixture</body>')
        with self.assertRaises(ApiError):await self.b.script({'steps':[{'action':'inspect'}]*41})
        with self.assertRaises(ApiError):await self.b.action({'action':'wait','milliseconds':60000})
    async def test_check_is_idempotent_and_does_not_untick_existing_choice(self):
        page=await self.page('<label><input type=checkbox checked>记住本设备的上网选择</label>')
        await self.b.action({'action':'check','selector':{'label':'记住本设备的上网选择'},'checked':True})
        self.assertTrue(await page.get_by_role('checkbox').is_checked())
    async def test_login_helper_cannot_reuse_an_already_sent_password_gate(self):
        await self.page('<input type=password>');self.portal.gate.take()
        with self.assertRaises(ApiError):await self.b.login()
    async def test_source_script_has_no_generic_execution_action(self):
        from api_schema import ACTIONS
        self.assertNotIn('evaluate',ACTIONS);self.assertNotIn('exec',ACTIONS)

if __name__=='__main__':unittest.main(verbosity=2)
