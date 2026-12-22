#!/usr/bin/env python3
"""Offline checks for investigation scope, order admission and reclassification."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import board_event_execution as execution
import board_ledger
from board_event_resolution import resolve, settle

board = execution.module('check_order_board', 'review-board.py')
record_cli = execution.module('check_order_record', 'board-record.py')


class CheckOrders(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.orders = self.root / 'orders.json'
        self.events = self.root / 'review-events.jsonl'
        self.orders.write_text('[]\n')
        self.events.write_text('')
        (self.root / 'review-board.json').write_text('{"tasks": []}\n')
        self.instance = board.Board(self.root)
        self.instance.ORDERS = self.orders
        for target, name, value in ((board, 'HISTORY', self.root),
                                    (execution.settings, 'orders_file', lambda: self.orders),
                                    (execution.settings, 'history_dir', lambda: self.root),
                                    (execution.settings, 'package_dir', lambda name: None)):
            mock = patch.object(target, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def add(self, kind='check-order', text='Does this require libsigsegv?'):
        with patch.object(board.package_busy, 'busy', return_value={}), patch.object(board.package_busy, 'foreign', return_value={}), \
                patch.object(self.instance, 'gita_ls', return_value=([], None)):
            return self.instance.add_order('sample', text, 'operator', 'api', kind=kind)

    def resolve(self, *rows, new=()):
        """One resolution pass over event ROWS (NEW rows are settled first, as a scan does)."""
        with board_ledger.ledger(self.root) as tx:
            for row in rows:
                tx.put_event(row)
            ctx = execution.Context(self.root, tx, None, True)
            for row in new:
                settle(ctx, row)
                board_ledger.save_event(tx, row)
            resolve(ctx)
        for action in ctx.after:
            action()
        with board_ledger.snapshot(self.root) as view:
            return {r['line']: r for r in view.events()}

    def event(self, line, event, state='waiting-human'):
        return board_ledger.new_event(execution.digest(json.dumps(event)) if line > 1 else 'a' * 64,
                                      line=line, event=event, state=state, kind=event.get('kind'))

    def contract(self, event):
        return execution.make_contract(self.root, dict(event=event, sha256='a'*64, line=1, job_id='test-check'))

    def test_investigation_without_checkout_has_no_build_authority(self):
        with patch.object(board.package_busy, 'busy', side_effect=AssertionError('build gate')):
            code, order = self.instance.add_order('sample', 'Question', 'operator', 'api', kind='check-order')
        self.assertEqual(code, 200)
        event = json.loads(self.events.read_text())
        spec = self.contract(event)
        self.assertEqual(order['status'], 'requested')
        self.assertEqual(spec['authorized_actions'], [])
        self.assertEqual(Path(spec['role_file']).name, 'check.md')
        self.assertEqual(spec['cwd'], str(execution.REPO))
        self.assertEqual(self.instance.order_to_plan(order['id'], 'operator')[0], 409)

    def test_invalid_kind_or_empty_question_cannot_create_work(self):
        self.assertEqual(self.add(kind='publish')[0], 400)
        self.assertEqual(self.add(text=' ')[0], 400)
        self.assertEqual(self.events.read_text(), '')

    def test_default_order_remains_build(self):
        code, order = self.add(kind='build-order', text='')
        self.assertEqual(code, 200)
        self.assertEqual(order['kind'], 'build-order')
        self.assertEqual(json.loads(self.events.read_text())['kind'], 'build-order')

    def test_reclassification_is_idempotent_and_rejects_old_build_event(self):
        _, order = self.add(kind='build-order')
        old = json.loads(self.events.read_text())
        args = ['board-record.py', '--queue', str(self.root), 'order-check', str(order['id']), '--note', 'Research only']
        with patch('sys.argv', args):
            record_cli.main()
            record_cli.main()
        events = [json.loads(x) for x in self.events.read_text().splitlines()]
        self.assertEqual(len(events), 2)
        with self.assertRaisesRegex(ValueError, 'superseded'):
            self.contract(old)
        self.assertEqual(self.contract(events[-1])['authorized_actions'], [])
        rows = self.resolve(self.event(1, old))
        self.assertEqual(rows[1]['state'], 'done')
        self.assertIn('superseded', rows[1]['reason'])

    def test_new_package_order_discovers_instead_of_cloning(self):
        """A build order for a package that is not in ALT starts in PACKAGE_ROOT with package discovery:
        without it the checkout tried rpmgp -g and failed «No established package source» (dmarc-srg #157)."""
        _, order = self.add(kind='build-order', text='new package from https://example.org/sample')
        spec = self.contract(json.loads(self.events.read_text()))
        self.assertEqual(Path(spec['role_file']).name, 'build.md')
        self.assertEqual(spec['package_setup'], 'discover')
        self.assertEqual(spec['cwd'], str(execution.settings.path('PACKAGE_ROOT').resolve()))
        with patch.object(execution.settings, 'package_dir', lambda name: self.root):
            self.assertNotIn('package_setup', self.contract(json.loads(self.events.read_text())))

    def test_order_waiting_for_an_answer_stays_actionable(self):
        """The worker's question marks the order needs-user; the answer must resume it, not settle it."""
        _, order = self.add(kind='build-order', text='')
        event = json.loads(self.events.read_text())
        order.update(status='needs-user', note='Question on the board')
        self.orders.write_text(json.dumps([order]))
        with patch.object(execution.settings, 'package_dir', lambda name: self.root):
            self.assertEqual(self.contract(event)['packages'], ['sample'])

    def test_order_waiting_for_the_signature_resumes_after_it(self):
        """A worker stopped on GPG marks the order «waiting»: the resume after the signature still runs it
        (zope.testrunner #240 was settled as «superseded» and vanished from the board)."""
        _, order = self.add(kind='build-order', text='')
        event = json.loads(self.events.read_text())
        order.update(status='waiting', note='rpmbs -B -u stopped on signing')
        self.orders.write_text(json.dumps([order]))
        with patch.object(execution.settings, 'package_dir', lambda name: self.root):
            with self.assertRaisesRegex(ValueError, 'no longer actionable'):
                self.contract(event)
            spec = execution.make_contract(self.root, dict(event=event, sha256='a'*64, line=1, job_id='test-check',
                                                           gpg_resume=True))
            self.assertEqual(spec['packages'], ['sample'])

    def test_retry_after_a_signature_resume_accepts_the_waiting_order(self):
        _, order = self.add(kind='build-order', text='')
        event = json.loads(self.events.read_text())
        row = self.event(1, event, 'repair')
        row.update(gpg_resume=True, jobs=['event-resume-x-2'])
        self.resolve(row)
        order['status'] = 'waiting'
        self.orders.write_text(json.dumps([order]))
        with patch.object(execution.settings, 'package_dir', lambda name: self.root):
            self.assertEqual(execution.retry(self.root, 1, note='signed')['line'], 1)

    def test_retry_of_an_order_no_longer_actionable_is_refused(self):
        """A retry must not let the resolver settle the event silently (the order shows «working» with nobody on it)."""
        _, order = self.add(kind='build-order', text='')
        event = json.loads(self.events.read_text())
        self.resolve(self.event(1, event, 'waiting-human'))
        order['status'] = 'sent'
        self.orders.write_text(json.dumps([order]))
        with self.assertRaisesRegex(ValueError, 'fix the request first'):
            execution.retry(self.root, 1, note='answer')
        order['status'] = 'working'
        self.orders.write_text(json.dumps([order]))
        with patch.object(execution.settings, 'package_dir', lambda name: self.root):
            self.assertEqual(execution.retry(self.root, 1, note='answer')['line'], 1)

    def test_order_nobody_works_on_is_reported_once(self):
        _, order = self.add(kind='build-order', text='')
        order['at'] = '2026-01-01T00:00:00+00:00'
        self.orders.write_text(json.dumps([order]))
        self.events.write_text('')
        self.assertEqual(self.instance.orphaned_orders(), [order['id']])
        self.assertEqual(json.loads(self.events.read_text())['kind'], 'order-orphaned')
        self.assertEqual(self.instance.orphaned_orders(), [])

    def test_order_of_a_group_member_is_covered_by_the_group_job(self):
        _, order = self.add(kind='build-order', text='')
        order['at'] = '2026-01-01T00:00:00+00:00'
        self.orders.write_text(json.dumps([order]))
        self.events.write_text('')
        from ledger_fixture import seed
        seed(self.root, queue=[{'id': 'group-job', 'packages': ['leader']}])
        import package_groups
        with patch.object(package_groups, 'partners', lambda name, required=True: {'leader'}):
            self.assertEqual(self.instance.orphaned_orders(), [])

    def test_active_reservation_prevents_reclassification(self):
        _, order = self.add(kind='build-order')
        from ledger_fixture import seed
        seed(self.root, queue=[{'id': 'active', 'packages': ['sample']}])
        with patch('sys.argv', ['board-record.py', '--queue', str(self.root), 'order-check', str(order['id']), '--note', 'Research']), self.assertRaises(SystemExit):
            record_cli.main()
        self.assertEqual(json.loads(self.orders.read_text())[0]['kind'], 'build-order')

    def test_completed_answer_reconciles_only_matching_request(self):
        _, order = self.add()
        event = json.loads(self.events.read_text())
        order.update(status='done', note='Answer with evidence')
        self.orders.write_text(json.dumps([order]))
        rows = self.resolve(self.event(1, event), self.event(2, dict(event, text='different question')))
        self.assertEqual(rows[1]['state'], 'done')
        self.assertEqual(rows[2]['state'], 'waiting-human')

    def test_completed_research_is_delivered_once_and_preserves_approval(self):
        _, order = self.add()
        event = json.loads(self.events.read_text())
        order.update(status='done', note='Answer with evidence and limitations')
        self.orders.write_text(json.dumps([order]))
        done = self.event(1, event, 'done')
        done['jobs'] = ['check']
        run = lambda *new: self.resolve(done, new=new)  # noqa: E731
        run()
        path = self.root / 'review-board.json'
        board_state = json.loads(path.read_text())
        question = board_state['decisions'][0]
        self.assertIn(order['note'], question['text'])
        self.assertEqual(question['packages'], ['sample'])
        self.assertEqual(question['source_job'], 'check')
        question['answer'] = 'Утвердить результат'
        path.write_text(json.dumps(board_state))
        run()
        self.assertEqual(json.loads(path.read_text())['decisions'], [question])
        reply = self.event(2, {'kind': 'decision', 'id': question['id'], 'answer': question['answer'], 'text': ''}, 'open')
        self.assertEqual(run(reply)[2]['state'], 'done')
        with board_ledger.snapshot(self.root) as view:
            self.assertEqual(board_ledger.queued(view), [])


if __name__ == '__main__':
    unittest.main()
