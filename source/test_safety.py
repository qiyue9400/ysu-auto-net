"""Offline tests. Browser tests fulfill every request locally; no school login."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from safety import Ledger, Denied, Cancelled, SubmitGate, protect
from portal import Portal, error_kind, credential_request
from network import trusted_auth, host_matches, expected_content, Probe, probe_portal, REDIRECT_ENTRY, PORTAL, OFFICIAL_PORTAL, PORTAL_APP


class PortalProbeTests(unittest.TestCase):
    def test_router_redirect_is_logged_but_never_followed(self):
        destination='https://miwifi.com/private-path?ticket=fixture-secret'
        opener=Mock()
        opener.open.side_effect=[HTTPError(REDIRECT_ENTRY,302,'',{'Location':destination},io.BytesIO()),
            *[URLError(ConnectionRefusedError(10061,'fixture detail')) for _ in range(2)]]
        with patch('network.urllib.request.build_opener',return_value=opener), \
                patch('network.socket.getaddrinfo',return_value=[(0,0,0,'',('192.0.2.10',443))]):
            result=probe_portal(threading.Event())
        self.assertFalse(result.reachable)
        self.assertEqual([args.args[0].full_url for args in opener.open.call_args_list],[REDIRECT_ENTRY,PORTAL,OFFICIAL_PORTAL])
        trace=' '.join(result.checks)
        for evidence in ('miwifi.com','192.0.2.10','ConnectionRefusedError','10061'):
            self.assertIn(evidence,trace)
        self.assertNotIn('fixture-secret',trace)

    def test_unknown_redirect_uses_official_root_without_following_ip(self):
        response=Mock(status=200,headers={})
        opener=Mock()
        opener.open.side_effect=[HTTPError(REDIRECT_ENTRY,404,'',{},io.BytesIO()),
            HTTPError(PORTAL,302,'',{'Location':'http://192.0.2.10/unknown'},io.BytesIO()),
            nullcontext(response)]
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertTrue(result.reachable)
        self.assertTrue(result.official_entry)
        self.assertTrue(result.unknown_redirect)
        self.assertEqual([args.args[0].full_url for args in opener.open.call_args_list],[REDIRECT_ENTRY,PORTAL,OFFICIAL_PORTAL])

    def test_rate_limit_from_school_cancels_additional_entry_checks(self):
        opener=Mock()
        opener.open.side_effect=[HTTPError(REDIRECT_ENTRY,302,'',{'Location':PORTAL},io.BytesIO()),
            HTTPError(PORTAL,429,'',{},io.BytesIO())]
        with patch('network.urllib.request.build_opener',return_value=opener),patch('network.socket.getaddrinfo',return_value=[]):
            result=probe_portal(threading.Event())
        self.assertTrue(result.rate_limited)
        self.assertFalse(result.reachable)
        self.assertEqual(opener.open.call_count,2)


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"safety.db"
        self.now=1700000000.0
        self.make=lambda:Ledger(self.path,"test-account",clock=lambda:self.now)

    def tearDown(self):self.tmp.cleanup()

    def test_wifi_handoff_once_per_outage_even_after_new_ledger(self):
        ledger=self.make()
        self.assertFalse(ledger.reserve_wifi_handoff('online'))
        ledger.confirm_connection(False)
        self.assertTrue(ledger.reserve_wifi_handoff('backup'))
        self.assertFalse(self.make().reserve_wifi_handoff('second request'))
        self.assertEqual(ledger.status()['used'],0)
        self.now+=60
        ledger.confirm_connection(True)
        self.now+=60
        ledger.confirm_connection(False)
        self.assertTrue(ledger.reserve_wifi_handoff('new outage'))

    def five(self):
        for _ in range(5):
            ledger=self.make()
            self.now=max(self.now,ledger.status()["next_at"]+1)
            num=ledger.reserve()
            ledger.finish(num,"captcha_wrong")

    def test_sixth_rejected_across_restart(self):
        self.five()
        self.now+=10000
        with self.assertRaises(Denied):self.make().reserve()
        self.assertEqual(self.make().status()["used"],5)

    def test_verified_online_cannot_clear_quota(self):
        self.five();self.now+=10000
        self.make().stable_online()
        with self.assertRaises(Denied):self.make().reserve()
        self.assertEqual(self.make().status()["used"],5)

    def test_verified_online_clears_pause_but_retains_daily_quota(self):
        self.five();self.make().stable_online()
        self.assertEqual(self.make().status()["used"],5)
        self.assertFalse(self.make().status()["paused"])
        self.assertEqual(self.make().status()["episode"],0)

    def test_success_does_not_refund(self):
        ledger=self.make();n=ledger.reserve();ledger.finish(n,"success");ledger.stable_online()
        self.assertEqual(ledger.status()["used"],1)
        self.assertEqual(ledger.status()["episode"],0)

    def test_cooldown_persists(self):
        self.make().reserve()
        with self.assertRaises(Denied):self.make().reserve()

    def test_crash_reserved_attempt_counts(self):
        self.make().reserve()
        self.assertEqual(self.make().status()["used"],1)

    def test_parallel_reservations_only_one_wins(self):
        self.make()
        def reserve(_):
            try:self.make().reserve();return 1
            except Denied:return 0
        with ThreadPoolExecutor(max_workers=12) as pool:
            self.assertEqual(sum(pool.map(reserve,range(24))),1)

    def test_stop_prevents_reservation(self):
        stop=threading.Event();stop.set()
        with self.assertRaises(Cancelled):self.make().reserve(stop)
        self.assertEqual(self.make().status()["used"],0)

    def test_stopped_or_duplicate_post_denied(self):
        stop=threading.Event();g=SubmitGate(stop)
        self.assertTrue(g.take());self.assertFalse(g.take())
        stop.set();self.assertFalse(SubmitGate(stop).take())

    def test_account_pause_survives_restart(self):
        self.make().pause("账号冻结")
        with self.assertRaises(Denied):self.make().reserve()

    def test_clock_rollback_fails_closed(self):
        self.make().reserve();self.now-=600
        with self.assertRaises(Denied):self.make().reserve()

    def test_expired_quota_alone_does_not_start_new_round(self):
        self.five();self.now+=86401
        with self.assertRaises(Denied):self.make().reserve()
        self.make().stable_online();self.make().reserve()
        self.assertEqual(self.make().status()["used"],1)

    def test_corrupt_db_fails_closed(self):
        self.path.write_bytes(b"invalid")
        with self.assertRaises(Exception):self.make()

    def test_trusted_host_exact_and_https(self):
        for url in ["http://cer.ysu.edu.cn/authserver/login","https://cer.ysu.edu.cn.evil.test/", "https://evilcer.ysu.edu.cn/","https://cer.ysu.edu.cn:8443/"]:
            self.assertFalse(trusted_auth(url),url)
        self.assertTrue(trusted_auth("https://cer.ysu.edu.cn/authserver/login"))
        self.assertFalse(host_matches("baidu.com.evil.test","baidu.com"))

    def test_error_categories(self):
        for s in ["登录过于频繁","账号已被冻结","用户已锁定","失败次数超过上限","429 Too Many Requests"]:
            self.assertEqual(error_kind(s),"locked",s)
        self.assertEqual(error_kind("用户名或密码不正确"),"password")
        self.assertEqual(error_kind("请输入验证码"),"captcha")
        self.assertEqual(error_kind("验证码错误"),"captcha")

    def test_external_probe_requires_real_content(self):
        valid=b'<html><title>baidu</title>'+b' '*200+b'</html>'
        self.assertTrue(expected_content(valid,'baidu.com'))
        for body in (b'',b'OK',valid+b'authserver/login',b'<html>'+b' '*200+b'</html>'):
            self.assertFalse(expected_content(body,'baidu.com'))

    def test_verified_online_does_not_bypass_cooldown(self):
        ledger=self.make();ledger.reserve();ledger.pause('captcha')
        ledger.stable_online()
        with self.assertRaises(Denied):ledger.reserve()

    def test_credential_classifier(self):
        self.assertTrue(credential_request("POST","https://cer.ysu.edu.cn/authserver/login","password=encrypted"))
        self.assertTrue(credential_request("GET","https://evil.test/login?password=x",None))
        self.assertTrue(credential_request("POST","https://auth1.ysu.edu.cn/api",'{"password":"x"}'))
        self.assertFalse(credential_request("GET","https://cer.ysu.edu.cn/authserver/checkNeedCaptcha.htl?username=x",None))

    def test_dpapi_roundtrip(self):
        raw=b'{"password":"test-only"}'
        encrypted=protect(raw)
        self.assertNotIn(b"test-only",encrypted)
        self.assertEqual(protect(encrypted,decrypt=True),raw)

    def test_disconnect_count_survives_restart_without_double_count(self):
        ledger=self.make();ledger.confirm_connection(True)
        ledger.confirm_connection(False);self.make().confirm_connection(False)
        self.assertEqual(self.make().statistics()["disconnected"],1)
        self.make().confirm_connection(True);self.make().confirm_connection(True)
        self.assertEqual(self.make().statistics()["recovered"],1)

    def test_reconnect_count_persists_and_maximum_is_five(self):
        self.make().reserve()
        stats=self.make().statistics()
        self.assertEqual(stats["reconnected"],1)
        self.assertEqual(stats["maximum"],5)

    def test_logs_date_range_half_open(self):
        ledger=self.make();start=self.now
        ledger.add_event("first")
        self.now+=100;ledger.add_event("second")
        self.now+=100;ledger.add_event("third")
        self.assertEqual([r[3] for r in ledger.query_events(start+100,start+200)],["second"])

    def test_offline_log_filter(self):
        ledger=self.make()
        ledger.add_event("online",offline=False)
        ledger.add_event("retry",kind="retry",offline=True)
        ledger.add_event("paused",offline=True)
        self.assertEqual([r[3] for r in self.make().query_events(offline_only=True)],["retry","paused"])

    def test_date_and_offline_filters_combine(self):
        ledger=self.make();start=self.now
        ledger.add_event("old-offline",offline=True)
        self.now+=100;ledger.add_event("new-online",offline=False)
        ledger.add_event("new-offline",offline=True)
        self.assertEqual([r[3] for r in ledger.query_events(start+100,None,True)],["new-offline"])

    def test_rolling_day_week_month_outage_counts(self):
        base=self.now;ledger=self.make()
        for age in (40,20,6,.5):
            self.now=base-age*86400
            ledger.confirm_connection(False)
            self.now+=60;ledger.confirm_connection(True)
        self.now=base
        stats=ledger.statistics()
        self.assertEqual((stats['day'],stats['week'],stats['month']),(1,2,3))
        self.assertEqual(stats['disconnected'],4)

    def test_timeline_pairs_recovery_and_keeps_ongoing(self):
        ledger=self.make();ledger.confirm_connection(True);base=self.now
        self.now=base+10;ledger.confirm_connection(False)
        self.now=base+20;ledger.reserve()
        self.now=base+30;ledger.confirm_connection(True)
        self.now=base+40;ledger.confirm_connection(False)
        self.now=base+50
        rows=self.make().outage_timeline()
        self.assertEqual(len(rows),2)
        self.assertIsNone(rows[0]['end']);self.assertEqual(rows[0]['duration'],10)
        self.assertEqual(rows[1]['end'],base+30);self.assertEqual(rows[1]['attempts'],1)

    def test_timeline_range_does_not_lose_later_recovery(self):
        ledger=self.make();base=self.now
        ledger.confirm_connection(False)
        self.now+=200;ledger.confirm_connection(True)
        rows=ledger.outage_timeline(base,base+100)
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['duration'],200)

    def test_legacy_import_preserves_records_and_is_idempotent(self):
        from legacy import prepare_import
        path=Path(self.tmp.name)/'legacy.log'
        path.write_text('unknown undated prefix\n[2026-10-20 01:00:00] 网络正常\n[2026-10-20 01:01:00] 外网不可达，准备重连 ...\n[2026-10-20 01:01:01] 第 1/3 次尝试登录\ntrace continuation\n[2026-10-20 01:02:00] 网络正常\n',encoding='utf-8')
        rows,total=prepare_import([(path,'旧版')],now=0)
        ledger=self.make();self.assertEqual(total,4)
        self.assertGreater(ledger.import_events(rows),0)
        self.assertEqual(ledger.import_events(rows),0)
        stats=ledger.statistics()
        self.assertEqual((stats['disconnected'],stats['recovered'],stats['reconnected']),(1,1,1))
        self.assertEqual(ledger.status()['used'],0)  # History never fabricates new submissions.
        self.assertFalse(any('unknown undated prefix' in r[3] for r in ledger.query_events()))

    def test_legacy_missing_recovery_never_becomes_month_long_outage(self):
        from legacy import prepare_import
        path=Path(self.tmp.name)/'legacy.log'
        path.write_text('[2026-09-03 01:00:00] 网络正常\n[2026-09-03 01:01:00] 外网不可达，准备重连 ...\n[2026-10-20 08:00:00] 网络正常\n',encoding='utf-8')
        rows,_=prepare_import([(path,'旧版')],now=0)
        ledger=self.make();ledger.import_events(rows)
        timeline=ledger.outage_timeline()
        self.assertEqual(len(timeline),1)
        self.assertTrue(timeline[0]['missing_recovery'])
        self.assertIsNone(timeline[0]['duration']);self.assertIsNone(timeline[0]['end'])

    def test_legacy_missing_start_not_invented(self):
        from legacy import prepare_import
        path=Path(self.tmp.name)/'legacy.log'
        path.write_text('[2026-10-20 01:01:00] 外网不可达，准备重连 ...\n[2026-10-20 01:02:00] 网络正常\n',encoding='utf-8')
        rows,total=prepare_import([(path,'旧版')],now=0)
        ledger=self.make();ledger.import_events(rows)
        self.assertEqual(total,2);self.assertEqual(ledger.statistics()['disconnected'],0)
        self.assertEqual(ledger.outage_timeline(),[])

    def test_monitor_closed_interval_does_not_count_as_outage(self):
        ledger=self.make();base=self.now
        ledger.mark_monitor(True)
        self.now=base+10;ledger.mark_monitor(False)
        self.now=base+110;ledger.mark_monitor(True)
        off=[r for r in ledger.axis_items() if r['kind']=='off']
        self.assertEqual(len(off),1);self.assertEqual(off[0]['duration'],100)
        self.assertEqual(ledger.statistics()['disconnected'],0)

    def test_crash_gap_starts_at_last_heartbeat(self):
        ledger=self.make();base=self.now;ledger.mark_monitor(True)
        self.now=base+30;ledger.heartbeat()
        self.now=base+90;self.make().recover_previous_session();self.make().recover_previous_session()
        self.make().mark_monitor(True)
        off=[r for r in self.make().axis_items() if r['kind']=='off']
        self.assertEqual(len(off),1);self.assertEqual(off[0]['start'],base+30)
        self.assertEqual(off[0]['end'],base+90)

    def test_stopping_during_outage_excludes_unmonitored_duration(self):
        ledger=self.make();ledger.mark_monitor(True);ledger.confirm_connection(False)
        self.now+=20;ledger.mark_monitor(False)
        self.now+=1000;ledger.mark_monitor(True);ledger.confirm_connection(False)
        self.assertEqual(ledger.statistics()['disconnected'],1)
        rows=ledger.outage_timeline()
        self.assertEqual(len(rows),1);self.assertTrue(rows[0]['missing_recovery'])
        self.assertIsNone(rows[0]['duration'])

    def test_axis_attempts_optional_and_old_missing_period_labelled(self):
        ledger=self.make();base=self.now
        ledger.add_event('old retry','legacy_attempt',True)
        ledger.add_event('new retry','retry',True)
        ledger.import_events([(base-9000,'coverage_gap',0,'监控关闭期间','test-gap',base-8000)])
        self.assertFalse(any(r['kind'] in ('retry','legacy_attempt') for r in ledger.axis_items()))
        self.assertEqual(sum(r['kind'] in ('retry','legacy_attempt') for r in ledger.axis_items(include_attempts=True)),2)
        off=[r for r in ledger.axis_items() if r['kind']=='off']
        self.assertEqual(len(off),1);self.assertEqual(off[0]['title'],'监控关闭期间')
        self.assertEqual(ledger.statistics()['disconnected'],0)

    def test_historical_unknown_outage_not_treated_as_ongoing_today(self):
        ledger=self.make();base=self.now
        ledger.import_events([(base-9000,'disconnected',1,'old outage','test-old-outage'),
                              (base-8000,'coverage_gap',0,'监控关闭期间','test-old-gap',base-100)])
        recent=ledger.axis_items(base-1000)
        self.assertTrue(any(r['kind']=='off' for r in recent))
        self.assertFalse(any(r['kind']=='outage' for r in recent))


class BrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.pw=await async_playwright().start()
        self.browser=await self.pw.chromium.launch(channel="msedge",headless=True,args=["--no-proxy-server"])
        self.ctx=await self.browser.new_context(service_workers="block")
        await self.ctx.set_offline(True)
        self.posts=[];self.requests=[];self.logs=[]
        self.stop=threading.Event()
        self.cfg=dict(user="test-user",password="test-only",service="中国电信")
        class OCR:
            def recognize(self,png):return "aB12"
        self.portal=Portal(self.root,self.cfg,self.stop,self.logs.append,OCR())

    async def asyncTearDown(self):
        await self.browser.close();await self.pw.stop();self.tmp.cleanup()

    def html(self,duplicate=False,locked=False):
        import base64
        from PIL import Image
        buf=io.BytesIO();Image.new("RGB",(80,30),"white").save(buf,format="PNG")
        image=base64.b64encode(buf.getvalue()).decode()
        if locked:return '<html><body><span id="showErrorTip">账号已冻结，登录频繁</span></body></html>'
        extra="fetch('/authserver/login',{method:'POST',body:'password=test-only'});" if duplicate else ""
        return f'''<html><body><input id="username" onblur="setTimeout(()=>{{document.getElementById('captchaDiv').style.display='block'}},100)">
        <input type="password" readonly id="password"><div id="captchaDiv" style="display:none"><input id="captcha" name="captcha"><img id="captchaImg" src="data:image/png;base64,{image}"></div>
        <span id="showErrorTip"></span><a id="login_submit" onclick="submitOnce()">登录</a>
        <script>function submitOnce(){{if(!document.getElementById('captcha').value){{document.getElementById('showErrorTip').innerText='请输入验证码';return;}}
        fetch('/authserver/login',{{method:'POST',body:'password=test-only'}}).then(()=>{{location.href='/online'}});{extra}}}</script></body></html>'''

    async def setup_routes(self,html):
        async def fake(route):
            req=route.request;self.requests.append(req.url)
            if req.method=="POST":
                self.posts.append(req.url);await route.fulfill(status=200,body="ok");return
            body="<html><body>已成功连接网络</body></html>" if req.url.endswith("/online") else html
            await route.fulfill(status=200,content_type="text/html; charset=utf-8",body=body)
        # Most recently installed handler runs first. Guard falls back to fake.
        await self.ctx.route("**/*",fake)
        await self.ctx.route("**/*",self.portal.guard_route)
        return await self.ctx.new_page()

    async def test_delayed_captcha_and_single_submit(self):
        page=await self.setup_routes(self.html())
        with patch("portal.probe",return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/"session.dat","https://cer.ysu.edu.cn/authserver/login"),20)
        self.assertEqual(result.kind,"success")
        self.assertEqual(len(self.posts),1)
        self.assertTrue((self.root/"session.dat").exists())

    async def test_duplicate_post_is_blocked(self):
        page=await self.setup_routes(self.html(duplicate=True))
        with patch("portal.probe",return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/"session.dat","https://cer.ysu.edu.cn/authserver/login"),20)
        self.assertTrue(self.portal.route_rejected)
        self.assertLessEqual(len(self.posts),1)

    async def test_freeze_stops_before_any_post(self):
        page=await self.setup_routes(self.html(locked=True))
        result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/"session.dat","https://cer.ysu.edu.cn/authserver/login"),20)
        self.assertEqual(result.kind,"locked");self.assertEqual(self.posts,[])

    async def test_uncertain_ocr_does_not_submit(self):
        self.portal.ocr.recognize=lambda _:""
        page=await self.setup_routes(self.html())
        result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/"session.dat","https://cer.ysu.edu.cn/authserver/login"),20)
        self.assertEqual(result.kind,"captcha_manual");self.assertEqual(self.posts,[])

    async def test_stop_blocks_network_credentials(self):
        page=await self.setup_routes(self.html())
        await page.goto("https://cer.ysu.edu.cn/authserver/login")
        self.portal.post_armed=True;self.stop.set()
        await page.evaluate("fetch('/authserver/login',{method:'POST',body:'password=test-only'}).catch(()=>null)")
        self.assertEqual(self.posts,[])

    async def test_log_failure_during_get_credential_check_blocks_request(self):
        page=await self.setup_routes(self.html())
        await page.goto('https://cer.ysu.edu.cn/authserver/login')
        self.portal.post_armed=True
        self.portal.log=lambda _:self.stop.set()
        await page.evaluate("fetch('/authserver/login?password=test-only').catch(()=>null)")
        self.assertFalse(any('password=' in url for url in self.requests))

    async def test_untrusted_host_never_receives_password(self):
        page=await self.setup_routes(self.html())
        await page.goto("https://cer.ysu.edu.cn/authserver/login")
        self.portal.post_armed=True
        await page.evaluate("fetch('https://evil.test/login',{method:'POST',body:'password=test-only'}).catch(()=>null)")
        self.assertEqual(self.posts,[])

    async def test_operator_ticket_exchange_at_most_once(self):
        page=await self.setup_routes(self.html())
        await page.goto("https://auth1.ysu.edu.cn/portal")
        await page.evaluate("fetch('/portal/auth',{method:'POST',body:'ticket=test'}).catch(()=>null)")
        await page.evaluate("fetch('/portal/auth',{method:'POST',body:'ticket=test'}).catch(()=>null)")
        self.assertEqual(len(self.posts),1)
        self.assertTrue(self.portal.route_rejected)


class CancellationTests(unittest.IsolatedAsyncioTestCase):
    async def monitor_once(self, online):
        import logging,queue
        from app import App
        with tempfile.TemporaryDirectory() as tmp:
            fake=App.__new__(App)
            fake.folder=Path(tmp)
            fake.ledger=Ledger(Path(tmp)/'safety.db','test')
            fake.ledger.confirm_connection(False)
            fake.ledger.pause('验证码待人工处理')
            fake.stop=threading.Event();fake.events=queue.Queue();fake.tray=None
            fake.logger=logging.getLogger('test');fake.offline=True
            fake.log=lambda *args,**kwargs:True;fake.set_status=lambda _:None
            async def stop_after_probe(_):fake.stop.set()
            fake.wait=stop_after_probe
            with patch('app.probe',return_value=Probe(online)),patch('app.LocalOCR'):
                await fake.monitor()
            return fake.ledger.status(),fake.ledger.connection_state()

    async def test_monitor_automatically_recovers_on_real_online(self):
        status,state=await self.monitor_once(True)
        self.assertFalse(status['paused']);self.assertEqual(status['used'],0)
        self.assertEqual(state,1)

    async def test_monitor_keeps_pause_without_online_evidence(self):
        status,state=await self.monitor_once(False)
        self.assertTrue(status['paused']);self.assertEqual(status['used'],0)
        self.assertEqual(state,-1)

    async def test_stop_cancels_inflight_browser_task(self):
        from app import App
        fake=App.__new__(App)
        fake.folder=Path(tempfile.gettempdir());fake.cfg={};fake.stop=threading.Event();fake.log=lambda _:None
        ended=[]
        class SlowPortal:
            def __init__(self,*args):pass
            async def run(self):
                try:await asyncio.sleep(60)
                finally:ended.append(True)
        with patch("app.Portal",SlowPortal):
            task=asyncio.create_task(fake.attempt(None))
            await asyncio.sleep(.1);fake.stop.set()
            with self.assertRaises(Cancelled):await asyncio.wait_for(task,2)
        self.assertEqual(ended,[True])


if __name__=="__main__":unittest.main(verbosity=2)
