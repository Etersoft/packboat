#!/usr/bin/python3
"""A GitLab merge request on a card gets its state (merged) like a GitHub PR does."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import settings
import upstream_prs

MR = 'https://gitlab.com/graphviz/graphviz/-/merge_requests/5105'


class GitlabMr(unittest.TestCase):
    def test_merged_mr_reaches_card_and_history_once(self):
        board = {'tasks': [{'task': 1, 'packages': ['graphviz 12 -> 16'], 'history': ['graphviz'],
                            'upstream': [{'title': 'loongarch64', 'project': 'https://gitlab.com/graphviz/graphviz',
                                          'status': 'pr', 'pr': MR}]}]}
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as tmp, \
                patch.object(upstream_prs, 'HISTORY', Path(tmp)), \
                patch.object(upstream_prs, 'gitlab_mr_state', return_value='merged') as state:
            for _ in range(2):
                changes = []
                upstream_prs._reconcile(board, [], {}, changes, False)
            state.assert_called_with(MR)
            self.assertEqual(board['tasks'][0]['upstream'][0]['pr_state'], 'merged')
            self.assertEqual(changes, [])  # the second pass has nothing new
            self.assertEqual((Path(tmp) / 'graphviz.md').read_text().count('merged'), 1)

    def test_search_keeps_only_our_items(self):
        """Old GitLab (gitlab.eterfund.ru) ignores author_username: the search goes by author_id
        and drops items of other authors."""
        def item(author, iid):
            return {'author': {'username': author}, 'iid': iid, 'title': 't', 'state': 'opened',
                    'web_url': f'https://old.example/group/proj/merge_requests/{iid}',
                    'created_at': '2026-11-08T10:00:00Z', 'updated_at': '2026-11-08T10:00:00Z'}
        urls = []

        def get(url):
            urls.append(url)
            if '/users?' in url:
                return [{'id': 2, 'username': 'lav'}]
            return [item('lav', 1), item('katze', 2)] if '/merge_requests?' in url else []
        with patch.object(upstream_prs, '_gitlab_get', side_effect=get):
            found = upstream_prs._search_gitlab('old.example', 'lav')
        self.assertEqual([(i['kind'], i['number']) for i in found], [('pr', 1)])
        self.assertTrue(all('author_id=2' in u for u in urls if '/users?' not in u))

    def test_state_mapping_and_non_gitlab_urls(self):
        self.assertIsNone(upstream_prs.gitlab_mr_state('https://github.com/a/b/pull/1'))
        self.assertTrue(upstream_prs.GITLAB_MR.match('https://gitlab.gnome.org/GNOME/network-manager-sstp/-/merge_requests/59'))


if __name__ == '__main__':
    unittest.main()
