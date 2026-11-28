#!/usr/bin/env python3
"""The board's own repository never becomes a package directory of a card («Diff коммита» would show it)."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import argparse
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('board_card', BIN.joinpath('board-card.py'))
card = importlib.util.module_from_spec(spec)
spec.loader.exec_module(card)


def args(**extra):
    base = dict(task=1, package=['file 5.47 -> 5.48'], dir=[], level='version', comment='c', history=None,
                replace=False, hide=False, upstream=None, screenshot_queue=None)
    return argparse.Namespace(**{**base, **extra})


class CardDirsTest(unittest.TestCase):
    def update(self, board, **extra):
        with patch.object(card, 'screenshot_warnings', return_value=[]), \
                patch('board_patch_proposals.sync_card'), patch.object(card, 'unproposed_patches'):
            card.update_card(board, args(**extra))
        return board['tasks'][0]

    def test_board_root_dropped_from_new_card(self):
        result = self.update({}, dir=['/srv/pkg/file', str(card.ROOT)])
        self.assertEqual(result['dirs'], ['/srv/pkg/file'])

    def test_board_root_dropped_from_existing_card(self):
        board = {'tasks': [dict(task=1, packages=['file 5.47 -> 5.48'], dirs=['/srv/pkg/file', str(card.ROOT)],
                                level='version', comment='c', history=['file'])]}
        self.assertEqual(self.update(board, dir=['/srv/pkg/file'])['dirs'], ['/srv/pkg/file'])


if __name__ == '__main__':
    unittest.main()
