#!/usr/bin/env python3
"""Offline dispatcher API contract; no listener, state writes or model calls."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch, mock_open

spec = importlib.util.spec_from_file_location('review_board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class DispatcherUI(unittest.TestCase):
    def test_receipts_are_classified_without_acknowledging_events(self):
        from board_event_status import counts
        statuses = ['linked'] * 43 + ['failed'] * 12 + ['blocked'] * 9
        statuses += ['queued', 'running', 'intent', 'reserved', 'done', None]
        raw = [json.dumps({'kind': 'request', 'text': str(i)}) for i in range(len(statuses))]
        receipts = [{'sha256': hashlib.sha256(line.encode()).hexdigest(), 'status': status}
                    for line, status in zip(raw, statuses) if status]
        execution = {'enabled': True, 'records': receipts}
        with patch('board_event_execution.projection', return_value=execution), \
                patch.object(Path, 'read_text', return_value='\n'.join(raw)), \
                patch.object(Path, 'write_text') as write:
            result, error = counts(Path('/unused'), 0, board.EVENTS.DONE_BY_BOARD)
        self.assertEqual(result, {'linked': 43, 'failed': 12, 'blocked': 9,
                                  'queued': 2, 'reserved': 1, 'running': 1, 'processed': 1, 'unprocessed': 1})
        self.assertIsNone(error)
        write.assert_not_called()
        fixture = SimpleNamespace(directory=Path('/unused'))
        for status, expected in result.items():
            with patch('board_event_execution.projection', return_value=execution), \
                    patch.object(Path, 'read_text', side_effect=['\n'.join(raw), '{"seen":0}']):
                data = board.Board.events_log(fixture, 500, status)
            self.assertEqual(data['counts'], result)
            self.assertEqual(data['matched_total'], expected, status)
            self.assertTrue(all(e['status'] == status for e in data['events']))

    def test_agent_identity_only_known_metadata(self):
        self.assertEqual(board.agent_identity({'executor': 'codex-cli', 'model': 'gpt-6-astra'}),
                         'Codex CLI · gpt-6-astra')
        self.assertEqual(board.agent_identity({'agent': 'Claude', 'model': 'opus'}), 'Claude · opus')
        self.assertEqual(board.agent_identity({'type': 'general-purpose'}), 'general-purpose')
        self.assertEqual(board.agent_identity({'description': 'Codex possibly'}), '')
        self.assertEqual(board.agent_identity({'model': 'known-model'}), 'known-model')

    def test_preview_only_contract_task_and_bounded(self):
        task = '<img onerror=alert(1)>\n  Проверить пакет. ' + 'x' * 400
        payload = json.dumps({'contract': {'prompt': task}, 'input_snapshots': ['PRIVATE SNAPSHOT']})
        with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'open', mock_open(read_data=payload)):
            preview = board.cli_task_preview('/unused', {'executor': 'codex-cli', 'id': 'safe-job'})
        self.assertEqual(len(preview), 320)
        self.assertTrue(preview.endswith('…'))
        self.assertNotIn('\n', preview)
        self.assertNotIn('PRIVATE SNAPSHOT', preview)
        self.assertIn('${esc(a.task_preview)}', board.PAGE)
        self.assertIn('${esc(a.agent_identity)}', board.PAGE)

    def test_preview_rejects_inactive_unsafe_and_malformed(self):
        for fields in ({'id': '../outside'}, {'id': '/outside'}, {'id': 'safe', 'done': True},
                       {'id': 'safe', 'waiting': True}, {'id': 'safe', 'executor': 'legacy'}):
            with patch.object(Path, 'open') as opened:
                self.assertEqual(board.cli_task_preview('/unused', {'executor': 'codex-cli'} | fields), '')
                opened.assert_not_called()
        for payload in ('not json', '[]', '{"contract":{"prompt":42}}', 'x' * 1048577):
            with patch.object(Path, 'is_file', return_value=True), patch.object(Path, 'open', mock_open(read_data=payload)):
                self.assertEqual(board.cli_task_preview('/unused', {'executor': 'codex-cli', 'id': 'safe'}), '')
        with patch.object(Path, 'resolve', side_effect=[Path('/safe'), Path('/outside/job.json')]), patch.object(Path, 'open') as opened:
            self.assertEqual(board.cli_task_preview('/unused', {'executor': 'codex-cli', 'id': 'safe'}), '')
            opened.assert_not_called()

    def test_internal_legacy_projection_and_duplicate_guard(self):
        row = {'id': 'event-repair-legacy'}
        board.project_internal_task(row, {'model': 'gpt-6-astra', 'packages': [],
            'prompt': 'Internal instructions\n' + json.dumps({'event': {'package': 'autogen'}})})
        self.assertEqual(row['packages'], ['autogen'])
        self.assertEqual(row['description'], 'autogen: исправление автоматизации')
        self.assertNotIn('Internal instructions', row['description'])
        self.assertIn("(a.packages||[]).length&&a.description", board.PAGE)
        self.assertIn('a.task_preview!==a.description', board.PAGE)
        self.assertIn("['codex-cli','runtime-preflight-script'].includes(a.executor)", board.PAGE)
        self.assertIn('Проверка скриптом', board.agent_identity({'executor': 'runtime-preflight-script'}))
        coding = {'id': 'runtime-preflight-20261023', 'description': 'Coding task', 'model': 'gpt-6-astra'}
        board.project_internal_task(coding, {})
        self.assertEqual(coding['description'], 'Coding task')
        self.assertNotIn('Проверка скриптом', board.agent_identity(coding))

    def request(self, path):
        handler = SimpleNamespace(path=path, board=SimpleNamespace(directory=Path('/unused/queue')),
                                  redirect_to_fqdn=lambda: False, send=Mock())
        board.Handler.do_GET(handler)
        return handler.send.call_args.args

    def test_dashboard_is_read_only_and_passes_queue(self):
        dashboard = {'status': 'stopped', 'jobs': []}
        service = SimpleNamespace(get_dashboard=Mock(return_value=dashboard))
        with patch.dict(sys.modules, board_dispatcher_service=service):
            self.assertEqual(self.request('/api/dispatcher?poll=1'), (200, dashboard))
        service.get_dashboard.assert_called_once_with(Path('/unused/queue'))

    def test_journal_paging_and_navigation(self):
        history = {'total': 101, 'has_more': True, 'jobs': []}
        service = SimpleNamespace(get_agent_history=Mock(return_value=history))
        with patch.dict(sys.modules, board_dispatcher_service=service):
            self.assertEqual(self.request('/api/agent-journal?offset=50&limit=25'), (200, history))
        service.get_agent_history.assert_called_once_with(Path('/unused/queue'), offset=50, limit=25)
        for query in ('offset=-1', 'offset=bad', 'limit=101', 'limit=0'):
            self.assertEqual(self.request('/api/agent-journal?' + query)[0], 400)
        self.assertEqual(self.request('/agents')[0], 200)
        self.assertIn('aria-current="page"', board.AGENTS_PAGE)
        self.assertNotIn('@@NAV', board.AGENTS_PAGE)
        paths = [p for p, *_ in board.NAV_TABS]
        self.assertEqual(paths[paths.index('/tests') + 1], '/agents')
        code, script, _ = self.request('/agent-journal.js')
        self.assertEqual(code, 200)
        self.assertNotIn(b'innerHTML', script)

    def test_watch_uses_lightweight_service_status(self):
        status = {'status': 'running', 'heartbeat_fresh': True}
        service = SimpleNamespace(get_service_status=Mock(return_value=status))
        gpg = {'show': True, 'text': 'Подпись не закеширована — ждёт 1 работа: sample; выполни `! rpmbs -G`'}
        with patch.object(board.EVENTS, 'summary', return_value={'pending': 56}), patch.dict(sys.modules, board_dispatcher_service=service), \
                patch.object(board.gpg_cache, 'banner', return_value=gpg) as banner:
            self.assertEqual(self.request('/api/watch'), (200, {'pending': 56, 'dispatcher': status, 'gpg': gpg}))
        banner.assert_called_once_with(Path('/unused/queue'))

    def test_signing_banner_is_one_line_of_the_main_page(self):
        self.assertIn('id="gpg-wait"', board.PAGE)
        self.assertIn("gpg.hidden=!w.gpg?.show", board.PAGE)
        self.assertIn('gpg.textContent=', board.PAGE)  # the text is not markup
        self.assertIn(':is(.queue-pause,#tmp-space,#gpg-wait){display:none}', board.PAGE)  # other views hide it

    def test_event_filter_includes_pending_before_latest_500(self):
        handled = next(iter(board.EVENTS.DONE_BY_BOARD))
        events = [{'kind': 'request', 'text': 'older pending'}] + [{'kind': handled}] * 510
        lines = '\n'.join(json.dumps(e) for e in events)
        fixture = SimpleNamespace(directory=Path('/unused'))
        with patch.object(Path, 'read_text', side_effect=[lines, '{"seen":0}']):
            data = board.Board.events_log(fixture, 500, 'pending')
        self.assertEqual(data['pending_total'], 1)
        self.assertEqual(data['matched_total'], 1)
        self.assertEqual(data['events'][0]['line'], 1)
        self.assertTrue(data['events'][0]['pending'])
        with patch.object(Path, 'read_text', side_effect=[lines, '{"seen":0}']):
            data = board.Board.events_log(fixture, 900, 'processed')
        self.assertEqual(len(data['events']), 500)
        self.assertEqual(data['matched_total'], 510)
        self.assertFalse(any(e['pending'] for e in data['events']))

    def test_errors_do_not_disclose_inputs(self):
        service = SimpleNamespace(get_dashboard=Mock(side_effect=ValueError('SECRET PROMPT')))
        with patch.dict(sys.modules, board_dispatcher_service=service):
            code, response = self.request('/api/dispatcher')
        self.assertEqual(code, 503)
        self.assertEqual(response['status'], 'error')
        self.assertNotIn('SECRET', str(response))

    def test_event_preview_projection_is_read_only(self):
        row = {'line': 1, 'job_id': 'event-preview-1-test', 'action': 'wait',
               'reason': 'Verify current state', 'usage': {'input_tokens': 17}}
        preview = SimpleNamespace(get_previews=Mock(return_value={
            'enabled': True, 'error': 'Preview evidence unreadable', 'records': [row]}))
        fixture = SimpleNamespace(directory=Path('/unused'))
        with patch.dict(sys.modules, board_event_preview=preview), patch.object(
                Path, 'read_text', side_effect=['{"kind":"request"}\n', '{"seen":0}']):
            data = board.Board.events_log(fixture, 500, 'pending')
        self.assertEqual(data['events'][0]['preview'], row)
        self.assertTrue(data['events'][0]['pending'])
        self.assertIn('preview_error', data)
        self.assertIn('j.preview_error', board.EVENTS_PAGE)
        self.assertIn('esc(p.reason', board.EVENTS_PAGE)
        self.assertIn('role="status"', board.EVENTS_PAGE)
        preview_script = board.EVENTS_PAGE.split('function preview(p)', 1)[1].split('function render()', 1)[0]
        self.assertNotIn('fetch(', preview_script)
        self.assertNotIn('<button', preview_script)

    def test_script_and_main_page_only(self):
        code, source, kind = self.request('/dispatcher-ui.js')
        self.assertEqual(code, 200)
        self.assertIn('javascript', kind)
        self.assertNotIn(b'innerHTML', source)
        self.assertIn('id="dispatcher"', board.PAGE)
        self.assertIn('src="/dispatcher-ui.js"', board.PAGE)
        for page in (board.REVIEW_PAGE, board.TASKS_PAGE, board.UPDATES_PAGE, board.BUGS_PAGE):
            self.assertNotIn('id="dispatcher"', page)
            self.assertNotIn('/dispatcher-ui.js', page)


if __name__ == '__main__':
    unittest.main()
