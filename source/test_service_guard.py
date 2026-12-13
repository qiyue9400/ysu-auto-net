import asyncio,json,queue,tempfile,threading,time,unittest
from pathlib import Path
from unittest.mock import Mock,AsyncMock,patch
from service_guard import service_proof,read_request_allowed,CorrectionGuard
from safety import Ledger
from portal import Result,remember_requested

class ProofTests(unittest.TestCase):
    def payload(self):return dict(code=200,data=dict(portalOnlineUserInfo=dict(service='中国电信',userId='test-user'),onlineUser=dict(userName='local-user')))
    def test_school_service_field_is_positive_proof(self):
        self.assertEqual(service_proof(self.payload(),'test-user')['service'],'中国电信')
        self.assertTrue(service_proof(self.payload(),'test-user')['account_matches'])
    def test_wrong_account_can_display_but_cannot_auto_correct(self):
        self.assertFalse(service_proof(self.payload(),'another-user')['account_matches'])
    def test_failed_or_ambiguous_payload_is_not_guessed(self):
        for data in ({},dict(code=500),dict(code=200,data={}),dict(code=200,data=dict(portalOnlineUserInfo={'service':'中国电信'})),dict(code=200,data=dict(portalOnlineUserInfo={'service':'全部服务'},onlineUser={'name':'test'}))):
            self.assertIsNone(service_proof(data,'test'))
    def test_no_full_identity_is_returned(self):
        result=service_proof(self.payload(),'test-user')
        self.assertEqual(set(result),{'service','account_matches','source'})
        self.assertNotIn('test-user',json.dumps(result));self.assertNotIn('local-user',json.dumps(result))
    def test_read_only_routes_block_login_logout_and_service_change(self):
        for path in ('/eportal/network/setService','/eportal/network/userOnline','/eportal/network/serviceLogin','/eportal/network/offline','/portal/portalAuthen/logout'):
            for method in ('GET','POST'):self.assertFalse(read_request_allowed(method,'https://auth1.ysu.edu.cn'+path))
        self.assertFalse(read_request_allowed('POST','https://cer.ysu.edu.cn/authserver/login'))
        self.assertFalse(read_request_allowed('GET','https://auth1.ysu.edu.cn.evil.test/'))
        self.assertFalse(read_request_allowed('GET','http://auth1.ysu.edu.cn/'))
    def test_only_known_configuration_posts_are_allowed(self):
        self.assertTrue(read_request_allowed('GET','https://auth1.ysu.edu.cn/eportal/adaptor/getOnlineUserInfo?sessionId=test'))
        self.assertTrue(read_request_allowed('POST','https://auth1.ysu.edu.cn/eportal/workFlow/getCurrentNode'))
        self.assertFalse(read_request_allowed('POST','https://auth1.ysu.edu.cn/eportal/workFlow/updateUserSession'))
    def test_durable_correction_marker_survives_restart_and_clears_on_proof(self):
        with tempfile.TemporaryDirectory() as tmp:
            guard=CorrectionGuard(tmp,'hashed','wifi','中国电信');self.assertFalse(guard.pending())
            guard.mark(7);other=CorrectionGuard(tmp,'hashed','wifi','中国电信');self.assertTrue(other.pending())
            other.clear();self.assertFalse(guard.pending());self.assertFalse(list(Path(tmp).glob('*.new')))
    def test_corrupt_correction_marker_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp)/'service-correction.json').write_text('incomplete','utf-8')
            self.assertTrue(CorrectionGuard(tmp,'hashed','wifi','中国电信').pending())
    def test_remember_flag_must_be_explicit_boolean_true(self):
        self.assertTrue(remember_requested('{"rememberService":true}'))
        self.assertTrue(remember_requested('rememberService=true'))
        for raw in ('{}','{"rememberService":false}','{"rememberService":"true"}','rememberService=false','rememberService=1'):
            self.assertFalse(remember_requested(raw))

class FakeRecording:
    def __init__(self,*args,**kw):self.active=False;self.record={}
    def add_attempt(self,ident):pass
    def start(self):pass

class OnlineCorrectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app import App
        self.tmp=tempfile.TemporaryDirectory();self.folder=Path(self.tmp.name)
        self.app=App.__new__(App);a=self.app
        a.folder=self.folder;a.ledger=Ledger(self.folder/'safety.db','test-user')
        a.cfg=dict(user='test-user',service='中国电信',wifi_list=[{'ssid':'iYanDa'}],auto_correct_service=True)
        a.telemetry=Mock();a.stop=threading.Event();a.events=queue.Queue();a.service_check_requested=threading.Event()
        a.next_service_check=0;a.last_service_ssid=None;a.log=Mock(return_value=True);a.set_status=Mock()
        a.attempt=AsyncMock(return_value=Result('service_mismatch','仍为其他服务',True,service='校园网'))
        a.recording=None
        self.proof=dict(service='校园网',account_matches=True,source='school')
        self.patches=[patch('app.current_ssid',return_value='iYanDa'),patch('service_guard.read_current_service',new=AsyncMock(side_effect=lambda *args:self.proof)),patch('media.Recording',FakeRecording)]
        for p in self.patches:p.start()
    async def asyncTearDown(self):
        for p in reversed(self.patches):p.stop()
        self.tmp.cleanup()
    async def test_failed_correction_is_reserved_once_and_not_repeated(self):
        self.assertTrue(await self.app.check_service(None));self.assertEqual(self.app.ledger.status()['used'],1)
        self.app.service_check_requested.set();await self.app.check_service(None)
        self.app.attempt.assert_awaited_once();self.assertEqual(self.app.ledger.status()['used'],1)
        self.assertTrue(CorrectionGuard(self.folder,self.app.ledger.account,'iYanDa','中国电信').pending())
    async def test_correct_service_only_reads_without_spending_attempt(self):
        self.proof=dict(self.proof,service='中国电信')
        self.assertFalse(await self.app.check_service(None));self.app.attempt.assert_not_awaited()
        self.assertEqual(self.app.ledger.status()['used'],0)
    async def test_unknown_service_does_not_submit_or_spend_attempt(self):
        self.proof=None
        self.assertFalse(await self.app.check_service(None));self.app.attempt.assert_not_awaited()
        self.assertEqual(self.app.ledger.status()['used'],0)
    async def test_other_account_and_disabled_correction_do_not_submit(self):
        self.proof=dict(self.proof,account_matches=False);await self.app.check_service(None)
        self.proof=dict(self.proof,account_matches=True);self.app.cfg['auto_correct_service']=False
        self.app.service_check_requested.set();await self.app.check_service(None)
        self.app.attempt.assert_not_awaited();self.assertEqual(self.app.ledger.status()['used'],0)
    async def test_successful_correction_requires_service_proof_to_clear_marker(self):
        self.app.attempt=AsyncMock(return_value=Result('success','恢复',service='中国电信'))
        await self.app.check_service(None)
        self.assertFalse(CorrectionGuard(self.folder,self.app.ledger.account,'iYanDa','中国电信').pending())
        self.assertEqual(self.app.ledger.status()['used'],1)
    async def test_five_attempt_limit_still_blocks_service_correction(self):
        clock=[time.time()];self.app.ledger.clock=lambda:clock[0]
        for i in range(5):
            ident=self.app.ledger.reserve();self.app.ledger.finish(ident,'success');self.app.ledger.stable_online();clock[0]+=61
        await self.app.check_service(None)
        self.app.attempt.assert_not_awaited();self.assertEqual(self.app.ledger.status()['used'],5)

if __name__=='__main__':unittest.main(verbosity=2)
