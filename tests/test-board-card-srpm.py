#!/usr/bin/env python3
"""A card made before an srpm subtask is built names the package from the src.rpm file
(perl-libnet branch tasks got cards without packages: no docker test, Commit not blocked)."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

import altrepo_sync
import girar_tasks

spec = importlib.util.spec_from_file_location('board_card', BIN.joinpath('board-card.py'))
card = importlib.util.module_from_spec(spec)
spec.loader.exec_module(card)


class SrpmCardTest(unittest.TestCase):
    def test_unbuilt_srpm_subtask(self):
        task = {'repo': 'p11', 'message': 'security fixes',
                'subtasks': {'100': {'type': 'srpm', 'srpm': 'perl-libnet-3.16-alt1.src.rpm', 'pkgname': None,
                                     'dir': None, 'tag_name': None}}}
        current = {'perl-libnet': {'versions': [{'branch': 'p11', 'version': '3.15', 'release': 'alt1'}]}}
        with patch.object(girar_tasks, 'task_full', return_value=task), \
                patch.object(altrepo_sync, 'versions', return_value=current):
            lines, message, _ = card.task_packages(439816)
        self.assertEqual(lines, ['perl-libnet 3.15-alt1 -> 3.16-alt1 (p11)'])
        self.assertEqual(message, 'security fixes')


if __name__ == '__main__':
    unittest.main()
