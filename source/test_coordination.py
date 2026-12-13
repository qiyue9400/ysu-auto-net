import asyncio
import json
from pathlib import Path
import queue
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock,AsyncMock,patch
from coordination import operation_lock,automatic_turn
from api_schema import complete_guide,ROUTES
from api_selftest import FakeApp
from api_runtime import ApiController

class TurnTests(unittest.TestCase):
    def test_only_mutating_turn_is_excluded(self):
        app=types.SimpleNamespace(api_handoff=False)
        with automatic_turn(app) as granted:
            self.assertTrue(granted)
            with automatic_turn(app) as second:self.assertFalse(second)
        self.assertFalse(operation_lock(app).locked())
    def test_api_intent_stops_new_mutation_turn_not_monitor_flag(self):
        app=types.SimpleNamespace(api_handoff=True,monitor=True)
        with automatic_turn(app) as granted:self.assertFalse(granted)
        self.assertTrue(app.monitor);self.assertFalse(operation_lock(app).locked())
    def test_exception_always_returns_turn(self):
        app=types.SimpleNamespace(api_handoff=False)
        with self.assertRaises(ValueError):
            with automatic_turn(app):raise ValueError('fixture')
        self.assertFalse(operation_lock(app).locked())

class MonitorContinuesTests(unittest.IsolatedAsyncioTestCase):
    async def test_offline_is_still_detected_and_recorded_during_api_operations(self):
        from app import App
        from network import Probe
        with tempfile.TemporaryDirectory() as tmp:
            from safety import Ledger
            a=App.__new__(App);a.folder=Path(tmp);a.cfg={};a.stop=threading.Event();a.api_handoff=True
            a.network_operation_lock=threading.Lock();a.events=queue.Queue();a.ledger=Ledger(a.folder/'safety.db','fixture')
            a.logger=Mock();a.log=Mock();a.set_status=Mock();a.prefer_network=AsyncMock();a.end_recording=AsyncMock();a.recording=None
            turns=[]
            async def wait(seconds):
                turns.append(seconds)
                if len(turns)>=4:a.stop.set()
            a.wait=wait
            with patch('app.probe',return_value=Probe(False)),patch('app.LocalOCR'):
                await a.monitor_loop()
            self.assertEqual(a.ledger.statistics()['disconnected'],1)
            self.assertEqual(a.ledger.status()['used'],0);a.prefer_network.assert_not_awaited()
            self.assertEqual(len(turns),4)
    async def test_operation_waits_for_current_auto_turn_without_pausing_monitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            app=FakeApp(tmp);app.monitor=True;app.cfg['monitor_enabled']=True
            c=ApiController(app,0);app.api=c;app.network_operation_lock.acquire()
            task=asyncio.create_task(c.takeover({}))
            try:
                await asyncio.sleep(.25)
                self.assertFalse(task.done());self.assertTrue(app.monitor);self.assertTrue(app.api_handoff)
                app.network_operation_lock.release();await task
                self.assertTrue(c.operation_owned)
                await c.release('fixture');self.assertTrue(app.monitor)
                self.assertFalse(app.network_operation_lock.locked());self.assertFalse(app.api_handoff)
            finally:
                if app.network_operation_lock.locked() and not c.operation_owned:app.network_operation_lock.release()
                if not task.done():task.cancel()
                await c.release('fixture');app.close()

class CompleteGuideTests(unittest.TestCase):
    def test_one_document_contains_connection_all_routes_examples_and_scripts(self):
        text=complete_guide({'base_url':'http://127.0.0.1:49991','sdk':'C:/fixture/api_client.py'})
        for item in ('http://127.0.0.1:49991/api/v1','C:/fixture/api_client.py','from api_client import Client','Invoke-RestMethod','记住上网选择','school_login'):
            self.assertIn(item,text)
        for route in ROUTES:self.assertIn(route['method']+' '+route['path'],text)
        self.assertNotIn('AI 接管',text)
    def test_page_has_single_complete_document_and_no_manual_mode_control(self):
        source=(Path(__file__).parent/'api_docs.py').read_text('utf-8')
        self.assertNotIn('CTkTabview',source);self.assertNotIn('结束 AI 接管',source)
        self.assertIn('复制完整接口文档',source);self.assertIn('complete_guide(self.connection_info())',source)

if __name__=='__main__':unittest.main(verbosity=2)
