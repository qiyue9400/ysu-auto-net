import asyncio
import copy
from contextlib import nullcontext
import ctypes
from pathlib import Path
import queue
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock,AsyncMock,patch
from types import SimpleNamespace

from network_status import (choose_wifi,normalize_priorities,RateSampler,format_rate,
    IfRow,IfTable,Connection,Available,wlan_snapshot,interface_counters,Telemetry)
from portal import confirmed_service
from network import Probe,PortalProbe

def wifi(ssid,available=True,saved=True,profile=None):
    return dict(ssid=ssid,profile=profile or ssid,interface='a'*32,saved=saved,available=available,signal=90)
def config():return dict(wifi_list=[{'ssid':s} for s in ('Xiaomi_422_5G','Xiaomi_422','iYanDa')],prefer_wifi=True)
def snapshot(ssid='',networks=None):
    return dict(ssid=ssid,profile=ssid,interface='a'*32,error='',networks=networks or [wifi(s) for s in ('Xiaomi_422_5G','Xiaomi_422','iYanDa')])

class PriorityTests(unittest.TestCase):
    def test_disconnected_uses_first_visible_saved_network(self):
        self.assertEqual(choose_wifi(config(),snapshot())['ssid'],'Xiaomi_422_5G')
    def test_falls_back_when_first_not_visible(self):
        self.assertEqual(choose_wifi(config(),snapshot(networks=[wifi('Xiaomi_422_5G',False),wifi('Xiaomi_422')]))['ssid'],'Xiaomi_422')
    def test_upgrades_existing_campus_wifi(self):
        self.assertEqual(choose_wifi(config(),snapshot('iYanDa'))['ssid'],'Xiaomi_422_5G')
    def test_already_preferred_does_not_reconnect(self):self.assertIsNone(choose_wifi(config(),snapshot('Xiaomi_422_5G')))
    def test_manual_hotspot_kept_if_first_choice_unavailable(self):
        self.assertIsNone(choose_wifi(config(),snapshot('REDMI K80 Pro',[wifi('Xiaomi_422_5G',False),wifi('Xiaomi_422')])))
    def test_explicit_first_choice_can_replace_hotspot(self):
        self.assertEqual(choose_wifi(config(),snapshot('REDMI K80 Pro'))['ssid'],'Xiaomi_422_5G')
    def test_disable_active_switch_still_recovers_disconnected(self):
        cfg=dict(config(),prefer_wifi=False)
        self.assertIsNone(choose_wifi(cfg,snapshot('iYanDa')))
        self.assertIsNotNone(choose_wifi(cfg,snapshot()))
    def test_unsaved_network_never_used(self):
        self.assertIsNone(choose_wifi(config(),snapshot(networks=[wifi('Xiaomi_422_5G',saved=False)])))
    def test_error_never_guesses_a_disconnected_network(self):
        self.assertIsNone(choose_wifi(config(),dict(snapshot(),error='permission denied')))
    def test_profile_name_is_exact_and_can_differ_from_ssid(self):
        cfg=dict(wifi_list=[dict(ssid='Wi,Fi',profile='Saved profile')])
        self.assertEqual(choose_wifi(cfg,snapshot(networks=[wifi('Wi,Fi',profile='Saved profile')]))['profile'],'Saved profile')
        self.assertIsNone(choose_wifi(cfg,snapshot(networks=[wifi('Wi,Fi',profile='saved profile')])))
    def test_duplicates_removed_without_splitting_comma_in_ssid(self):
        self.assertEqual(normalize_priorities([dict(ssid='Wi,Fi')]*2),[dict(ssid='Wi,Fi',profile='Wi,Fi')])
    def test_list_order_is_authoritative(self):
        cfg=dict(wifi_list=[dict(ssid='iYanDa'),dict(ssid='Xiaomi_422_5G')])
        self.assertEqual(choose_wifi(cfg,snapshot('Xiaomi_422_5G'))['ssid'],'iYanDa')
    def test_failed_first_choice_allows_fallback_when_disconnected(self):
        self.assertEqual(choose_wifi(config(),snapshot(),{('a'*32,'Xiaomi_422_5G')})['ssid'],'Xiaomi_422')
    def test_hotspot_not_replaced_with_fallback_during_first_choice_cooldown(self):
        self.assertIsNone(choose_wifi(config(),snapshot('REDMI K80 Pro'),{('a'*32,'Xiaomi_422_5G')}))

