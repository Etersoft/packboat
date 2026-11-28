#!/usr/bin/env python3
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import board_store as store
from jsonstore import locked
from board_event_identity import append_once
from board_dispatcher_service import journal_json, LIMIT
import board_event_execution as execution
import board_branch_reply


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path.home() / 'tmp/claude')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.path = self.root / 'review-board.json'

    def test_large_board_answers_are_not_silently_lost(self):
        data = {'decisions': [{'id': 'answered', 'answer': 'yes', 'text': 'x' * (LIMIT + 1)}]}
        self.path.write_text(json.dumps(data))
        self.assertEqual(journal_json(self.root, self.path, {}), data)

    def test_archive_update_reopen_and_crash_overlap(self):
        data = {'tasks': [{'task': 1, 'comment': 'finished'}, {'task': 2}],
                'decisions': [{'id': 'q', 'answer': 'yes'}], 'hidden': [3]}
        self.path.write_text(json.dumps(data))
        with locked(self.path, {}) as board:
            store.write(self.path, board, {'tasks': {'1'}, 'decisions': {'q'}})
        self.assertEqual(json.loads(self.path.read_text())['tasks'], [{'task': 2}])
        self.assertEqual(store.read(self.path), data)
        with locked(self.path, {}) as board:
            board['tasks'][0]['comment'] = 'updated archive'
        self.assertEqual(store.raw(store.archive_path(self.path), {})['tasks'][0]['comment'], 'updated archive')
        with locked(self.path, {}) as board:
            board['tasks'][0]['rework'] = {'status': 'requested'}
        self.assertEqual(len(store.raw(self.path, {})['tasks']), 2)
        self.assertEqual(store.raw(store.archive_path(self.path), {})['tasks'], [])
        # Crash after archive write: a duplicate ID is read once; active is authoritative.
        store.atomic(store.archive_path(self.path), {'tasks': [{'task': 2, 'comment': 'stale'}]})
        self.assertEqual(len(store.read(self.path)['tasks']), 2)
        self.assertNotIn('comment', next(x for x in store.read(self.path)['tasks'] if x['task'] == 2))

    def test_notification_survives_restart_but_changed_request_is_new(self):
        path = self.root / 'events.jsonl'
        event = dict(kind='branch-bug-due', id=13, bug=60842, task=436744, branch='p11', package='7-zip', text='fixed', at='first')
        append_once(path, event)
        append_once(path, dict(event, at='second'))
        self.assertEqual(len(path.read_text().splitlines()), 1)
        append_once(path, dict(event, task=999))
        self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_branch_handler_requires_matching_registration(self):
        entry = dict(id=13, bug=60842, task=436744, branch='p11', package='7-zip', text='fixed', version=None, status='waiting', added='today')
        record = dict(event=dict(entry, kind='branch-bug-due'), job_id='branch-reply', sha256='a'*64)
        with patch.object(execution, 'journal_json', return_value=[entry]):
            result = board_branch_reply.contract(self.root, record, execution)
            self.assertEqual(result['authorized_actions'], ['bug-reply'])
            record['event']['text'] = 'changed'
            with self.assertRaises(ValueError):
                board_branch_reply.contract(self.root, record, execution)


if __name__ == '__main__':
    unittest.main()
