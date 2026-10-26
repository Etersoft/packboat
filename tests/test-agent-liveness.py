#!/usr/bin/env python3
"""Offline regressions for orphaned agent registrations and unrelated file activity."""
import settings
import importlib.util
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


agents = module('board-agents')
stuck = module('stuck-check')
watch = module('board-events')


class AgentLivenessTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.history = self.directory / 'history'
        self.checkout = self.directory / 'pkg'
        self.history.mkdir()
        (self.checkout / '.git/logs').mkdir(parents=True)
        (self.checkout / '.git/refs/tags').mkdir(parents=True)
        (self.directory / 'evidence/docker-tests').mkdir(parents=True)
        self.old = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        self.row = dict(id='worker', description='package work', packages=['pkg'], started=self.old)
        for target, name, value in (
                (agents.settings, 'history_dir', lambda: self.history),
                (agents.settings, 'package_dir', lambda name: self.checkout),
                (agents, 'stale_minutes', lambda: 90),
                (stuck, 'agents_module', lambda: agents),
                (stuck, 'collect', lambda directory: []),
                (watch, 'agents_module', lambda: agents),
                (watch, 'failed_tasks', lambda: []),
                (agents, 'busy_host', lambda: ''),
                (agents, 'limit', lambda: 4)):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.save()

    def save(self, rows=None):
        """The registrations as the ledger holds them (it publishes agents.json for the readers)."""
        import board_ledger
        for name in ('jobs.json', 'agents.json', 'agent-queue.json'):
            (self.directory / name).unlink(missing_ok=True)
        with board_ledger.ledger(self.directory) as tx:
            for row in [self.row] if rows is None else rows:
                job = {k: v for k, v in row.items() if k not in ('started', 'done')}
                job.update(executor='claude-session', state='done' if row.get('done') else 'running',
                           started_at=row.get('started'), packages=row.get('packages', []))
                if row.get('done'):
                    job['finished_at'] = row['done']
                tx.put_job(job)

    def touch_work(self):
        for path in (self.history / 'pkg.md', self.checkout / '.git/index',
                     self.checkout / '.git/logs/HEAD', self.directory / 'evidence/docker-tests/pkg.json',
                     self.directory / 'evidence/docker-tests/pkg.log'):
            path.write_text('recent shared activity\n')

    def test_shared_work_cannot_refresh_confirmation_or_report_identity(self):
        self.touch_work()
        row = agents.stale(self.directory, report=True)[0]
        self.assertEqual(row['reason'], 'executor-unconfirmed')
        self.assertGreater(row['work_last_activity'], row['last_activity'])
        self.touch_work()
        agents.stale(self.directory, report=True)
        events = (self.directory / 'review-events.jsonl').read_text().splitlines()
        self.assertEqual(len(events), 1)
        self.assertFalse(json.loads((self.directory / 'agents.json').read_text())[0].get('done'))

    def test_start_or_note_is_a_grace_period_and_done_is_excluded(self):
        fresh = datetime.now(timezone.utc).isoformat()
        self.save([dict(self.row, noted=fresh), dict(self.row, id='new', started=fresh),
                   dict(self.row, id='done', done=fresh)])
        self.assertEqual(agents.stale(self.directory), [])

    def test_read_only_check_does_not_touch_registration_or_markers(self):
        self.row['stale'] = {'since': 'previous', 'reported': 'previous'}
        self.save()
        paths = [self.directory / 'agents.json', self.directory / 'jobs.json']
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        self.assertEqual(len(agents.stale(self.directory)), 1)
        self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in paths], before)

    def test_missing_and_malformed_timestamps_still_require_confirmation(self):
        self.save([dict(id='missing'), dict(id='broken', started='invalid', noted=None)])
        self.assertEqual({r['id'] for r in agents.stale(self.directory)}, {'missing', 'broken'})

    def test_stuck_includes_registration_despite_recent_work(self):
        self.touch_work()
        rows = stuck.stuck(self.directory, hours=3)
        self.assertEqual([(r['kind'], r['job']) for r in rows], [('agent', 'worker')])

    def test_agent_threshold_is_independent_of_stuck_hours_and_packages(self):
        self.row['started'] = (datetime.now(timezone.utc) - timedelta(minutes=100)).isoformat()
        self.row['packages'] = []
        self.save()
        self.assertEqual([r['kind'] for r in stuck.stuck(self.directory, hours=3)], ['agent'])

    def test_report_clears_marker_after_confirmation_then_reports_new_silence(self):
        agents.stale(self.directory, report=True)
        self.row = json.loads((self.directory / 'agents.json').read_text())[0]
        self.row['noted'] = datetime.now(timezone.utc).isoformat()
        self.save()
        self.assertEqual(agents.stale(self.directory, report=True), [])
        self.assertNotIn('stale', json.loads((self.directory / 'agents.json').read_text())[0])
        self.row['noted'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.save()
        agents.stale(self.directory, report=True)
        self.assertEqual(len((self.directory / 'review-events.jsonl').read_text().splitlines()), 2)

    def test_old_registration_does_not_suppress_stuck_package_work(self):
        item = dict(kind='bug-fix', title='fix', packages=['pkg'], since=self.old, key='bug:1')
        with patch.object(stuck, 'collect', return_value=[item]):
            self.assertEqual({r['kind'] for r in stuck.stuck(self.directory, 3)}, {'agent', 'bug-fix'})
            self.row['noted'] = datetime.now(timezone.utc).isoformat()
            self.save()
            self.assertEqual(stuck.stuck(self.directory, 3), [])

    def test_waiter_warns_once_despite_mtimes_then_again_after_new_confirmation(self):
        self.touch_work()
        self.assertTrue(watch.agent_wakeups(self.directory, queue_slots=0)[0].startswith('stale:'))
        self.touch_work()
        self.assertEqual(watch.agent_wakeups(self.directory, queue_slots=0), [])
        self.row['noted'] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.save()
        self.assertTrue(watch.agent_wakeups(self.directory, queue_slots=0)[0].startswith('stale:'))


if __name__ == '__main__':
    unittest.main()