class RateTests(unittest.TestCase):
    def setUp(self):self.sampler=RateSampler();self.row=dict(interface='wifi',rx_bytes=100,tx_bytes=50)
    def test_real_bytes_per_second_and_idle(self):
        self.assertEqual(self.sampler.sample(self.row,1),(None,None))
        self.assertEqual(self.sampler.sample(dict(self.row,rx_bytes=2100,tx_bytes=150),3),(1000,50))
        self.assertEqual(self.sampler.sample(dict(self.row,rx_bytes=2100,tx_bytes=150),5),(0,0))
    def test_counter_reset_is_not_negative_speed(self):
        self.sampler.sample(self.row,1);self.assertEqual(self.sampler.sample(dict(self.row,rx_bytes=0),3),(None,None))
    def test_adapter_change_and_disconnect_reset_samples(self):
        self.sampler.sample(self.row,1);self.assertEqual(self.sampler.sample(dict(self.row,interface='ethernet'),3),(None,None))
        self.sampler.sample(None,5);self.assertEqual(self.sampler.sample(self.row,7),(None,None))
    def test_long_sleep_does_not_show_misleading_average(self):
        self.sampler.sample(self.row,1);self.assertEqual(self.sampler.sample(self.row,180),(None,None))
    def test_64bit_counters_do_not_overflow(self):
        self.sampler.sample(dict(self.row,rx_bytes=2**40),1)
        self.assertEqual(self.sampler.sample(dict(self.row,rx_bytes=2**40+4096),3)[0],2048)
    def test_units_are_transfer_rates_not_link_speed(self):
        self.assertEqual(format_rate(None),'采样中');self.assertEqual(format_rate(0),'0 B/s')
        self.assertEqual(format_rate(2048),'2.0 KB/s');self.assertEqual(format_rate(1048576),'1.00 MB/s')

class LocalWindowsTests(unittest.TestCase):
    def test_windows_structure_abi(self):
        self.assertEqual(ctypes.sizeof(IfRow),1352);self.assertEqual(IfTable.rows.offset,8)
        self.assertEqual(ctypes.sizeof(Connection),604);self.assertEqual(ctypes.sizeof(Available),628)
    def test_read_only_wlan_and_physical_counters(self):
        state=wlan_snapshot(True)
        self.assertIn('ssid',state)
        for row in interface_counters():
            self.assertIn(row['type'],(6,71));self.assertGreaterEqual(row['rx_bytes'],0)
            self.assertTrue(row['alias']);self.assertLess(row['rx_link'],100_000_000_000)
    def test_telemetry_cannot_pause_monitor_on_display_error(self):
        received=threading.Event();items=[]
        def publish(item):items.append(item);received.set()
        telemetry=Telemetry(publish)
        with patch('network_status.wlan_snapshot',side_effect=OSError('local read unavailable')):
            telemetry.start();self.assertTrue(received.wait(3));telemetry.stop.set();telemetry.thread.join(3)
        self.assertFalse(telemetry.thread.is_alive());self.assertIn('error',items[0])

