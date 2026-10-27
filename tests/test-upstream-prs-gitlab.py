#!/usr/bin/python3
"""A GitLab merge request on a card gets its state (merged) like a GitHub PR does."""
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

    def test_state_mapping_and_non_gitlab_urls(self):
        self.assertIsNone(upstream_prs.gitlab_mr_state('https://github.com/a/b/pull/1'))
        self.assertTrue(upstream_prs.GITLAB_MR.match('https://gitlab.gnome.org/GNOME/network-manager-sstp/-/merge_requests/59'))


if __name__ == '__main__':
    unittest.main()
