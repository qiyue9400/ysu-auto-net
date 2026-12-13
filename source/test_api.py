import asyncio
import concurrent.futures
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.request
import urllib.error
import uuid
from unittest.mock import patch,Mock,AsyncMock

from api_server import JobStore
from api_runtime import ApiController,ApiTun
from api_client import Client,ApiClientError
from api_schema import ApiError,ROUTES,openapi
from api_selftest import FakeApp
from safety import Denied,Ledger
from portal import Result

class JobStoreTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'jobs.db';self.store=JobStore(self.path)
    def tearDown(self):self.tmp.cleanup()
    def test_idempotency_never_creates_second_job(self):
        first,fresh=self.store.create('/auth/begin',{},'same-key-123');self.assertTrue(fresh)
        second,fresh=self.store.create('/auth/begin',{},'same-key-123');self.assertFalse(fresh);self.assertEqual(first,second)
    def test_key_cannot_be_reused_for_different_body_or_route(self):
        self.store.create('/proxy/tun',{'enabled':False},'same-key-123')
        with self.assertRaises(ApiError):self.store.create('/proxy/tun',{'enabled':True},'same-key-123')
        with self.assertRaises(ApiError):self.store.create('/auth/begin',{},'same-key-123')
    def test_restart_marks_pending_interrupted_without_replaying(self):
        ident,_=self.store.create('/auth/begin',{},'same-key-123');other=JobStore(self.path)
        self.assertEqual(other.get(ident)['state'],'interrupted');self.assertFalse(other.create('/auth/begin',{},'same-key-123')[1])
    def test_no_plaintext_request_credentials_are_persisted(self):
        secret='unique-private-fixture-password'
        self.store.create('/settings/update',{'password':secret},'same-key-123')
        self.assertNotIn(secret.encode(),self.path.read_bytes())
    def test_parallel_same_request_is_created_once(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            result=list(pool.map(lambda _:self.store.create('/auth/begin',{},'same-key-123'),range(12)))
        self.assertEqual(len({r[0] for r in result}),1);self.assertEqual(sum(r[1] for r in result),1)
    def test_missing_or_short_key_rejected(self):
        for key in ('','short',None):
            with self.assertRaises(ApiError):self.store.create('/a',{},key)

class ApiTransportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name);self.app=FakeApp(self.folder)
        self.api=ApiController(self.app,0);self.app.api=self.api;self.api.start();self.client=Client(self.folder/'api-connection.json')
    def tearDown(self):
        self.api.request_shutdown();self.api.thread.join(20);self.assertTrue(self.api.closed.is_set());self.app.close();self.tmp.cleanup()
    def raw(self,path='/api/v1/status',headers=None,data=None,method='GET'):
        hdr=dict(headers or {})
        request=urllib.request.Request(self.api.base_url+path,headers=hdr,data=data,method=method)
        try:
            with urllib.request.urlopen(request,timeout=10) as r:return r.status,r.read()
        except urllib.error.HTTPError as exc:return exc.code,exc.read()
    def control(self):
        result=self.client.run('/control/takeover');self.client.session=result['session_id'];return result
    def test_only_loopback_is_bound(self):self.assertEqual(self.api.server.server_address[0],'127.0.0.1')
    def test_connection_file_has_no_access_key(self):
        info=json.loads((self.folder/'api-connection.json').read_text('utf-8'))
        self.assertEqual(info['authentication'],'none');self.assertNotIn('token',info)
        self.assertFalse((self.folder/'api-auth.dat').exists())
    def test_no_authorization_header_is_needed(self):
        self.assertEqual(self.raw()[0],200)
        self.assertEqual(self.raw(headers={'Authorization':''})[0],200)
    def test_logout_endpoints_do_not_exist(self):
        for path in ('/auth/logout','/network/offline','/browser/logout'):
            self.assertEqual(self.raw('/api/v1'+path)[0],404)
            self.assertEqual(self.raw('/api/v1'+path,{'Content-Type':'application/json'},b'{}','POST')[0],404)
    def test_origin_and_rebinding_host_rejected(self):
        self.assertEqual(self.raw(headers={'Origin':'https://evil.test'})[0],403)
        self.assertEqual(self.raw(headers={'Host':'evil.test'})[0],403)
    def test_invalid_json_and_content_type_rejected(self):
        headers={'Content-Type':'application/json','Idempotency-Key':uuid.uuid4().hex}
        self.assertEqual(self.raw('/api/v1/network/probe',headers,b'broken','POST')[0],400)
        headers['Content-Type']='text/plain';self.assertEqual(self.raw('/api/v1/network/probe',headers,b'{}','POST')[0],415)
    def test_missing_idempotency_key_rejected(self):
        self.assertEqual(self.raw('/api/v1/network/probe',{'Content-Type':'application/json'},b'{}','POST')[0],400)
    def test_unknown_endpoint_does_not_call_anything(self):self.assertEqual(self.raw('/api/v1/execute-system-command')[0],404)
    def test_docs_catalog_and_openapi_match_all_routes(self):
        doc=self.client.get('/openapi.json');self.assertEqual(doc['openapi'],'3.1.0')
        self.assertEqual(sum(len(v) for v in doc['paths'].values()),len(ROUTES))
        self.assertTrue(all('security' in value for path in doc['paths'].values() for value in path.values()))
        self.assertTrue(all(value['security']==[] for path in doc['paths'].values() for value in path.values()))
    def test_settings_never_return_password_or_account(self):
        self.app.cfg['password']='do-not-return-secret';self.app.cfg['user']='private-student'
        result=self.client.get('/settings');self.assertTrue(result['password_configured'])
        self.assertNotIn('do-not-return-secret',json.dumps(result));self.assertNotIn('private-student',json.dumps(result))
    def test_mutation_coordinates_automatically_without_stopping_monitor(self):
        self.app.cfg['monitor_enabled']=True;self.app.monitor=True
        with patch.object(self.api.tun,'set',return_value={'enabled':False}) as change:
            result=self.client.run('/proxy/tun',{'enabled':False})
        self.assertFalse(result['enabled']);change.assert_called_once()
        self.assertTrue(self.app.monitor);self.assertNotIn('pause',self.app.gui_calls)
        self.assertIn('cooperate_begin',self.app.gui_calls)
        self.assertEqual(self.app.ledger.status()['used'],0)
    def test_legacy_takeover_is_optional_idempotent_and_monitor_continues(self):
        key=uuid.uuid4().hex;job=self.client.post('/control/takeover',request_id=key);self.client.wait(job)
        duplicate=self.client.post('/control/takeover',request_id=key);self.assertEqual(job['id'],duplicate['id'])
        again=self.client.run('/control/takeover');self.assertEqual(again['session_id'],self.api.owner['id'])
        self.assertEqual(self.app.gui_calls.count('cooperate_begin'),1);self.assertNotIn('pause',self.app.gui_calls)
    def test_read_only_queries_spend_no_attempts(self):
        for path in ('/status','/statistics','/outages','/timeline','/attempts','/logs?offline_only=true','/artifacts','/browser/scripts'):
            self.client.get(path)
        self.assertEqual(self.app.ledger.status()['used'],0)
    def test_unknown_credentials_block_before_reserving(self):
        with self.client.control():
            with self.assertRaises(ApiClientError):self.client.run('/auth/attempts/begin')
        self.assertEqual(self.app.ledger.status()['used'],0)
    def test_lease_expiry_restores_original_monitor_state(self):
        self.app.cfg['monitor_enabled']=True;self.app.monitor=True;self.control()
        self.assertTrue(self.app.monitor)
        self.api.owner['expires_at']=time.time()-1
        end=time.time()+4
        while time.time()<end and self.app.api_handoff:time.sleep(.1)
        self.assertTrue(self.app.monitor);self.assertFalse(self.app.api_handoff)
    def test_idle_stop_reports_no_operation_and_keeps_api_alive(self):
        self.assertFalse(self.api.request_cancel()['requested'])
        self.assertEqual(self.raw()[0],200);self.assertIsNone(self.api.owner)
    def test_explicit_monitor_stop_remains_off_after_cleanup(self):
        self.app.cfg['monitor_enabled']=True;self.app.monitor=True;self.control()
        self.client.run('/monitor/stop')
        self.assertFalse(self.app.monitor);self.assertFalse(self.app.cfg['monitor_enabled'])
        self.assertFalse(self.app.api_handoff);self.assertEqual(self.raw()[0],200)
    def test_stop_cancels_waiting_turn_without_stopping_monitor_or_api(self):
        self.app.cfg['monitor_enabled']=True;self.app.monitor=True
        self.app.network_operation_lock.acquire()
        try:
            job=self.client.post('/browser/open')
            end=time.time()+3
            while not self.api.owner and time.time()<end:time.sleep(.05)
            self.assertTrue(self.api.request_cancel(resume=True)['requested'])
            with self.assertRaises(ApiClientError):self.client.wait(job)
        finally:self.app.network_operation_lock.release()
        end=time.time()+3
        while self.api.owner and time.time()<end:time.sleep(.05)
        self.assertIsNone(self.api.owner);self.assertTrue(self.app.monitor);self.assertEqual(self.raw()[0],200)
    def test_no_explicit_session_is_required_by_openapi(self):
        doc=self.client.get('/openapi.json')
        for path in doc['paths'].values():
            for operation in path.values():
                for parameter in operation.get('parameters',[]):
                    if parameter['name']=='X-Control-Session':self.assertFalse(parameter['required'])
    def test_wrong_session_cannot_mutate(self):
        self.control();self.client.session='wrong-session'
        with self.assertRaises(ApiClientError):self.client.run('/browser/open')
        self.assertFalse(self.api.browser.snapshot['open'])
    def test_immutable_login_limit_setting_rejected(self):
        with self.client.control():
            with self.assertRaises(ApiClientError):self.client.run('/settings/update',{'limit':999})
        self.assertNotIn('limit',self.app.cfg)
    def test_cancel_queued_job_does_not_execute(self):
        target,fresh=self.api.jobs.create('/window/show',{},uuid.uuid4().hex)
        self.api.cancelled.add(target);self.api.pending.put((target,'/api/v1/window/show',{},''))
        end=time.time()+3
        while time.time()<end and self.api.jobs.get(target)['state']=='pending':time.sleep(.05)
        self.assertEqual(self.api.jobs.get(target)['state'],'cancelled');self.assertNotIn('show',self.app.gui_calls)
    def test_artifacts_download_range_and_sensitive_files_forbidden(self):
        folder=self.folder/'api-evidence/2026-10-24/fixture';folder.mkdir(parents=True)
        path=folder/'browser.png';path.write_bytes(b'0123456789');ident=self.api.artifact_id(path)
        status,body=self.raw('/api/v1/artifacts/'+ident,{'Range':'bytes=2-5'})
        self.assertEqual(status,206);self.assertEqual(body,b'2345')
        with self.assertRaises(ApiError):self.api.artifact_id(self.folder/'api-auth.dat')
        self.api.artifacts['a'*32]=self.folder.parent/'outside-private.json'
        with self.assertRaises(ApiError):self.api.artifact_id(self.folder.parent/'outside-private.json')
    def test_source_script_endpoint_is_allowlisted(self):
        self.assertIn('async def drive',self.client.get('/browser/scripts/source?module=portal')['source'])
        self.assertEqual(self.raw('/api/v1/browser/scripts/source?module=../../api-auth')[0],400)
    def test_restart_binding_conflict_does_not_stop_current_server(self):
        extra=self.folder/'other';extra.mkdir();app=FakeApp(extra);other=ApiController(app,self.api.server.server_port)
        try:
            with self.assertRaises(OSError):other.start()
            self.assertTrue(other.closed.is_set());self.assertIn('version',self.client.get('/status'))
        finally:app.close()
    def test_date_and_kind_filters_and_pagination(self):
        self.app.log('fixture event','api')
        result=self.client.get('/logs?kind=api&limit=1');self.assertEqual(len(result['items']),1)
        self.assertEqual(result['items'][0]['kind'],'api')
        self.assertEqual(self.raw('/api/v1/logs?start=invalid')[0],400)