class WifiHandoffTests(unittest.IsolatedAsyncioTestCase):
    def fake(self):
        from app import App
        app=App.__new__(App);app.cfg=config();app.telemetry=Mock();app.last_wifi_attempt={}
        app.fallback_wifi=None
        app.ledger=Mock()
        app.stop=threading.Event();app.log=Mock(return_value=True);app.set_status=Mock();app.wait=AsyncMock()
        return app
    async def test_exact_ssid_and_profile_must_be_confirmed(self):
        app=self.fake()
        with patch('network_status.wlan_snapshot',side_effect=[snapshot('iYanDa'),snapshot('Xiaomi_422_5G')]),patch('network_status.connect_profile') as connect:
            await app.prefer_network()
        connect.assert_called_once();self.assertTrue(any('已核实' in args[0] for args,kw in app.log.call_args_list))
    async def test_wrong_ssid_is_failure_and_cooldown_survives_next_iteration(self):
        app=self.fake()
        with patch('network_status.wlan_snapshot',return_value=snapshot('iYanDa',[wifi('Xiaomi_422_5G')])),patch('network_status.connect_profile') as connect:
            await app.prefer_network();await app.prefer_network()
        connect.assert_called_once();self.assertTrue(any('未确认成功' in args[0] for args,kw in app.log.call_args_list))
    async def test_failed_higher_priority_network_can_use_next_choice(self):
        app=self.fake()
        with patch('network_status.wlan_snapshot',return_value=snapshot('iYanDa')),patch('network_status.connect_profile') as connect:
            await app.prefer_network();await app.prefer_network()
        self.assertEqual([call.args[0]['ssid'] for call in connect.call_args_list],['Xiaomi_422_5G','Xiaomi_422'])
    async def test_stopped_monitor_never_connects(self):
        app=self.fake();app.stop.set()
        with patch('network_status.wlan_snapshot',return_value=snapshot()),patch('network_status.connect_profile') as connect:await app.prefer_network()
        connect.assert_not_called()

    async def test_failed_primary_uses_saved_fallback_and_does_not_immediately_switch_back(self):
        app=self.fake()
        app.cfg['wifi_list']=[{'ssid':s} for s in ('Xiaomi_422_5G','iYanDa')]
        primary=snapshot('Xiaomi_422_5G');alternate=snapshot('iYanDa')
        with patch('network_status.wlan_snapshot',side_effect=[primary,alternate,alternate,alternate]),patch('network_status.connect_profile') as connect:
            self.assertTrue(await app.prefer_network(failed_ssid='Xiaomi_422_5G'))
            self.assertIsNone(await app.prefer_network())
            self.assertIsNone(await app.prefer_network(failed_ssid='iYanDa'))
        self.assertEqual([call.args[0]['ssid'] for call in connect.call_args_list],['iYanDa'])

    async def test_monitor_probes_primary_twice_then_verifies_fallback_before_reserving(self):
        from safety import Ledger
        app=self.fake()
        app.logger=Mock();app.events=queue.Queue();app.offline=False;app.api_handoff=False
        routes=['Xiaomi_422_5G'];checked=[];clock=[1000]

        async def wait(delay):clock[0]+=delay
        async def prefer(*,failed_ssid=None,restore_only=False):
            if failed_ssid:
                self.assertEqual(len(checked),2)
                self.assertEqual(app.ledger.status()['used'],0)
                routes[0]='iYanDa';app.fallback_wifi='iYanDa'
                return True

        async def preflight(lease,ssid,*,tun=False):
            checked.append(ssid)
            return 'ready' if ssid=='iYanDa' else 'unavailable'

        async def attempt(*args):
            app.stop.set()
            return SimpleNamespace(kind='success',pause=False,diagnostic='',detail='ok')

        with tempfile.TemporaryDirectory() as folder:
            app.folder=Path(folder);app.ledger=Ledger(app.folder/'safety.db','test',lambda:clock[0])
            app.wait=wait;app.prefer_network=prefer;app.portal_preflight=preflight
            app.begin_recording=AsyncMock();app.attempt=attempt
            with patch('app.automatic_turn',return_value=nullcontext(True)),patch('app.probe',return_value=Probe(False)), \
                    patch('app.current_ssid',side_effect=lambda:routes[0]),patch('proxy_guard.inspect',return_value=dict(tun=False,detail='test')), \
                    patch('app.time',SimpleNamespace(monotonic=lambda:clock[0])),patch('outage_report.OutageReport.snapshot'):
                await asyncio.wait_for(app.monitor_loop(),5)
            self.assertEqual(app.ledger.status()['used'],1)
            self.assertEqual(checked,['Xiaomi_422_5G','Xiaomi_422_5G','iYanDa'])
            self.assertEqual(len(app.ledger.outage_timeline()),1)

    async def test_preflight_throttle_and_existing_session_skip_authentication(self):
        app=self.fake();app.events=queue.Queue();app.folder=Path('.');app.ledger=Mock()
        lease=Mock()
        with patch('app.current_ssid',return_value='Xiaomi_422_5G'), \
                patch('app.probe_portal',return_value=PortalProbe(rate_limited=True)), \
                patch('service_guard.read_current_service',new=AsyncMock()) as read:
            self.assertEqual(await app.portal_preflight(lease,'Xiaomi_422_5G'),'skipped')
        read.assert_not_awaited();app.ledger.pause.assert_called_once();lease.restore.assert_called_once()
        active=dict(account_matches=False,service='中国电信')
        with patch('app.current_ssid',return_value='Xiaomi_422_5G'),patch('app.probe',return_value=Probe(False)), \
                patch('app.probe_portal',return_value=PortalProbe(reachable=True)), \
                patch('service_guard.read_current_service',new=AsyncMock(return_value=active)) as read:
            self.assertEqual(await app.portal_preflight(lease,'Xiaomi_422_5G'),'unavailable')
        read.assert_awaited_once_with(app.folder,app.stop,'',fresh=True)

    async def test_portal_app_requires_recognizable_ui_before_reserving(self):
        from network import PORTAL_APP
        app=self.fake();app.events=queue.Queue();app.folder=Path('.');app.ledger=Mock()
        for state,expected in (({},'unavailable'),({'page':'请选择服务'},'portal_app_ready'),({'limited':True},'skipped')):
            async def observe(*args,entry_url,entry_state,**kwargs):
                self.assertEqual(entry_url,PORTAL_APP)
                entry_state.update(state)
            with patch('app.current_ssid',return_value='iYanDa'),patch('app.probe_portal',return_value=PortalProbe(reachable=True,portal_app=True)),patch('service_guard.read_current_service',new=observe):
                self.assertEqual(await app.portal_preflight(Mock(),'iYanDa'),expected)
        app.ledger.reserve.assert_not_called()

    async def test_preflight_uses_resolved_https_url_and_blocks_404_or_limited(self):
        resolved='https://auth1.ysu.edu.cn/portal/portal-main?sessionId=demo'
        app=self.fake();app.events=queue.Queue();app.folder=Path('.');app.ledger=Mock()
        for portal_entry,state,expected in (
                (False,{'missing_page':True,'reason':'页面不存在(404)'},'unavailable'),
                (False,{'limited':True},'skipped'),
                (False,{},'ready'),
                (True,{'page':'请选择服务'},'portal_ready')):
            async def observe(*args,entry_url,entry_state,**kwargs):
                self.assertEqual(entry_url,resolved)
                entry_state.update(state)
            probe_result=PortalProbe(reachable=True,portal_entry=portal_entry,resolved_url=resolved)
            with patch('app.current_ssid',return_value='iYanDa'),patch('app.probe_portal',return_value=probe_result),patch('service_guard.read_current_service',new=observe):
                self.assertEqual(await app.portal_preflight(Mock(),'iYanDa'),expected)
        app.ledger.reserve.assert_not_called()

    async def test_no_wireless_or_wired_link_skips_proxy_and_authentication(self):
        from safety import Ledger
        app=self.fake()
        app.logger=Mock();app.events=queue.Queue();app.offline=False;app.api_handoff=False
        app.prefer_network=AsyncMock(return_value=False);app.portal_preflight=AsyncMock();app.attempt=AsyncMock()
        iterations=[]

        async def wait(delay):
            iterations.append(delay)
            if len(iterations)==3:app.stop.set()

        app.wait=wait
        with tempfile.TemporaryDirectory() as folder:
            app.folder=Path(folder);app.ledger=Ledger(app.folder/'safety.db','test')
            with patch('app.automatic_turn',return_value=nullcontext(True)),patch('app.probe',return_value=Probe(False)), \
                    patch('app.current_ssid',return_value=''),patch('app.has_wired_link',return_value=False), \
                    patch('outage_report.OutageReport.snapshot'),patch('proxy_guard.inspect') as inspect:
                await asyncio.wait_for(app.monitor_loop(),5)
            self.assertEqual(app.ledger.connection_state(),-1)
            self.assertEqual(app.ledger.status()['used'],0)
        inspect.assert_not_called()
        app.portal_preflight.assert_not_awaited()
        app.attempt.assert_not_awaited()

