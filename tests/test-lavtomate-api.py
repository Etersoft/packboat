#!/usr/bin/python3
"""lavtomate_api: public bugs come from the anonymous REST API, lavtomate only when it cannot answer."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(BIN))
import lavtomate_api  # noqa: E402

BUG = {'id': 7, 'summary': 's', 'status': 'NEW', 'resolution': '', 'product': 'Sisyphus', 'component': 'p'}
COMMENTS = {'bugs': {'7': {'comments': [{'count': 0, 'creator': 'a@altlinux.org', 'text': 't',
                                          'creation_time': '2026-10-26T00:00:00Z'}]}}}


class Lavtomate:
    def __init__(self):
        self.calls = []

    def bug(self, instance, bug_id):
        self.calls.append(('bug', bug_id))
        return dict(BUG, summary='from lavtomate')

    def comments(self, instance, bug_id):
        self.calls.append(('comments', bug_id))
        return {'comments': [{'count': 0, 'author': 'b@altlinux.org', 'text': 'x'}]}


class Reading(unittest.TestCase):
    def setUp(self):
        self.lavtomate = Lavtomate()
        patcher = mock.patch.object(lavtomate_api, 'bugzilla', return_value=self.lavtomate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, text):
        return mock.patch.object(lavtomate_api.cache, 'eget', side_effect=lambda url, timeout: text(url))

    def test_public_bug_needs_no_lavtomate(self):
        with self.answer(lambda url: json.dumps(COMMENTS if url.endswith('/comment') else {'bugs': [BUG]})):
            self.assertEqual(lavtomate_api.bug(7)['summary'], 's')
            comments = lavtomate_api.bug_comments(7)
        self.assertEqual(comments[0]['author'], 'a@altlinux.org')
        self.assertEqual(self.lavtomate.calls, [])

    def test_security_check_page_falls_back(self):
        with self.answer(lambda url: '<html>Security check</html>'):
            self.assertEqual(lavtomate_api.bug(7)['summary'], 'from lavtomate')
            self.assertEqual(lavtomate_api.bug_comments(7)[0]['author'], 'b@altlinux.org')

    def test_private_bug_falls_back(self):
        def fail(url):
            raise RuntimeError('eget: exit 8')
        with self.answer(fail):
            lavtomate_api.bug(7)
        with self.answer(lambda url: json.dumps({'error': True, 'code': 102})):
            lavtomate_api.bug(7)
        self.assertEqual(self.lavtomate.calls, [('bug', 7), ('bug', 7)])


if __name__ == '__main__':
    unittest.main()
