"""Disk full / database locked: the queue bridge and the Agent lanes keep running, report the error and recover."""
import sqlite3, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch

import automation_agent.queue_bridge as qb
from automation_agent.runtime import AgentRuntime


def wait_for(cond, timeout=3):
    end = time.time() + timeout
    while time.time() < end:
        if cond(): return True
        time.sleep(.02)
    return False


class FlakyQueue:
    """A queue whose database is full until `healed` is set."""
    def __init__(self):
        self.lock = threading.RLock(); self.healed = threading.Event(); self.reads = 0
    def list(self):
        self.reads += 1
        if not self.healed.is_set(): raise sqlite3.OperationalError('database or disk is full')
        return []


class QueueBridgeStorageTest(unittest.TestCase):
    def test_bridge_survives_a_full_database_and_clears_the_error(self):
        q = FlakyQueue()
        with patch.object(qb, 'ERROR_RETRY', .05):
            b = qb.QueueBridge(q, agent=None)
            try:
                self.assertTrue(wait_for(lambda: b.error is not None))
                self.assertIn('disk is full', b.error['error']); self.assertTrue(b.thread.is_alive())
                q.healed.set()
                self.assertTrue(wait_for(lambda: b.error is None), 'the bridge goes on once the disk has room')
                self.assertTrue(b.thread.is_alive())
            finally:
                b.close()


class AgentStorageTest(unittest.TestCase):
    def test_lanes_survive_a_full_database_and_state_reports_it(self):
        with tempfile.TemporaryDirectory() as td, patch('automation_agent.runtime.STORAGE_RETRY', .05):
            r = AgentRuntime(Path(td))
            try:
                real = r.store.list; full = threading.Event(); full.set()
                def flaky():
                    if full.is_set(): raise sqlite3.OperationalError('database or disk is full')
                    return real()
                r.store.list = flaky
                self.assertTrue(wait_for(lambda: r.storage_error is not None))
                self.assertEqual(r.history(), {'tasks': [], 'logs': []}, '/state still answers')
                self.assertTrue(r.thread.is_alive() and r.wc_thread.is_alive())
                full.clear()
                self.assertTrue(wait_for(lambda: r.storage_error is None))
                self.assertTrue(r.thread.is_alive() and r.wc_thread.is_alive())
            finally:
                r.shutdown.set(); r.thread.join(2); r.wc_thread.join(2); r.store.db.close()

    def test_a_task_interrupted_by_a_failed_write_is_marked_for_review_later(self):
        with tempfile.TemporaryDirectory() as td, patch('automation_agent.runtime.STORAGE_RETRY', .05):
            r = AgentRuntime(Path(td))
            try:
                r.shutdown.set(); r.thread.join(2); r.wc_thread.join(2)  # drive review_unfinished by hand
                t = r.store.submit([{'action': 'WAIT', 'seconds': 0}]); tid = t['id'] if isinstance(t, dict) else t
                r.store.claim(tid); r.unreviewed.add(tid)
                r.review_unfinished()
                self.assertEqual(r.store.get(tid)['status'], 'needs_review'); self.assertEqual(r.unreviewed, set())
            finally:
                r.store.db.close()


if __name__ == '__main__':
    unittest.main()
