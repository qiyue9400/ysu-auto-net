"""v3.2 offline evidence and timeline regression tests; no school credentials."""
import asyncio
from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch, AsyncMock

from diagnostics import Diagnostics, exception_info, safe_url
from portal import Portal, Result
from safety import Ledger


class EvidenceTests(unittest.TestCase):
    def test_exception_payload_and_query_never_persist(self):
        secret='test-secret-password'
        try:raise RuntimeError('net::ERR_NAME_NOT_RESOLVED https://cer.ysu.edu.cn/authserver/login?password='+secret)
        except RuntimeError as exc:info=exception_info(exc)
        self.assertIn('ERR_NAME_NOT_RESOLVED',str(info));self.assertNotIn(secret,str(info))
        self.assertTrue(info['frames'])
        self.assertEqual(safe_url('https://cer.ysu.edu.cn/authserver/login?ticket=secret#password'),
                         'https://cer.ysu.edu.cn/authserver/login')
        self.assertNotIn('ticket',safe_url('https://host.test/login/secret-ticket'))

    def test_no_browser_records_why_image_is_unavailable_and_keeps_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger=Ledger(Path(tmp)/'safety.db','test')
            attempt=ledger.reserve()
            ref=Diagnostics(tmp,attempt_id=attempt).no_page('exception','浏览器未启动','启动浏览器',OSError('WinError 5 password=secret'))
            data=json.loads((Path(tmp)/ref/'error.json').read_text('utf-8'))
            self.assertEqual(data['attempt_id'],attempt)
            self.assertIn('unavailable',data['screenshot_status']);self.assertIsNone(data['screenshot'])
            self.assertEqual(ledger.status()['used'],1)
            self.assertEqual(list(Path(tmp).rglob('*.new')),[])


class BrowserEvidenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(channel='msedge',headless=True,args=['--no-proxy-server'])
        self.ctx=await self.browser.new_context(viewport={'width':800,'height':600})
        await self.ctx.set_offline(True)
        self.page=await self.ctx.new_page()
        self.cfg=dict(user='test-user',password='test-only-secret')
        await self.page.set_content('''<body style="margin:0;background:white"><h1>认证失败 test-user</h1>
            <input style="position:absolute;left:20px;top:100px;width:200px;height:50px;background:magenta" value="test-user">
            <input type="password" value="test-only-secret"><img src="data:image/png;base64,broken"><p>网络错误</p></body>''')

    async def asyncTearDown(self):
        await self.browser.close();await self.pw.stop();self.tmp.cleanup()

    async def test_failure_image_original_saved_as_user_requested(self):
        from PIL import Image
        original=await self.page.screenshot(type='png')
        ref=await Diagnostics(self.root,self.cfg,3).capture(self.page,'timeout','等待超时','等待认证',
                                                        TimeoutError('secret=test-only-secret'))
        folder=self.root/ref;data=json.loads((folder/'error.json').read_text('utf-8'))
        self.assertEqual(data['screenshot'],'page.png');self.assertEqual(data['attempt_id'],3)
        import io
        with Image.open(folder/'page.png') as image,Image.open(io.BytesIO(original)) as baseline:
            self.assertEqual(image.convert('RGB').crop((20,100,220,150)).tobytes(),baseline.convert('RGB').crop((20,100,220,150)).tobytes())
        self.assertIn('test-user',await self.page.locator('h1').inner_text())
        self.assertNotIn('test-only-secret',(folder/'error.json').read_text('utf-8'))

    async def test_closed_browser_writes_real_unavailable_reason(self):
        await self.page.close()
        ref=await Diagnostics(self.root,self.cfg).capture(self.page,'exception','页面已关闭','读取结果')
        data=json.loads((self.root/ref/'error.json').read_text('utf-8'))
        self.assertIn('unavailable',data['screenshot_status']);self.assertIsNone(data['screenshot'])

    async def test_screenshot_failure_keeps_error_details(self):
        with patch.object(self.page,'screenshot',new=AsyncMock(side_effect=TimeoutError('password=test-only-secret'))):
            ref=await Diagnostics(self.root,self.cfg).capture(self.page,'timeout','超时','截图测试')
        data=json.loads((self.root/ref/'error.json').read_text('utf-8'))
        self.assertIn('failed',data['screenshot_status']);self.assertIn('screenshot_exception',data)
        self.assertNotIn('test-only-secret',str(data))

    async def test_capture_does_not_rewrite_or_mask_page(self):
        with patch.object(self.page,'evaluate',new=AsyncMock(side_effect=RuntimeError('test'))) as evaluate:
            ref=await Diagnostics(self.root,self.cfg).capture(self.page,'exception','错误','原样保存测试')
        evaluate.assert_not_awaited()
        self.assertTrue((self.root/ref/'page.png').exists())

    async def test_portal_run_captures_exception_before_browser_closes(self):
        logs=[]
        portal=Portal(self.root,self.cfg,threading.Event(),lambda msg,**kw:logs.append(msg),attempt_id=4)
        async def fail(page,ctx,session,entry_url):
            await ctx.set_offline(True)
            await page.set_content('<h1>离线认证测试</h1><input value="test-user">')
            portal.stage='访问学校认证入口'
            raise RuntimeError('net::ERR_CONNECTION_REFUSED https://cer.ysu.edu.cn/?password=test-only-secret')
        with patch.object(portal,'drive',side_effect=fail):result=await portal._run_browser()
        self.assertEqual(result.kind,'entry_network');self.assertFalse(result.pause)
        self.assertTrue((self.root/result.diagnostic/'page.png').exists())
        data=json.loads((self.root/result.diagnostic/'error.json').read_text('utf-8'))
        self.assertIn('ERR_CONNECTION_REFUSED',str(data));self.assertTrue(logs)

    async def test_failed_result_has_evidence_and_success_has_none(self):
        portal=Portal(self.root,self.cfg,threading.Event(),lambda *a,**kw:None)
        result=await portal.evidence(self.page,Result('captcha_wrong','验证码错误'))
        self.assertTrue(result.diagnostic)
        success=await portal.evidence(self.page,Result('success','成功'))
        self.assertFalse(success.diagnostic)


class TimelineRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.now=datetime(2026,10,21,10,12,34).timestamp()
        self.ledger=Ledger(self.root/'safety.db','test',clock=lambda:self.now)

    def tearDown(self):self.tmp.cleanup()

    def test_1012_visible_after_crash_restart_in_all_recent_ranges(self):
        self.ledger.mark_monitor(True);self.ledger.confirm_connection(False)
        began=self.now;attempt=self.ledger.reserve();self.now+=14
        self.ledger.finish(attempt,'exception','浏览器异常',detail='异常类型：Error')
        self.now+=7200;self.ledger.heartbeat();self.now+=600
        self.ledger.recover_previous_session();self.ledger.mark_monitor(True)
        self.ledger.confirm_connection(True)
        for days in (1,7,30):
            rows=self.ledger.axis_items(self.now-days*86400)
            outage=next(r for r in rows if r['kind']=='outage')
            self.assertEqual(outage['start'],began);self.assertTrue(outage['missing'])
            self.assertTrue(any(r['kind']=='retry_result' for r in rows))
        self.assertEqual(self.ledger.statistics()['disconnected'],1)
        self.assertEqual(self.ledger.status()['used'],1)

    def test_long_outage_crossing_range_start_remains_visible_once(self):
        self.ledger.confirm_connection(False);began=self.now;self.now+=2*86400
        self.ledger.confirm_connection(False)
        rows=self.ledger.outage_timeline(self.now-86400)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['start'],began)


if __name__=='__main__':unittest.main()
