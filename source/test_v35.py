import asyncio
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import tkinter as tk
import unittest
import subprocess
from unittest.mock import patch,Mock,AsyncMock

from PIL import Image
from action_trace import ActionTrace,trace_text
from proxy_guard import TunLease,owned_call,controller,inspect
from portal import Portal,Result
from network import Probe
from safety import Ledger


class TunTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.folder=self.root/'clash';self.folder.mkdir()
        (self.folder/'verge.yaml').write_text('enable_tun_mode: true\n','utf-8')
        self.state=True;self.changes=[];self.events=[]
        self.lease=TunLease(self.root,lambda *a,**kw:self.events.append((a,kw)),self.folder)
        self.mock=patch('proxy_guard.api',side_effect=self.api);self.mock.start()
        self.flush=patch('proxy_guard.subprocess.run',return_value=Mock(returncode=0));self.flush_mock=self.flush.start()
    def tearDown(self):self.flush.stop();self.mock.stop();self.tmp.cleanup()
    def api(self,folder,path,method='GET',payload=None):
        if method=='PATCH':
            if payload['tun']['enable'] is False:self.assertTrue(self.lease.path.exists())
            self.state=payload['tun']['enable'];self.changes.append(self.state)
        return {'tun':{'enable':self.state},'mode':'rule'}
    def test_owned_tun_restored_after_attempt(self):
        self.assertTrue(self.lease.acquire());self.assertFalse(self.state)
        self.assertTrue(self.lease.restore());self.assertTrue(self.state)
        self.assertEqual(self.changes,[False,True]);self.assertFalse(self.lease.path.exists())
    def test_originally_off_stays_off(self):
        self.state=False;self.assertFalse(self.lease.acquire());self.lease.restore()
        self.assertEqual(self.changes,[]);self.assertFalse(self.state)
    def test_manual_gui_change_overrides_restore(self):
        self.lease.acquire();(self.folder/'verge.yaml').write_text('enable_tun_mode: false\n','utf-8')
        self.assertTrue(self.lease.restore());self.assertFalse(self.state);self.assertEqual(self.changes,[False])
    def test_restart_recovers_durable_marker(self):
        self.lease.acquire();again=TunLease(self.root,lambda *a,**kw:None,self.folder)
        self.assertTrue(again.restore());self.assertTrue(self.state)
    def test_restore_failure_retains_marker_and_can_retry(self):
        self.lease.acquire()
        with patch('proxy_guard.api',side_effect=OSError('offline')):self.assertFalse(self.lease.restore())
        self.assertTrue(self.lease.path.exists());self.assertTrue(self.lease.restore())
    def test_failed_disable_still_restores(self):
        def fail(folder,path,method='GET',payload=None):
            r=self.api(folder,path,method,payload)
            if method=='PATCH' and not payload['tun']['enable']:raise OSError('transport failed after applying')
            return r
        with patch('proxy_guard.api',side_effect=fail):
            with self.assertRaises(OSError):self.lease.acquire()
        self.assertTrue(self.state);self.assertFalse(self.lease.path.exists())
    def test_unavailable_controller_blocks_active_tun(self):
        with patch('proxy_guard.api',side_effect=OSError('offline')):
            self.assertFalse(inspect(self.folder)['ready'])
            with self.assertRaises(RuntimeError):self.lease.acquire()
        self.assertEqual(self.changes,[])
    def test_non_loopback_controller_is_rejected_before_secret_use(self):
        (self.folder/'clash-verge.yaml').write_text('external-controller: example.com:9090\nsecret: private\n','utf-8')
        with self.assertRaises(ValueError):controller(self.folder)
    def test_only_two_tun_mutations_and_no_mode_change(self):
        self.lease.acquire();self.lease.restore();self.lease.restore()
        self.assertEqual(self.changes,[False,True]);self.flush_mock.assert_called_once()


class AsyncOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_waits_for_inflight_tun_change(self):
        began=threading.Event();release=threading.Event();finished=threading.Event()
        def work():began.set();release.wait(3);finished.set()
        task=asyncio.create_task(owned_call(work))
        while not began.is_set():await asyncio.sleep(.01)
        task.cancel();await asyncio.sleep(.03);self.assertFalse(task.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(finished.is_set())
    async def test_portal_cancellation_restores_tun(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Portal(tmp,{},threading.Event(),lambda *a,**kw:None)
            lease=Mock();lease.restore.return_value=True
            with patch('proxy_guard.TunLease',return_value=lease),patch('portal.probe',return_value=Probe(False)),patch.object(p,'_run_browser',side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):await p.run()
            lease.acquire.assert_called_once();lease.restore.assert_called_once()
    async def test_online_after_tun_suspension_skips_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Portal(tmp,{},threading.Event(),lambda *a,**kw:None);lease=Mock();lease.restore.return_value=True
            with patch('proxy_guard.TunLease',return_value=lease),patch('portal.probe',return_value=Probe(True)),patch.object(p,'_run_browser',new=AsyncMock()) as browser:
                result=await p.run()
            self.assertEqual(result.kind,'success');browser.assert_not_awaited();lease.restore.assert_called_once()


class StartupRecoveryTests(unittest.TestCase):
    def test_pending_restore_runs_without_monitor_or_credentials(self):
        from app import recover_tun_on_startup
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'tun-restore.json').write_text('{}')
            lease=Mock();lease.restore.return_value=True
            with patch('proxy_guard.TunLease',return_value=lease):self.assertTrue(recover_tun_on_startup(tmp,Mock()))
            lease.restore.assert_called_once()
    def test_normal_startup_never_toggles_tun(self):
        from app import recover_tun_on_startup
        with tempfile.TemporaryDirectory() as tmp,patch('proxy_guard.TunLease') as lease:
            self.assertTrue(recover_tun_on_startup(tmp,Mock()));lease.assert_not_called()


class TraceTests(unittest.TestCase):
    def test_each_action_durable_safe_and_joined_to_outage(self):
        from media import incident_files
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);ledger=Ledger(root/'safety.db','test');ledger.confirm_connection(False)
            outage=ledger.outage_timeline()[0];attempt=ledger.reserve()
            trace=ActionTrace(root,ledger.account,outage['start'],attempt,lambda *a,**kw:True)
            with patch('action_trace.os.fsync',wraps=__import__('os').fsync) as sync:
                trace.event('打开入口','失败',url='https://auth1.ysu.edu.cn/eportal/redirect.jsp?password=secret&ticket=private',error=OSError('net::ERR_EMPTY_RESPONSE password=secret'),elapsed=.12)
                self.assertEqual(sync.call_count,1)
            rows=[json.loads(s) for s in trace.path.read_text('utf-8').splitlines()]
            self.assertEqual([r['seq'] for r in rows],[1,2]);self.assertEqual(rows[-1]['duration_ms'],120)
            self.assertNotIn('secret',trace.path.read_text('utf-8'));self.assertNotIn('private',trace.path.read_text('utf-8'))
            files=incident_files(root,ledger,ledger.outage_timeline()[0]);self.assertIn('步骤日志',{r['type'] for r in files})
            self.assertIn('ERR_EMPTY_RESPONSE',trace_text(trace.path))
    def test_crash_truncated_tail_keeps_completed_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            trace=ActionTrace(tmp,'hash',1,1,lambda *a,**kw:True)
            with trace.path.open('ab') as out:out.write(b'{"incomplete":')
            self.assertIn('开始记录本次重连',trace_text(trace.path));self.assertIn('未写完',trace_text(trace.path))
    def test_log_failure_prevents_next_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OSError):ActionTrace(tmp,'hash',1,1,lambda *a,**kw:False)


