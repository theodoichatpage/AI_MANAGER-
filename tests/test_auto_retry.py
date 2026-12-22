"""A run that failed for a passing reason goes back in the queue by itself, twice at most; unknown outcomes never."""
import datetime, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from automation_agent import manager_service as ms


def iso(ts): return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


class Queue:
    def __init__(self, status='failed', updated=0.0):
        self.p = {'id': 'p', 'status': status, 'execution_mode': 'automation', 'automation_task_id': 't', 'updated_at': iso(updated)}
        self.retried = 0
    def list(self): return [self.p]
    def retry_errors(self, pid): self.retried += 1; self.p['status'] = 'waiting'


class AutoRetryTest(unittest.TestCase):
    def service(self, queue, task_status):
        with tempfile.TemporaryDirectory() as td, patch.object(ms, 'AgentClient'):
            s = ms.AutomationService(Path(td), lambda: queue)
        s.snapshot = lambda: {'tasks': [{'id': 't', 'status': task_status}]}
        s.calls = []; s.retry_projects = lambda pid: s.calls.append(pid); s.review_resolvable = lambda task: True
        s.save_auto_retries = lambda: None
        return s

    def test_a_timeout_is_retried_after_the_wait_and_only_twice(self):
        q = Queue(updated=1000); s = self.service(q, 'timeout')
        self.assertEqual(s.auto_retry(now=1000 + ms.AUTO_RETRY_AFTER - 1), [], 'not before the wait')
        for n in (1, 2, 3):
            q.p['status'] = 'failed'; s.auto_retry(now=1000 + ms.AUTO_RETRY_AFTER + n)
        self.assertEqual((s.calls, q.retried), (['p', 'p'], 2), 'two automatic tries, then the user decides')

    def test_unknown_outcome_and_other_states_are_left_alone(self):
        for task_status in ('needs_review', 'stopped', 'completed'):
            q = Queue(updated=0); s = self.service(q, task_status)
            self.assertEqual(s.auto_retry(now=10_000), [], task_status)
        for status in ('stopped', 'paused', 'completed', 'waiting'):
            q = Queue(status=status, updated=0); s = self.service(q, 'failed')
            self.assertEqual(s.auto_retry(now=10_000), [], status)

    def test_a_new_workflow_gets_its_own_tries(self):
        q = Queue(updated=0); s = self.service(q, 'failed')
        s.auto_retries[('p', 't')] = ms.AUTO_RETRY_MAX
        self.assertEqual(s.auto_retry(now=10_000), [])
        q.p['automation_task_id'] = 't2'; s.snapshot = lambda: {'tasks': [{'id': 't2', 'status': 'failed'}]}
        self.assertEqual(s.auto_retry(now=10_000), ['p'])

    def test_a_command_with_unknown_outcome_blocks_the_automatic_retry(self):
        q = Queue(updated=0); s = self.service(q, 'timeout'); s.review_resolvable = lambda task: False
        self.assertEqual(s.auto_retry(now=10_000), []); self.assertEqual(q.retried, 0)

    def test_tries_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as td, patch.object(ms, 'AgentClient'):
            a = ms.AutomationService(Path(td), lambda: None); a.auto_retries[('p', 't')] = 2; a.save_auto_retries()
            b = ms.AutomationService(Path(td), lambda: None)
        self.assertEqual(b.auto_retries, {('p', 't'): 2})


if __name__ == '__main__':
    unittest.main()
