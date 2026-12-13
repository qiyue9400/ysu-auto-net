"""v3.3 data-home, conservative recovery, recorder and media-gallery regressions."""
import asyncio
from datetime import datetime
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch,Mock

from PIL import Image
from safety import Ledger,data_dir
from storage import merge_history,prepare_storage,recover_runtime_log,stable_home
from media import AviWriter,avi_frames,Recording,recover_recordings,incident_files,minimize_page
from portal import Portal,Result


class StorageTests(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()

    def ledger(self,name,now=1792548754):return Ledger(self.root/(name+'.db'),'test',clock=lambda:now)

    def test_production_home_independent_of_version_appdata_and_working_directory(self):
        with patch.dict(os.environ,APPDATA=str(self.root/'other'),YSU_V3_DATA_DIR=str(self.root/'test')):
            self.assertEqual(data_dir(),stable_home());self.assertEqual(data_dir(test=True),self.root/'test')

    def test_colliding_attempt_ids_preserve_both_and_deduplicate_reimport(self):
        a=self.ledger('a',1792548754);b=self.ledger('b',1792556842)
        a.confirm_connection(False);b.confirm_connection(False)
        a.finish(a.reserve(),'exception');b.finish(b.reserve(),'success')
        self.assertGreater(merge_history(a.path,b.path),0)
        self.assertEqual(a.statistics()['reconnected'],2)
        with a._db() as db:
            attempts=db.execute('SELECT id,ts,outcome FROM attempts ORDER BY ts').fetchall()
            retries=db.execute("SELECT attempt_id FROM events WHERE kind='retry' ORDER BY ts").fetchall()
        self.assertNotEqual(attempts[0][0],attempts[1][0]);self.assertEqual([r[0] for r in retries],[r[0] for r in attempts])
        self.assertEqual(merge_history(a.path,b.path),0);self.assertEqual(a.statistics()['reconnected'],2)

    def test_bootstrap_recovers_1012_into_existing_other_history_without_replacement(self):
        seed=self.ledger('seed',datetime(2026,10,21,10,12,34).timestamp());seed.confirm_connection(False)
        folder=self.root/'data';folder.mkdir();live=Ledger(folder/'safety.db','test',clock=lambda:1792556842)
        live.add_event('原有事件');ident=os.stat(live.path).st_ino
        first=prepare_storage(folder,legacy=self.root/'missing',seed=seed.path)
        second=prepare_storage(folder,legacy=self.root/'missing',seed=seed.path)
        self.assertEqual(first,second);self.assertEqual(os.stat(live.path).st_ino,ident)
        self.assertTrue(any(r[3]=='原有事件' for r in live.query_events()))
        rows=live.outage_timeline();self.assertEqual(len(rows),1)
        self.assertEqual(datetime.fromtimestamp(rows[0]['start']).strftime('%H:%M:%S'),'10:12:34')

    def test_five_source_attempts_cannot_be_lost_on_migration(self):
        a=self.ledger('a');now=[1792548754]
        b=Ledger(self.root/'b.db','test',clock=lambda:now[0])
        for _ in range(5):
            now[0]=max(now[0],b.status()['next_at']+1);b.reserve()
        merge_history(a.path,b.path)
        self.assertEqual(a.statistics()['reconnected'],5)
        self.assertEqual(a.status()['used'],5)

    def test_runtime_log_restores_only_explicit_start_and_preserves_count(self):
        ledger=self.ledger('log',datetime(2026,10,21,13).timestamp())
        path=self.root/'log.txt';path.write_text('[2026-10-21 12:27:21] pid=1 连续 3 次检测失败，确认一次断网\n[2026-10-21 12:27:22] pid=1 开始自动尝试 #1；最近 24 小时累计 1/5\n[2026-10-21 12:27:44] pid=1 登录流程安全暂停：Error\n',encoding='utf-8')
        recover_runtime_log(ledger,path);recover_runtime_log(ledger,path)
        self.assertEqual(ledger.statistics()['disconnected'],1);self.assertEqual(ledger.status()['used'],1)
        with ledger._db() as db:self.assertEqual(db.execute('SELECT outcome FROM attempts').fetchone()[0],'exception')

    def test_precise_db_evidence_coalesces_restored_whole_second_log(self):
        a=self.ledger('a',1792556842);b=self.ledger('b',1792556841.25)
        text=self.root/'runtime.log';text.write_text('[2026-10-21 12:27:21] pid=1 连续 3 次检测失败，确认一次断网\n[2026-10-21 12:27:22] pid=1 开始自动尝试 #1；最近 24 小时累计 1/5\n',encoding='utf-8')
        recover_runtime_log(a,text)
        b.confirm_connection(False);b.clock=lambda:1792556842.25;b.reserve()
        merge_history(a.path,b.path)
        self.assertEqual(a.statistics()['reconnected'],1)
        self.assertEqual(a.statistics()['disconnected'],1)


class AviTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        buf=io.BytesIO();Image.new('RGB',(960,600),'red').save(buf,format='JPEG');self.jpeg=buf.getvalue()
    def tearDown(self):self.tmp.cleanup()

    def test_standard_video_decodes_all_frames_and_duration(self):
        path=self.root/'test.avi';writer=AviWriter(path)
        for _ in range(8):writer.append(self.jpeg)
        writer.close();writer.close()
        frames=list(avi_frames(path));self.assertEqual(len(frames),8)
        with Image.open(io.BytesIO(frames[-1])) as im:self.assertEqual(im.size,(960,600))
        try:import cv2
        except ImportError:return
        cap=cv2.VideoCapture(str(path))
        try:
            self.assertTrue(cap.isOpened());self.assertEqual(cap.get(cv2.CAP_PROP_FRAME_COUNT),8)
            self.assertEqual(cap.get(cv2.CAP_PROP_FPS),2);self.assertTrue(cap.read()[0])
        finally:cap.release()

    def test_frame_survives_abrupt_process_exit_without_final_index(self):
        script="from pathlib import Path; from media import AviWriter; from PIL import Image; import io,os,sys; b=io.BytesIO(); Image.new('RGB',(960,600),'red').save(b,format='JPEG'); w=AviWriter(Path(sys.argv[1])); w.append(b.getvalue()); os._exit(0)"
        path=self.root/'crashed.avi'
        subprocess.run([sys.executable,'-c',script,str(path)],cwd=Path(__file__).parent,check=True,timeout=15)
        self.assertEqual(len(list(avi_frames(path))),1)


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.logs=[];self.ended=Mock()
    async def asyncTearDown(self):self.tmp.cleanup()

    def recording(self,**kwargs):
        return Recording(self.root,'account',1792548754,{},lambda msg,**kw:self.logs.append(msg),on_end=self.ended,**kwargs)

    async def test_success_and_failure_always_keep_video(self):
        for reason in ('联网成功','软件决定停止尝试'):
            rec=self.recording();rec.start();await asyncio.sleep(.06);await rec.finish(reason)
            self.assertFalse(rec.active);self.assertTrue((rec.folder/'reconnect.avi').exists())
            self.assertEqual(json.loads((rec.folder/'record.json').read_text('utf-8'))['reason'],reason)
            self.assertTrue(list(avi_frames(rec.folder/'reconnect.avi')))

    async def test_timeout_ends_without_recovery_and_does_not_restart_same_outage(self):
        rec=self.recording(limit=.6);rec.start();await asyncio.wait_for(rec.task,5)
        self.assertFalse(rec.active);self.assertIn('上限',rec.record['reason']);self.ended.assert_called_once()
        self.assertTrue(Recording.already_recorded(self.root,'account',1792548754))

    async def test_wall_clock_180_second_cap_and_360_frames(self):
        now=[0.0];rec=self.recording(clock=lambda:now[0],limit=999)
        await rec.capture();now[0]=500
        await rec.finish('达到3分钟上限')
        self.assertEqual(rec.record['duration'],180);self.assertEqual(len(list(avi_frames(rec.folder/'reconnect.avi'))),360)

    async def test_user_stop_threadsafe_signal_ends_immediately(self):
        rec=self.recording();rec.start();rec.request_finish('用户停止')
        for _ in range(100):
            if not rec.active and rec.writer.closed:break
            await asyncio.sleep(.02)
        self.assertFalse(rec.active);self.assertTrue(rec.writer.closed);self.assertEqual(rec.record['reason'],'用户停止')

    async def test_interrupted_recording_recovered_without_deleting_video(self):
        rec=self.recording();await rec.capture();rec.writer.file.close();rec.writer.closed=True
        before=(rec.folder/'reconnect.avi').read_bytes();recover_recordings(self.root)
        after=json.loads((rec.folder/'record.json').read_text('utf-8'))
        self.assertTrue(after['interrupted']);self.assertFalse(after['active'])
        self.assertEqual((rec.folder/'reconnect.avi').read_bytes(),before)

    async def test_media_view_empty_old_outage_does_not_create_fake_files(self):
        ledger=Ledger(self.root/'safety.db','test');ledger.confirm_connection(False)
        self.assertEqual(incident_files(self.root,ledger,ledger.outage_timeline()[0]),[])
        self.assertFalse((self.root/'diagnostics').exists())

    async def test_media_view_joins_recording_by_account_and_outage(self):
        ledger=Ledger(self.root/'safety.db','test');ledger.confirm_connection(False);row=ledger.outage_timeline()[0]
        rec=Recording(self.root,ledger.account,row['start'],{},lambda *a,**kw:None)
        await rec.finish('联网成功')
        files=incident_files(self.root,ledger,row)
        self.assertEqual({r['type'] for r in files},{'录屏','录制日志'})
        other=dict(row,start=row['start']-1)
        self.assertEqual(incident_files(self.root,ledger,other),[])

    async def test_visible_auth_browser_recorded_then_minimized_and_closed(self):
        rec=self.recording();rec.start();states=[]
        async def minimize_and_check(page):
            await minimize_page(page)
            if page and not page.is_closed():
                session=await page.context.new_cdp_session(page)
                try:states.append((await session.send('Browser.getWindowForTarget'))['bounds']['windowState'])
                finally:await session.detach()
        portal=Portal(self.root,dict(user='demo-user',password='demo-secret'),threading.Event(),lambda *a,**kw:None,recording=rec)
        async def success(page,ctx,session):
            await ctx.set_offline(True)
            await page.set_content('<h1>v3.3 离线重连验收（无真实校园网登录）</h1><p>demo-user</p><input value="demo-user"><p>连接成功</p>')
            await asyncio.sleep(.7);return Result('success','离线模拟联网成功')
        with patch.object(portal,'drive',side_effect=success),patch('media.minimize_page',side_effect=minimize_and_check):
            result=await portal._run_browser()
        self.assertEqual(result.kind,'success');self.assertFalse(rec.active)
        self.assertIn('minimized',states);self.assertTrue(list(avi_frames(rec.folder/'reconnect.avi')))


if __name__=='__main__':unittest.main()
