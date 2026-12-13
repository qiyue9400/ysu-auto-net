"""Real browser, fully offline routes: MSN fallback must not add logins."""
import asyncio
from collections import Counter
from pathlib import Path
import unittest
from unittest.mock import patch

from network import PORTAL,OFFICIAL_PORTAL,Probe
from safety import Cancelled,Ledger


class RedirectFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncSetUp(self)
        self.hits=Counter();self.mode='normal'

    async def asyncTearDown(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncTearDown(self)

    async def routes(self):
        from test_safety import BrowserTests
        html=BrowserTests.html(self)
        async def fake(route):
            request=route.request;url=request.url;self.hits[url]+=1
            self.requests.append(url)
            if request.method=='POST':
                self.posts.append(url);await route.fulfill(status=200,body='ok');return
            if 'msftconnecttest.com' in url:
                if self.mode=='entry_error':await route.abort('timedout');return
                destination='https://cer.ysu.edu.cn/authserver/login' if self.mode=='after_submit' else 'https://www.msn.cn/zh-cn'
                await route.fulfill(status=200,headers={'X-Offline-Redirect':destination},body='<body>本地重定向测试入口</body>');return
            if url==PORTAL:
                if self.mode=='portal_error':await route.abort('connectionrefused');return
                destination='https://www.msn.cn/zh-cn' if self.mode in ('loop','entry_error') else 'https://cer.ysu.edu.cn/authserver/login'
                await route.fulfill(status=200,headers={'X-Offline-Redirect':destination},body='<body>本地学校入口</body>');return
            if 'msn.cn' in url:
                # Third-party content must not be interpreted as a school error.
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',body='<h1>MSN 新闻：某平台账号冻结、登录频繁</h1><input id="username"><input type="password">');return
            if url.endswith('/online'):
                if self.mode=='after_submit':
                    await route.fulfill(status=200,content_type='text/html',body="<script>location.replace('https://www.msn.cn/zh-cn')</script>");return
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',body='<body>已成功连接网络</body>');return
            await route.fulfill(status=200,content_type='text/html; charset=utf-8',body=html)
        await self.ctx.route('**/*',fake)
        await self.ctx.route('**/*',self.portal.guard_route)
        page=await self.ctx.new_page()
        original_goto=page.goto
        async def offline_goto(url,**kwargs):
            # Follow both ends through explicitly fulfilled local navigations.
            # Chromium's HTTP redirect transport must never escape offline mode.
            for _ in range(4):
                response=await original_goto(url,**kwargs)
                destination=response.headers.get('x-offline-redirect') if response else None
                if not destination:return response
                url=destination
            raise RuntimeError('Offline fixture redirect loop')
        page.goto=offline_goto
        return page

    async def drive(self,page):
        return await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat'),20)

    async def test_msn_offline_falls_back_to_school_and_submits_once_in_same_attempt(self):
        page=await self.routes();ledger=Ledger(self.root/'safety.db','test');attempt=ledger.reserve()
        with patch('portal.probe',side_effect=[Probe(False),Probe(True)]):result=await self.drive(page)
        ledger.finish(attempt,result.kind)
        self.assertEqual(result.kind,'success');self.assertEqual(self.hits[PORTAL],1)
        self.assertEqual(self.posts,['https://cer.ysu.edu.cn/authserver/login'])
        self.assertEqual(ledger.status()['used'],1)
        self.assertTrue(any('固定认证入口' in text for text in self.logs))

    async def test_msn_with_working_internet_does_not_visit_school_or_submit(self):
        page=await self.routes()
        with patch('portal.probe',return_value=Probe(True)):result=await self.drive(page)
        self.assertEqual(result.kind,'success');self.assertEqual(self.hits[PORTAL],0);self.assertEqual(self.posts,[])

    async def test_official_entry_uses_trusted_school_login_once(self):
        self.portal.cfg['use_official_entry']=True
        page=await self.routes()
        with patch('portal.probe',return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat',OFFICIAL_PORTAL),20)
        self.assertEqual(result.kind,'success')
        self.assertEqual(self.hits[OFFICIAL_PORTAL],1)
        self.assertEqual(self.hits[PORTAL],0)
        self.assertEqual(self.posts,['https://auth1.ysu.edu.cn/authserver/login'])

    async def test_school_redirecting_back_to_msn_pauses_after_one_fallback(self):
        self.mode='loop';page=await self.routes()
        with patch('portal.probe',return_value=Probe(False)):result=await self.drive(page)
        self.assertEqual(result.kind,'untrusted');self.assertTrue(result.pause)
        self.assertEqual(self.hits[PORTAL],1);self.assertEqual(self.posts,[])

    async def test_failed_redirect_request_does_not_cause_second_school_fallback(self):
        self.mode='entry_error';page=await self.routes()
        with patch('portal.probe',return_value=Probe(False)):result=await self.drive(page)
        self.assertTrue(result.pause);self.assertEqual(self.hits[PORTAL],1);self.assertEqual(self.posts,[])

    async def test_school_entry_unreachable_preserves_error_and_does_not_submit(self):
        self.mode='portal_error';page=await self.routes()
        with patch('portal.probe',return_value=Probe(False)):
            with self.assertRaises(Exception) as caught:await self.drive(page)
        self.assertIn('ERR_CONNECTION_REFUSED',str(caught.exception))
        self.assertEqual(self.hits[PORTAL],1);self.assertEqual(self.posts,[])

    async def test_stop_during_probe_prevents_school_navigation(self):
        page=await self.routes()
        def stopped():self.stop.set();return Probe(False)
        with patch('portal.probe',side_effect=stopped):
            with self.assertRaises(Cancelled):await self.drive(page)
        self.assertEqual(self.hits[PORTAL],0);self.assertEqual(self.posts,[])

    async def test_no_fallback_after_credentials_already_submitted(self):
        self.mode='after_submit';page=await self.routes()
        with patch('portal.probe',return_value=Probe(False)):result=await self.drive(page)
        self.assertTrue(result.pause);self.assertEqual(result.kind,'untrusted')
        self.assertEqual(len(self.posts),1);self.assertEqual(self.hits[PORTAL],0)

    async def test_delayed_captive_js_redirect_waits_and_completes_seamless_auth(self):
        async def fake(route):
            url=route.request.url
            self.hits[url]+=1
            if route.request.method=='POST':
                self.posts.append(url);await route.fulfill(status=200,body='ok');return
            if 'msftconnecttest.com' in url:
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',
                    body="<script>setTimeout(()=>location.href='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=s1',700)</script>")
                return
            if 'auth1.ysu.edu.cn/portal/portal-main' in url:
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',
                    body='<body>您已成功连接网络！ 我的运营商 中国电信</body>')
                return
            await route.abort()
        await self.ctx.route('**/*',fake)
        await self.ctx.route('**/*',self.portal.guard_route)
        page=await self.ctx.new_page()
        with patch('portal.probe',return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat'),15)
        self.assertEqual((result.kind,result.service),('success','中国电信'))
        self.assertEqual(self.posts,[])

    async def test_portal_124_bounce_delayed_js_redirect_selects_service_once(self):
        async def fake(route):
            url=route.request.url
            self.hits[url]+=1
            if route.request.method=='POST':
                self.posts.append(url);await route.fulfill(status=200,body='ok');return
            if url==PORTAL:
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',
                    body="<script>location.replace('http://124.124.124.124/bounce')</script>")
                return
            if '124.124.124.124' in url:
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',
                    body="<script>setTimeout(()=>location.href='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=s2',700)</script>")
                return
            if 'auth1.ysu.edu.cn/portal/portal-main' in url:
                await route.fulfill(status=200,content_type='text/html; charset=utf-8',
                    body='''<body>请选择服务<button>中国电信</button><label><input type="checkbox" id="remember">记住本设备的上网选择</label>
                    <button onclick="fetch('/eportal/network/setService',{method:'POST',body:'rememberService='+remember.checked}).then(()=>{document.body.innerText='您已成功连接网络！ 我的运营商 中国电信'})">确定</button></body>''')
                return
            await route.abort()
        await self.ctx.route('**/*',fake)
        await self.ctx.route('**/*',self.portal.guard_route)
        page=await self.ctx.new_page()
        with patch('portal.probe',return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat',PORTAL),15)
        self.assertEqual((result.kind,result.service),('success','中国电信'))
        self.assertEqual(self.posts,['https://auth1.ysu.edu.cn/eportal/network/setService'])


if __name__=='__main__':unittest.main()
