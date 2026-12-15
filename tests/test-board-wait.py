#!/usr/bin/env python3
"""Offline regression tests for board waiting and bounded queue dispatch."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


def module(name):
    spec = importlib.util.spec_from_file_location(name, BIN.joinpath(name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


watch = module('board-events')
agents = module('board-agents')


class BoardWaitTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        agents.board_queue.transfer(self.directory, 'agent')
        self.clock = 1_800_000_000
        for target, name, replacement in (
                (watch.lavtomate_agent, 'call', lambda *args: {}),
                (watch, 'agents_module', lambda: agents),
                (watch, 'failed_tasks', lambda: []),
                (watch.time, 'time', lambda: self.clock),
                (watch, 'now', lambda: datetime.fromtimestamp(self.clock, timezone.utc).isoformat()),
                (agents, 'busy_host', lambda: ''),
                (agents, 'limit', lambda: 8),
                (agents, 'stale', lambda directory: [])):
            patcher = patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        import board_ledger
        with board_ledger.ledger(self.directory) as tx:
            board_ledger.enqueue(tx, {'id': 'review', 'kind': 'review'})
            board_ledger.enqueue(tx, {'id': 'build', 'kind': 'update'})

    def write(self, name, data):
        (self.directory / name).write_text(json.dumps(data) + '\n')

    def wake(self, **kwargs):
        return watch.agent_wakeups(self.directory, **kwargs)

    def test_codex_uses_current_thread_and_does_not_inherit_mail_count(self):
        registry = watch.lavtomate_agent
        watch.update(self.directory, lavtomate_address='old', lavtomate_unread_told=1)
        with patch.dict(registry.os.environ, CODEX_THREAD_ID='current'), \
                patch.object(registry, 'identity', side_effect=AssertionError), \
                patch.object(registry, 'call', side_effect=[
                    {'name': 'current-agent'}, {'agents': [{'name': 'current-agent', 'unread': 1}]}] * 2) as call:
            self.assertIn('current-agent', watch.lavtomate_beat(self.directory, 'Codex · model'))
            self.assertFalse(watch.lavtomate_beat(self.directory, 'Codex'))
            for registration in call.call_args_list[::2]:
                data = registration.args[1]
                self.assertEqual((data['client'], data['client_session_id']), ('codex', 'current'))

    def test_missing_codex_thread_never_refreshes_claude(self):
        registry = watch.lavtomate_agent
        with patch.dict(registry.os.environ, CODEX_THREAD_ID=''), patch.object(registry, 'call') as call:
            self.assertIsNone(registry.heartbeat('Codex'))
            call.assert_not_called()

    def test_claude_keeps_hook_identity(self):
        registry = watch.lavtomate_agent
        with patch.object(registry, 'identity', return_value={'session': 'original', 'name': 'hook'}), \
                patch.object(registry, 'call', return_value={}) as call:
            self.assertEqual(registry.heartbeat('Claude'), ('hook', 0))
            self.assertEqual(call.call_args_list[0].args[1]['client'], 'claude')

    def test_dispatcher_ownership_suppresses_manual_slot_prompt(self):
        agents.board_queue.transfer(self.directory, 'dispatcher')
        self.assertFalse(self.wake(queue_slots=4))

    def test_zero_capacity_keeps_queue_and_urgent_notifications(self):
        import board_ledger
        queued = board_ledger.queue_rows(self.directory)
        stale = [{'id': 'worker', 'last_activity': 'yesterday', 'minutes': 100, 'description': 'build'}]
        failed = [{'id': 123, 'try': 1, 'iter': 1, 'repo': 'sisyphus'}]
        with patch.object(agents, 'stale', return_value=stale), patch.object(watch, 'failed_tasks', return_value=failed):
            lines = self.wake(queue_slots=0, slot_backoff=True)
        self.assertEqual([line.split(':')[0] for line in lines], ['failed', 'stale'])
        self.assertEqual(board_ledger.queue_rows(self.directory), queued)
        self.assertTrue(self.wake(queue_slots=1)[0].startswith('slot:'))

    def test_backoff_survives_restart_resets_on_change_and_is_bounded(self):
        self.assertTrue(self.wake(slot_backoff=True))
        for interval in (600, 1200, 2400, 3600, 3600):
            self.clock += interval - 1
            self.assertFalse(self.wake(slot_backoff=True))
            self.clock += 1
            self.assertTrue(self.wake(slot_backoff=True))
        from ledger_fixture import seed
        seed(self.directory, [{'id': 'finished', 'done': '2026-10-26T00:00:00+00:00'}])
        self.assertTrue(self.wake(slot_backoff=True))
        self.clock += 600
        self.assertTrue(self.wake(slot_backoff=True))

    def test_default_reminders_remain_every_ten_minutes(self):
        for _ in range(4):
            self.assertTrue(self.wake())
            self.clock += 599
            self.assertFalse(self.wake())
            self.clock += 1

    def test_wait_keeps_polling_and_unacknowledged_user_event_is_replayed(self):
        output = io.StringIO()

        def event_arrives(_seconds):
            self.write('review-events.jsonl', {'kind': 'decision-answer', 'text': 'new task'})

        with patch.object(watch.time, 'sleep', side_effect=event_arrives) as sleep, contextlib.redirect_stdout(output):
            watch.wait(self.directory, 0, queue_slots=0, slot_backoff=True)
            watch.wait(self.directory, 0, queue_slots=0, slot_backoff=True)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(output.getvalue().count('new task'), 2)
        self.assertNotIn('slot:', output.getvalue())
        self.assertEqual(watch.state(self.directory)['slot_delay'], 600)

    def test_arriving_event_is_not_in_acknowledgement_of_previous_snapshot(self):
        self.write('review-events.jsonl', {'kind': 'order', 'text': 'first'})
        original = watch.events

        def append_after_read(directory, start):
            result = original(directory, start)
            with (directory / 'review-events.jsonl').open('a') as stream:
                stream.write(json.dumps({'kind': 'order', 'text': 'second'}) + '\n')
            return result

        output = io.StringIO()
        with patch.object(watch, 'events', side_effect=append_after_read), contextlib.redirect_stdout(output):
            watch.wait(self.directory, 0)
        self.assertIn('seen 1`', output.getvalue())
        watch.update(self.directory, seen=1)
        self.assertEqual(original(self.directory, 1)[0][1]['text'], 'second')

    def test_an_old_repair_line_does_not_move_the_acknowledgement_back(self):
        output = io.StringIO()
        old = (3, {'kind': 'ftbfs-fix', 'execution': {'state': 'repair'}})
        with patch.object(watch, 'events', return_value=[(12, {'kind': 'order'}), old]), \
                contextlib.redirect_stdout(output):
            watch.wait(self.directory, 10)
        self.assertIn('seen 12`', output.getvalue())

    def test_max_start_counts_review_and_build_and_preserves_waiting_jobs(self):
        self.assertEqual(agents.take(self.directory, max_start=0), [])
        first = agents.take(self.directory, max_start=1)
        self.assertEqual([job['id'] for job in first], ['review'])
        import board_ledger
        self.assertEqual([job['id'] for job in board_ledger.queue_rows(self.directory)], ['build'])
        self.assertEqual([job['id'] for job in agents.take(self.directory, max_start=1)], ['build'])

    def test_session_capacity_does_not_override_busy_host(self):
        with patch.object(agents, 'busy_host', return_value='busy'), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual([job['id'] for job in agents.take(self.directory, max_start=2)], ['review'])


if __name__ == '__main__':
    unittest.main()