class ClashRuleTests(unittest.TestCase):
    def transform(self,config):
        script=Path(__file__).parent/'clash-campus-direct.js'
        node=Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node.exe'
        runner="const fs=require('fs'),vm=require('vm');const x={};vm.createContext(x);vm.runInContext(fs.readFileSync(process.argv[1],'utf8'),x);let c=JSON.parse(fs.readFileSync(0,'utf8'));c=x.ysuCampusDirect(c);c=x.ysuCampusDirect(c);process.stdout.write(JSON.stringify(c));"
        return json.loads(subprocess.run([str(node),'-e',runner,str(script)],input=json.dumps(config).encode(),capture_output=True,check=True,timeout=10).stdout)
    def test_rules_precede_match_and_are_idempotent(self):
        r=self.transform({'rules':['MATCH,proxy']})['rules']
        self.assertEqual(len(r),3);self.assertEqual(r[-1],'MATCH,proxy');self.assertIn('124.124.124.124/32',r[1])
    def test_preserves_modes_nodes_and_other_dns_policies(self):
        original={'mode':'rule','tun':{'enable':False,'stack':'gvisor'},'proxies':[{'name':'custom'}],
                  'dns':{'nameserver':['8.8.8.8'],'nameserver-policy':{'example.test':['1.1.1.1']}}}
        result=self.transform(original)
        self.assertFalse(result['tun']['enable']);self.assertEqual(result['proxies'],original['proxies'])
        self.assertEqual(result['dns']['nameserver'],['8.8.8.8'])
        self.assertIn('example.test',result['dns']['nameserver-policy'])
    def test_school_dns_and_placeholder_excluded_from_tun(self):
        r=self.transform({'tun':{'enable':True}})
        self.assertTrue(r['tun']['enable']);self.assertIn('124.124.124.124/32',r['tun']['route-exclude-address'])
        self.assertIn('+.ysu.edu.cn',r['dns']['fake-ip-filter'])
        self.assertEqual(r['dns']['nameserver-policy']['+.ysu.edu.cn'],['202.206.240.12','202.206.240.13'])
    def test_existing_whitelist_and_no_tun_are_preserved(self):
        r=self.transform({'dns':{'fake-ip-filter-mode':'whitelist','fake-ip-filter':['example.test']}})
        self.assertNotIn('tun',r);self.assertEqual(r['dns']['fake-ip-filter'],['example.test'])


class DetailedBrowserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncSetUp(self)
    async def asyncTearDown(self):
        from test_safety import BrowserTests
        await BrowserTests.asyncTearDown(self)
    async def test_full_offline_login_records_actions_without_secrets(self):
        from test_safety import BrowserTests
        page=await BrowserTests.setup_routes(self,BrowserTests.html(self))
        trace=ActionTrace(self.root,'hash',1,1,lambda *a,**kw:True);self.portal.trace=trace
        with patch('portal.probe',return_value=Probe(True)):
            result=await self.portal.drive(page,self.ctx,self.root/'session.dat','https://cer.ysu.edu.cn/authserver/login')
        self.assertEqual(result.kind,'success');self.assertEqual(len(self.posts),1)
        raw=trace.path.read_text('utf-8')
        for text in ('填写账号密码','本地验证码识别','点击登录按钮','账号密码请求安全检查'):self.assertIn(text,raw)
        for text in ('test-user','test-only','aB12'):self.assertNotIn(text,raw)
    async def test_network_failure_after_submit_always_pauses(self):
        self.portal.log=lambda msg,**kw:self.logs.append(msg)
        async def fail(page,ctx,session):
            await ctx.set_offline(True);self.portal.post_armed=True
            raise RuntimeError('net::ERR_EMPTY_RESPONSE')
        with patch.object(self.portal,'drive',side_effect=fail):r=await self.portal._run_browser()
        self.assertEqual(r.kind,'exception');self.assertTrue(r.pause)


class PreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import App
        cls.tmp=tempfile.TemporaryDirectory();cls.root=tk.Tk();cls.root.attributes('-alpha',0.0)
        cls.app=App(cls.root,folder=cls.tmp.name,smoke=True)
        cls.root.after_cancel(cls.app.smoke_after)
        cls.panel=cls.app.evidence_panel
        cls.app.show_view('evidence');cls.root.update()
    @classmethod
    def tearDownClass(cls):
        cls.app.quit()
        for h in cls.app.logger.handlers[:]:h.close();cls.app.logger.removeHandler(h)
        cls.tmp.cleanup()
    def test_repeated_resize_hide_and_switch_keeps_image_and_monitor_state(self):
        for i in range(60):
            self.panel.show_image(Image.new('RGB',(1280,800),'red'))
            self.root.geometry(f'{1080+i%3*8}x{720+i%4*8}');self.root.update()
            if i%5==0:
                self.panel.preview.pack_forget();self.root.update()
                self.panel.preview.pack(fill='both',expand=True);self.root.update()
        self.assertIsNotNone(self.panel.preview_image);self.assertFalse(self.app.stop.is_set())
    def test_render_error_logs_locally_without_stopping_monitor(self):
        self.panel.preview_source=Image.new('RGB',(10,10),'red');self.panel.preview_size=None
        with patch('evidence_view.ImageTk.PhotoImage',side_effect=tk.TclError('image is gone')):self.panel.redraw_image()
        self.assertFalse(self.app.stop.is_set())
        with self.app.ledger._db() as db:self.assertTrue(db.execute("SELECT 1 FROM events WHERE kind='preview_error'").fetchone())


if __name__=='__main__':unittest.main()
