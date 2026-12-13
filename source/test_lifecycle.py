"""Real process termination tests use isolated data and never open a network."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from lifecycle import RunSession, setup_logging
from safety import Ledger, Denied, data_dir


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.folder=Path(self.tmp.name)
        self.path=self.folder/'safety.db'
        self.now=1700000000.0
        self.ledger=Ledger(self.path,'test',clock=lambda:self.now)

    def tearDown(self):self.tmp.cleanup()

    def run_session(self):return RunSession(self.path,'3.1.0',clock=lambda:self.now)

    def test_clean_exit_is_persisted_and_not_reported_as_crash(self):
        a=self.run_session();a.attach(self.ledger);a.clean_exit()
        b=self.run_session()
        self.assertFalse(b.had_unclean);self.assertEqual(b.attach(self.ledger),[])
        self.assertEqual(sum(r[1]=='program_exit' for r in self.ledger.query_events()),1)
        b.clean_exit()

    def test_abnormal_even_when_monitor_was_stopped(self):
        a=self.run_session();a.attach(self.ledger)
        self.ledger.mark_monitor(True);self.ledger.mark_monitor(False)
        self.now+=20;b=self.run_session()
        self.assertTrue(b.had_unclean);self.assertEqual(len(b.attach(self.ledger)),1)
        self.assertEqual(sum(r[1]=='crash' for r in self.ledger.query_events()),1)
        b.clean_exit()

    def test_restart_reports_dirty_session_exactly_once(self):
        a=self.run_session();a.attach(self.ledger);self.now+=10;a.pulse()
        self.now+=100;b=self.run_session();b.attach(self.ledger);b.attach(self.ledger);b.clean_exit()
        c=self.run_session();self.assertFalse(c.had_unclean);c.attach(self.ledger)
        self.assertEqual(sum(r[1]=='crash' for r in self.ledger.query_events()),1)
        c.clean_exit()

    def test_startup_failure_before_account_load_is_recovered(self):
        a=self.run_session();a.record_error('RuntimeError')
        self.now+=10;b=self.run_session();reports=b.attach(self.ledger)
        self.assertEqual(len(reports),1);self.assertIn('RuntimeError',reports[0]);b.clean_exit()

    def test_heartbeat_failure_disables_future_work(self):
        run=self.run_session()
        with patch.object(run,'pulse',side_effect=OSError('test')):
            run.start_heartbeat();run.thread.join(7)
        self.assertTrue(run.failed.is_set());run.stop_heartbeat()

    def test_realtime_start_and_count_rollback_together(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON events WHEN NEW.kind='retry' BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.DatabaseError):self.ledger.reserve()
        self.assertEqual(self.ledger.status()['used'],0)
        self.assertEqual(self.ledger.status()['episode'],0)
        self.assertFalse(any(r[1]=='retry' for r in self.ledger.query_events()))

    def test_result_and_finish_rollback_together(self):
        ident=self.ledger.reserve()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TRIGGER fail_result BEFORE INSERT ON events WHEN NEW.kind='retry_result' BEGIN SELECT RAISE(ABORT,'test'); END")
        with self.assertRaises(sqlite3.DatabaseError):self.ledger.finish(ident,'success')
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT outcome FROM attempts').fetchone()[0],'reserved')

    def test_duplicate_finish_cannot_overwrite_success(self):
        ident=self.ledger.reserve();self.ledger.finish(ident,'success',detail='test success')
        self.assertFalse(self.ledger.finish(ident,'exception'))
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT outcome FROM attempts').fetchone()[0],'success')
        self.assertEqual(sum(r[1]=='retry_result' for r in self.ledger.query_events()),1)

    def test_pending_attempt_survives_recovery_without_refund(self):
        self.ledger.confirm_connection(False);self.ledger.reserve()
        self.now+=1;self.ledger.recover_previous_session();self.ledger.recover_previous_session()
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT outcome FROM attempts').fetchone()[0],'interrupted')
        self.assertEqual(self.ledger.status()['used'],1)
        self.assertEqual(sum(r[1]=='retry_result' for r in self.ledger.query_events()),1)
        self.assertEqual(self.ledger.statistics()['disconnected'],1)

    def test_old_attempt_missing_visible_start_is_repaired_from_evidence(self):
        ident=self.ledger.reserve()
        with closing(sqlite3.connect(self.path)) as db, db:db.execute("DELETE FROM events WHERE kind='retry'")
        self.now+=10;self.ledger.recover_previous_session();self.ledger.recover_previous_session()
        starts=[r for r in self.ledger.query_events() if r[1]=='retry']
        self.assertEqual(len(starts),1);self.assertEqual(starts[0][0],1700000000.0)

    def test_old_existing_start_is_linked_without_duplicate(self):
        ident=self.ledger.reserve()
        with closing(sqlite3.connect(self.path)) as db, db:db.execute("UPDATE events SET attempt_id=NULL WHERE kind='retry'")
        self.ledger.recover_previous_session()
        self.assertEqual(sum(r[1]=='retry' for r in self.ledger.query_events()),1)

    def test_production_ignores_disposable_test_directory(self):
        with patch.dict(os.environ,{'YSU_V3_DATA_DIR':str(self.folder)}):
            self.assertNotEqual(data_dir(),self.folder)
            self.assertEqual(data_dir(test=True),self.folder)

    def test_five_interrupted_attempts_cannot_restart_budget(self):
        for _ in range(5):
            self.now=max(self.now,self.ledger.status()['next_at']+1)
            self.ledger.reserve()
        self.ledger.recover_previous_session();self.ledger.stable_online()
        self.assertEqual(self.ledger.status()['used'],5)
        with self.assertRaises(Denied):self.ledger.reserve()

    def test_ui_refresh_exception_does_not_remove_refresh_loop(self):
        from app import App
        from unittest.mock import Mock
        app=App.__new__(App);app.closing=False;app.root=Mock()
        app._drain=Mock(side_effect=ValueError('test'));app.record_exception=Mock()
        app.drain()
        app.record_exception.assert_called_once()
        app.root.after.assert_called_once_with(250,app.drain)

    def test_log_write_failure_stops_subsequent_login(self):
        from app import App
        from unittest.mock import Mock
        import queue,threading
        app=App.__new__(App);app.stop=threading.Event();app.events=queue.Queue();app.offline=True
        app.ledger=Mock();app.logger=Mock();app.ledger.add_event.side_effect=OSError('test')
        self.assertFalse(app.log('test event'))
        self.assertTrue(app.stop.is_set());app.logger.info.assert_not_called()

    def test_file_is_forced_to_disk_before_logging_returns(self):
        from unittest.mock import Mock
        from lifecycle import DurableLogHandler
        import logging
        handler=DurableLogHandler(self.folder/'file.log',encoding='utf-8')
        try:
            with patch('lifecycle.os.fsync',side_effect=OSError('test')):
                with self.assertRaises(OSError):handler.emit(logging.makeLogRecord({'msg':'test'}))
        finally:handler.close()

    def kill_child(self,mode):
        code='''
from pathlib import Path
import sys,time
from safety import Ledger
from lifecycle import RunSession,setup_logging
folder=Path(sys.argv[1]);ledger=Ledger(folder/'safety.db','test')
run=RunSession(folder/'safety.db','3.1.0');run.attach(ledger)
logger=setup_logging(folder)
ledger.mark_monitor(True);ledger.confirm_connection(False)
ident=ledger.reserve();logger.info('start committed before termination')
if sys.argv[2]=='result':ledger.finish(ident,'success',detail='result committed before termination')
print('READY',flush=True)
time.sleep(120)
'''
        process=subprocess.Popen([sys.executable,'-c',code,str(self.folder),mode],cwd=Path(__file__).parent,
                                 stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            # communicate(timeout) bounds startup failures; READY precedes sleep.
            import queue,threading
            lines=queue.Queue()
            reader=threading.Thread(target=lambda:lines.put(process.stdout.readline()),daemon=True);reader.start()
            self.assertEqual(lines.get(timeout=15).strip(),'READY')
            process.kill();process.wait(timeout=10)
        finally:
            if process.poll() is None:process.kill();process.wait(timeout=10)
            process.stdout.close();process.stderr.close()

    def test_hard_kill_after_start_keeps_file_event_and_attempt(self):
        self.kill_child('start')
        self.assertIn('start committed', (self.folder/'app.log').read_text(encoding='utf-8'))
        run=RunSession(self.path,'3.1.0');self.assertEqual(len(run.attach(self.ledger)),1)
        self.ledger.recover_previous_session(report_unclean=False)
        self.assertEqual(self.ledger.statistics()['reconnected'],1)
        self.assertEqual(sum(r[1]=='retry' for r in self.ledger.query_events()),1)
        self.assertEqual(sum(r[1]=='retry_result' for r in self.ledger.query_events()),1)
        run.clean_exit()

    def test_hard_kill_after_result_keeps_success_and_no_double_count(self):
        self.kill_child('result')
        run=RunSession(self.path,'3.1.0');run.attach(self.ledger)
        self.ledger.recover_previous_session(report_unclean=False)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT outcome FROM attempts').fetchone()[0],'success')
        self.assertEqual(self.ledger.statistics()['reconnected'],1)
        self.assertEqual(sum(r[1]=='retry_result' for r in self.ledger.query_events()),1)
        run.clean_exit()


if __name__=='__main__':unittest.main(verbosity=2)