class ServiceTests(unittest.TestCase):
    def test_only_explicit_current_service_is_evidence(self):
        self.assertEqual(confirmed_service('当前服务：中国电信'),'中国电信')
        self.assertEqual(confirmed_service('当前运营商： 中国联通'),'中国联通')
        self.assertEqual(confirmed_service('中国电信 校园网 中国移动 中国联通'),'')
        self.assertEqual(confirmed_service('业务明细\n我的运营商\n中国电信\n在线设备\n1台'),'中国电信')
    def test_conflicting_service_fields_stay_unknown(self):
        self.assertEqual(confirmed_service('当前服务：中国电信 当前运营商：校园网'),'')

class ServiceBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_rendered_portal_classification(self):
        from network import PORTAL_APP
        from service_guard import recognize_entry
        page=await self.page('<body>加载中</body>')
        await page.goto(PORTAL_APP)
        for html,expected in [
                ('加载中',{}),
                ('404\n抱歉，你访问的页面不存在',{'missing_page':True,'reason':'页面不存在(404)'}),
                ('请选择服务<button>中国电信</button>',{'page':'请选择服务'}),
                ('请选择服务<button>校园网</button>',{}),
                ('<input name=username><input type=password>',{'page':'账号登录'}),
                ('账号已冻结',{'limited':True}),
                ('已成功连接网络 我的运营商 校园网<button>中国电信</button>',{})]:
            await page.set_content('<body>'+html+'</body>')
            self.assertEqual(await recognize_entry(page,'中国电信'),expected)
        await page.goto('https://cer.ysu.edu.cn/authserver/login')
        await page.set_content('<body><span>扫码登录</span><span>账号登录</span></body>')
        self.assertEqual(await recognize_entry(page,'中国电信'),{'page':'账号登录'})
        self.assertEqual(self.posts,[])
    async def test_standalone_school_portal_confirms_chosen_service_and_remember_once(self):
        from network import PORTAL_APP
        page=await self.page('''<body>请选择服务<button>校园网</button><button onclick="window.selected=this.textContent">中国电信</button>
        <label><input type="checkbox" id="remember">记住本设备的上网选择</label>
        <button onclick="window.wrong=true">重新登录</button><button onclick="confirmService()">确定</button>
        <script>function confirmService(){
            window.count=(window.count||0)+1;
            fetch('/eportal/network/setService',{method:'POST',body:'rememberService='+remember.checked}).then(()=>{
                document.body.innerText='您已成功连接网络！ 我的运营商 '+window.selected;
            })
        }</script></body>''')
        with patch('portal.probe',return_value=Probe(True)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat',PORTAL_APP),12)
        self.assertEqual((result.kind,result.service),('success','中国电信'))
        self.assertEqual(await page.evaluate('[window.count,!!window.wrong]'),[1,False])
        self.assertEqual(self.posts,['https://auth1.ysu.edu.cn/eportal/network/setService'])

    async def test_selection_without_remember_stops_before_confirmation(self):
        result,page=await self.drive('<body>请选择服务<button>中国电信</button><button onclick="window.bad=true">确定</button></body>')
        self.assertEqual(result.kind,'operator')
        self.assertIsNone(await page.evaluate('window.bad'))
        self.assertEqual(self.posts,[])
    async def asyncSetUp(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncSetUp(self)
    async def asyncTearDown(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncTearDown(self)
    async def page(self,html):
        async def fake(route):
            if route.request.method=='POST':self.posts.append(route.request.url)
            await route.fulfill(status=200,content_type='text/html; charset=utf-8',body=html)
        await self.ctx.route('**/*',fake);await self.ctx.route('**/*',self.portal.guard_route)
        return await self.ctx.new_page()
    async def drive(self,html,online=True):
        page=await self.page(html)
        with patch('portal.probe',return_value=Probe(online)):
            result=await asyncio.wait_for(self.portal.drive(page,self.ctx,self.root/'session.dat','https://auth1.ysu.edu.cn/online'),12)
        return result,page
    async def test_generic_success_does_not_skip_operator_choice_and_confirmation(self):
        html='''<body>已成功连接网络<button onclick="window.chosen=(window.chosen||0)+1;document.body.innerHTML='选择中国电信<button onclick=finish()>确定</button>'">中国电信</button><button>校园网</button>
        <script>function finish(){window.confirmed=(window.confirmed||0)+1;document.body.innerHTML='认证成功 当前服务：中国电信'}</script></body>'''
        result,page=await self.drive(html)
        self.assertEqual(result.kind,'success');self.assertEqual(result.service,'中国电信')
        self.assertEqual(await page.evaluate('window.chosen'),1);self.assertEqual(await page.evaluate('window.confirmed'),1)
        self.assertEqual(self.posts,[])
    async def test_explicit_wrong_service_pauses_without_logging_out(self):
        result,page=await self.drive('<body>认证成功 当前服务：校园网 <button>中国电信</button><button onclick="window.logout=1">我要下线</button></body>')
        self.assertEqual(result.kind,'service_mismatch');self.assertTrue(result.pause);self.assertEqual(result.service,'校园网')
        self.assertIsNone(await page.evaluate('window.logout'));self.assertEqual(self.posts,[])
    async def test_configured_target_is_not_reported_as_verified(self):
        result,page=await self.drive('<body>认证成功</body>')
        self.assertEqual(result.kind,'success');self.assertEqual(result.service,'')
    async def test_verified_carrier_still_requires_external_internet(self):
        result,page=await self.drive('<body>认证成功 当前服务：中国电信</body>',False)
        self.assertEqual(result.kind,'upstream');self.assertTrue(result.pause);self.assertEqual(result.service,'中国电信')
    async def test_provider_buttons_remaining_after_success_are_not_selected_twice(self):
        html='''<body>已成功连接网络<button onclick="window.chosen=(window.chosen||0)+1;document.body.innerHTML='选择中国电信<button onclick=finish()>确定</button>'">中国电信</button>
        <script>function finish(){history.pushState({},'', '/another-success-page');document.body.innerHTML='认证成功 <button onclick=window.bad=1>中国电信</button>'}</script></body>'''
        result,page=await self.drive(html)
        self.assertEqual(result.kind,'success');self.assertEqual(await page.evaluate('window.chosen'),1)
        self.assertIsNone(await page.evaluate('window.bad'))
    def switch_html(self,remain_wrong=False,duplicate=False):
        completion='校园网' if remain_wrong else '中国电信'
        duplicate_code="fetch('/eportal/network/setService',{method:'POST',body:'serviceName=中国电信&rememberService=true'});" if duplicate else ''
        return '''<body><div>您已成功连接网络！ 我的运营商 校园网</div><button onclick="document.getElementById('menu').hidden=false">更多</button>
        <button id=menu hidden onclick="document.querySelector('.ant-modal').hidden=false">选择服务</button>
        <div class=ant-modal role=dialog hidden><div class=service-box onclick="window.chosen=(window.chosen||0)+1">中国电信</div><div class=service-box>校园网</div>
        <label><input type=checkbox id=remember>记住我的上网选择</label><button onclick=confirmService()>确定</button></div><script>function confirmService(){window.remembered=document.getElementById('remember').checked;window.confirmed=(window.confirmed||0)+1;
        '''+duplicate_code+'''fetch('/eportal/network/setService',{method:'POST',body:'serviceName=中国电信&rememberService=true'}).then(()=>{document.body.innerHTML='您已成功连接网络！ 我的运营商 '''+completion+''' <button>中国电信</button>'})}</script></body>'''
    async def test_more_menu_corrects_service_once_and_verifies_school_card(self):
        result,page=await self.drive(self.switch_html())
        self.assertEqual(result.kind,'success');self.assertEqual(result.service,'中国电信')
        self.assertEqual(self.posts,['https://auth1.ysu.edu.cn/eportal/network/setService'])
        self.assertEqual(await page.evaluate('window.chosen'),1);self.assertEqual(await page.evaluate('window.confirmed'),1)
        self.assertTrue(await page.evaluate('window.remembered'))
    async def test_missing_remember_choice_stops_before_service_submission(self):
        html=self.switch_html().replace('<label><input type=checkbox id=remember>记住我的上网选择</label>','')
        result,page=await self.drive(html)
        self.assertEqual(result.kind,'service_mismatch');self.assertEqual(self.posts,[])
        self.assertIsNone(await page.evaluate('window.confirmed'))
    async def test_already_checked_remember_choice_stays_checked(self):
        result,page=await self.drive(self.switch_html().replace('id=remember>','id=remember checked>'))
        self.assertEqual(result.kind,'success');self.assertTrue(await page.evaluate('window.remembered'))
    async def test_real_school_label_remember_this_device_is_supported(self):
        result,page=await self.drive(self.switch_html().replace('记住我的上网选择','记住本设备的上网选择'))
        self.assertEqual(result.kind,'success');self.assertTrue(await page.evaluate('window.remembered'))
    async def test_request_without_remember_flag_is_blocked(self):
        result,page=await self.drive(self.switch_html().replace('&rememberService=true',''))
        self.assertEqual(result.kind,'blocked');self.assertEqual(self.posts,[])
    async def test_failed_switch_does_not_repeat_more_menu_or_confirmation(self):
        with patch('portal.SERVICE_SWITCH_WAIT',.01):result,page=await self.drive(self.switch_html(True))
        self.assertEqual(result.kind,'service_mismatch');self.assertTrue(result.pause)
        self.assertEqual(len(self.posts),1);self.assertEqual(await page.evaluate('window.confirmed'),1)
    async def test_duplicate_set_service_request_is_blocked(self):
        result,page=await self.drive(self.switch_html(duplicate=True))
        self.assertEqual(result.kind,'blocked');self.assertTrue(result.pause);self.assertEqual(len(self.posts),1)

class WifiEditorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tkinter as tk
        from app import App
        cls.tmp=tempfile.TemporaryDirectory();cls.root=tk.Tk();cls.root.attributes('-alpha',0)
        cls.app=App(cls.root,folder=cls.tmp.name,smoke=True);cls.root.after_cancel(cls.app.smoke_after)
    @classmethod
    def tearDownClass(cls):
        cls.app.quit()
        for handler in cls.app.logger.handlers[:]:handler.close();cls.app.logger.removeHandler(handler)
        cls.tmp.cleanup()
    def test_editor_can_add_reorder_remove_and_preserve_pending_edits(self):
        panel=self.app.wifi_panel;panel.items=normalize_priorities(config()['wifi_list']);panel.update(snapshot())
        panel.tree.selection_set('2');panel.move(-1)
        self.assertEqual(panel.get()[1]['ssid'],'iYanDa')
        panel.update(snapshot('REDMI K80 Pro'));self.assertEqual(panel.get()[1]['ssid'],'iYanDa')
        panel.remove();self.assertEqual(len(panel.get()),2)
        panel.choice.set('iYanDa  ·  可连接');panel.add();self.assertEqual(len(panel.get()),3)
    def test_home_separates_actual_wifi_and_target_carrier(self):
        self.app.cfg=config()|dict(service='中国电信')
        self.app.update_network_status(snapshot('REDMI K80 Pro',[wifi('Xiaomi_422_5G',False)]))
        self.assertEqual(self.app.wifi_text.get(),'REDMI K80 Pro');self.assertIn('中国电信',self.app.target_service_text.get())
        self.assertIn('尚未',self.app.current_service_text.get());self.assertIn('当前未发现',self.app.preferred_text.get())
        self.assertFalse(self.app.stop.is_set())
    def test_verified_carrier_is_invalidated_after_network_change(self):
        self.app.network_snapshot=snapshot('iYanDa')
        self.app.service_observation=dict(service='中国电信',ssid='iYanDa',at=time.time())
        self.app.update_network_status(snapshot('iYanDa'));self.assertIn('学校已确认',self.app.current_service_text.get())
        self.app.update_network_status(snapshot('REDMI K80 Pro'));self.assertIn('尚未',self.app.current_service_text.get())
    def test_online_service_correction_is_viewable_without_fake_disconnect(self):
        import json
        panel=self.app.evidence_panel
        folder=self.app.folder/'recordings/2099-01-01/test-correction';folder.mkdir(parents=True,exist_ok=True)
        before=self.app.ledger.statistics()['disconnected']
        (folder/'record.json').write_text(json.dumps(dict(account=self.app.ledger.account,incident_kind='service_correction',
            outage_start=100,started_at=100,ended_at=110,attempt_ids=[],reason='服务纠正完成')),'utf-8')
        panel.refresh(force=True)
        self.assertTrue(any('运营商纠正' in v for v in panel.menu.cget('values')))
        self.assertEqual(self.app.ledger.statistics()['disconnected'],before)

if __name__=='__main__':unittest.main(verbosity=2)
