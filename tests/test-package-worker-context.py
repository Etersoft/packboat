#!/usr/bin/env python3
"""Offline checks of card-only package context and bounded evidence search."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import package_worker_context as context
import settings

spec = importlib.util.spec_from_file_location('evidence', BIN.joinpath('worker-evidence.py'))
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


class ContextTest(unittest.TestCase):
    def test_exact_record_reader_preserves_long_archived_answer(self):
        spec = importlib.util.spec_from_file_location('board_context', BIN.joinpath('board-context.py'))
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        self.write('review-board.json', {'decisions': [{'id': 'other', 'answer_text': 'unrelated'}]})
        answer = {'id': 'selected', 'answer_text': 'x' * 40000 + ' complete answer'}
        self.write('review-board.archive.json', {'decisions': [answer]})
        self.assertEqual(reader.select(self.root, 'decision', 'selected'), answer)
        with self.assertRaises(ValueError):
            reader.select(self.root, 'decision', 'missing')

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value) + '\n')
        return path

    def test_card_scope_and_no_transcripts(self):
        self.write('review-board.json', {'tasks': [
            {'packages': ['prelink 0.4'], 'text': 'operator request', 'comment': 'operator clarification'},
            {'packages': ['other 1.0'], 'text': 'unrelated'}],
            'decisions': [{'id': 'one', 'packages': ['prelink'], 'answer_text': 'comment'}]})
        self.write('evidence/cli-jobs/job/events.jsonl', {'secret': 'transcript'})
        result = context.snapshot(self.root, ['prelink'])
        self.assertEqual(len(result['cards']), 1)
        self.assertEqual(result['cards'][0]['comment'], 'operator clarification')
        self.assertEqual(result['decisions'][0]['answer_text'], 'comment')
        self.assertNotIn('transcript', json.dumps(result))
        self.assertIn('DO NOT read', context.POLICY)

    def test_removal_conflict_and_closed_bug(self):
        data = {'bugs': {'prelink': {'bugs': [
            {'id': 1, 'status': 'NEW', 'summary': 'Удалить prelink из Sisyphus и P11'},
            {'id': 2, 'status': 'CLOSED', 'summary': 'Remove prelink'},
            {'id': 3, 'status': 'NEW', 'summary': 'Remove prelink-patches'},
            {'id': 4, 'status': 'NEW', 'summary': 'Remove obsolete patches in prelink'}]}}}
        self.assertEqual([r[1] for r in context.removal_conflicts(data)], [1])

    def test_build_conflict_asks_once_and_honors_explicit_answer(self):
        self.write('evidence/bugs/prelink.json', {'bugs': [
            {'id': 56280, 'status': 'NEW', 'summary': 'Удалить prelink из Sisyphus и P11'}]})
        job = {'id': 'test', 'packages': ['prelink'], 'authorized_actions': ['package-build']}
        with patch.object(context.subprocess, 'run') as run:
            _, outcome = context.prepare(self.root, job)
            self.assertEqual(outcome['status'], 'needs-input')
            command = run.call_args.args[0]
            self.assertIn('--if-absent', command)
            ident = command[command.index('--id') + 1]
        self.write('review-board.json', {'decisions': [{'id': ident, 'packages': ['prelink'],
            'answer': 'Продолжить сборочную работу несмотря на багу об удалении', 'answer_text': ''}]})
        with patch.object(context.subprocess, 'run') as run:
            self.assertIsNone(context.prepare(self.root, job)[1])
            run.assert_not_called()

    def test_revise_answer_lets_the_worker_start_with_the_removal_context(self):
        self.write('evidence/bugs/prelink.json', {'bugs': [
            {'id': 56280, 'status': 'NEW', 'summary': 'Удалить prelink из Sisyphus и P11'}]})
        job = {'id': 'test', 'packages': ['prelink'], 'authorized_actions': ['package-build']}
        with patch.object(context.subprocess, 'run') as run:
            context.prepare(self.root, job)
            command = run.call_args.args[0]
            ident = command[command.index('--id') + 1]
        self.write('review-board.json', {'decisions': [{'id': ident, 'packages': ['prelink'],
            'answer': 'Пересмотреть задание с учётом удаления пакета', 'answer_text': ''}]})
        with patch.object(context.subprocess, 'run') as run:
            data, outcome = context.prepare(self.root, job)
            run.assert_not_called()
        self.assertIsNone(outcome)
        self.assertEqual(data['removal_scope']['answer'], 'Пересмотреть задание с учётом удаления пакета')

    def test_investigation_does_not_require_build_decision(self):
        self.write('evidence/bugs/prelink.json', {'bugs': [
            {'id': 1, 'summary': 'Удалить prelink'}]})
        with patch.object(context.subprocess, 'run') as run:
            self.assertIsNone(context.prepare(self.root, {'id': 'check', 'packages': ['prelink']})[1])
            run.assert_not_called()

    def test_search_excludes_journals_and_symlinks(self):
        journal = self.write('cli-jobs/job/events.jsonl', {'needle': 'secret'})
        self.write('build.log', {'needle': 'allowed'})
        link = self.root / 'alias'
        link.symlink_to(journal)
        output, code = evidence.search('needle', [str(self.root)])
        self.assertEqual(code, 0)
        self.assertIn(b'allowed', output)
        self.assertNotIn(b'secret', output)
        for path in (journal, link):
            with self.assertRaises(ValueError):
                evidence.search('needle', [str(path)])

    def test_search_caps_total_bytes(self):
        for number in range(20):
            (self.root / f'{number}.log').write_text(('needle ' + 'x' * 400 + '\n') * 40)
        output, code = evidence.search('needle', [str(self.root)])
        self.assertEqual(code, 0)
        self.assertLessEqual(len(output), 8192)
        self.assertIn(b'Output limited', output)

    def test_context_never_silently_truncates_decisions(self):
        self.write('review-board.json', {'decisions': [
            {'id': 'huge', 'packages': ['prelink'], 'answer_text': 'x' * (context.CONTEXT_LIMIT + 1)}]})
        with self.assertRaisesRegex(ValueError, '128 KiB'):
            context.snapshot(self.root, ['prelink'])

    def test_long_card_comments_are_shortened_not_the_job(self):
        self.write('review-board.json', {'tasks': [
            {'task': n, 'packages': ['roundcube 1 -> 2'], 'comment': 'y' * 40000} for n in range(4)]})
        cards = context.snapshot(self.root, ['roundcube'])['cards']
        self.assertEqual(len(cards), 4)
        self.assertTrue(all(len(c['comment']) < 2200 and 'сокращено' in c['comment'] for c in cards))


if __name__ == '__main__':
    unittest.main()