class FakeRecording:
    def __init__(self,*args,**kw):self.record={};self.active=True;self.page=None
    def add_attempt(self,i):pass
    def start(self):pass
    async def finish(self,why):self.active=False
    async def detach(self,page):pass

class ApiQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.app=FakeApp(self.tmp.name,credentials=True);self.c=ApiController(self.app,0);self.app.api=self.c
        self.c.owner=dict(id='test-session',ttl=180,expires_at=time.time()+180,resume=False)
        self.record=patch('media.Recording',FakeRecording);self.record.start()
    async def asyncTearDown(self):
        self.c.cancel.set();await self.c.release('test',resume=False);self.record.stop();self.app.close();self.tmp.cleanup()
    async def test_reserve_happens_once_before_any_browser(self):
        result=await self.c.begin_attempt();self.assertEqual(self.app.ledger.status()['used'],1)
        self.assertIsNone(self.c.browser.page)
        with self.assertRaises(ApiError):await self.c.begin_attempt()
        self.assertEqual(self.app.ledger.status()['used'],1)
        await self.c.finish_attempt(True);self.assertEqual(self.app.ledger.status()['used'],1)
    async def test_cancel_returns_turn_without_artificially_pausing_auto_reconnect(self):
        await self.c.begin_attempt();before=self.app.ledger.status()
        await self.c.finish_attempt(True);after=self.app.ledger.status()
        self.assertEqual(after['used'],1);self.assertFalse(after['paused'])
        self.assertEqual(after['next_at'],before['next_at']);self.assertGreater(after['next_at'],after['now'])
    async def test_original_reconnect_browser_also_rejects_logout_requests(self):
        await self.c.begin_attempt()
        route=Mock(request=Mock(url='https://auth1.ysu.edu.cn/eportal/network/offline',post_data='',method='POST'))
        route.abort=AsyncMock();route.fallback=AsyncMock()
        await self.c.portal.guard_route(route)
        route.abort.assert_awaited_once();route.fallback.assert_not_awaited()
    async def test_five_cap_cannot_be_bypassed_by_api_restart_or_success(self):
        clock=[time.time()];self.app.ledger.clock=lambda:clock[0]
        for i in range(5):
            await self.c.begin_attempt();await self.c.finish_result(Result('success','fixture'))
            self.app.ledger.stable_online();clock[0]+=61
        with self.assertRaises(Denied):await self.c.begin_attempt()
        reopened=Ledger(self.app.ledger.path,self.app.cfg['user'],clock=lambda:clock[0])
        self.assertEqual(reopened.status()['used'],5)
    async def test_declared_success_cannot_skip_real_probe(self):
        from network import Probe
        await self.c.begin_attempt()
        with patch('api_runtime.probe',return_value=Probe(False)):
            result=await self.c.finish_attempt()
        self.assertEqual(result['kind'],'api_unconfirmed');self.assertTrue(self.app.ledger.status()['paused'])
    async def test_active_lease_watchdog_cancels_when_worker_is_awaiting(self):
        self.c.owner['expires_at']=time.time()+.05
        self.c.lease_watch=asyncio.create_task(self.c.watch_lease());await asyncio.sleep(.3)
        self.assertTrue(self.c.cancel.is_set())
    async def test_failing_prepare_still_keeps_attempt_and_can_cancel(self):
        await self.c.begin_attempt();await self.c.finish_result(Result('proxy_error','fixture',True))
        self.assertEqual(self.app.ledger.status()['used'],1);self.assertTrue(self.app.ledger.status()['paused'])

class TunLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.folder=self.root/'clash';self.folder.mkdir()
        (self.folder/'verge.yaml').write_text('enable_tun_mode: true\n','utf-8')
        self.enabled=True;self.events=[];self.tun=ApiTun(self.root,lambda *a,**kw:self.events.append((a,kw)))
        self.state=patch.object(self.tun,'state',side_effect=lambda:(self.folder,{'tun':{'enable':self.enabled}}));self.state.start()
        def api(folder,path,method='GET',payload=None):
            if method=='PATCH':
                if self.tun.path.exists():self.assertIn('previous',json.loads(self.tun.path.read_text('utf-8')))
                self.enabled=payload['tun']['enable']
            return {'tun':{'enable':self.enabled}}
        self.api=patch('proxy_guard.api',side_effect=api);self.api.start()
        self.dns=patch('api_runtime.flush_dns',return_value={'flushed':True});self.dns_mock=self.dns.start()
    def tearDown(self):self.dns.stop();self.api.stop();self.state.stop();self.tmp.cleanup()
    def test_temporary_off_restores_and_flushes_once(self):
        self.tun.set(False);self.assertFalse(self.enabled);self.assertTrue(self.tun.path.exists());self.dns_mock.assert_called_once()
        self.assertTrue(self.tun.restore());self.assertTrue(self.enabled);self.assertFalse(self.tun.path.exists())
    def test_temporary_on_restores_originally_off(self):
        self.enabled=False;self.tun.set(True);self.assertTrue(self.enabled);self.tun.restore();self.assertFalse(self.enabled)
    def test_explicit_permanent_runtime_change_is_not_rolled_back(self):
        self.tun.set(False,False);self.tun.restore();self.assertFalse(self.enabled);self.assertFalse(self.tun.path.exists())
    def test_manual_clash_preference_wins_over_restore(self):
        self.tun.set(False);(self.folder/'verge.yaml').write_text('enable_tun_mode: false\n','utf-8')
        self.tun.restore();self.assertFalse(self.enabled)
    def test_corrupt_marker_does_not_guess_restore(self):
        self.tun.path.write_text('invalid','utf-8');self.assertFalse(self.tun.restore())

if __name__=='__main__':unittest.main(verbosity=2)
