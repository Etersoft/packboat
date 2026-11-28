#!/usr/bin/env python3
"""Free-space display and admission must agree on TMPDIR and threshold."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import os
import unittest
from unittest.mock import patch
from collections import namedtuple

import disk_space
import board_queue_health as health

Usage = namedtuple('Usage', 'total used free')


class DiskSpaceTest(unittest.TestCase):
    def test_tmpdir_threshold_and_queue_check_agree(self):
        with patch.dict(os.environ, {'TMPDIR': '/tmp'}), \
                patch.object(disk_space.settings, 'get', return_value='20'), \
                patch.object(disk_space.shutil, 'disk_usage', return_value=Usage(100 * 2**30, 90 * 2**30, 10 * 2**30)):
            status = disk_space.tmp_status()
            self.assertEqual(status['path'], '/tmp')
            self.assertEqual(status['level'], 'low')
            self.assertEqual(status['free_gib'], 10)
            self.assertIn('свободно 10.0 ГиБ', health.disk_problem())
            self.assertIn('минимум 20', health.disk_problem())

    def test_exact_minimum_is_enough(self):
        with patch.object(disk_space.shutil, 'disk_usage', return_value=Usage(100 * 2**30, 80 * 2**30, 20 * 2**30)):
            self.assertEqual(disk_space.space_status('/tmp', 20)['level'], 'ok')

    def test_missing_evidence_is_unknown(self):
        with patch.object(disk_space.shutil, 'disk_usage', side_effect=OSError('unavailable')):
            self.assertEqual(disk_space.tmp_status()['level'], 'unknown')
        for value in ('nan', '-1', '0'):
            with self.subTest(value=value), patch.object(disk_space.settings, 'get', return_value=value):
                self.assertEqual(disk_space.tmp_status()['level'], 'unknown')


if __name__ == '__main__':
    unittest.main()
