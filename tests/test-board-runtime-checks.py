#!/usr/bin/env python3
"""Offline check: a new package checkout without any Git remote passes the worker preflight; its network
read is probed on a public Sisyphus gear (koharu, 2026-11-12: «No configured Git remote for network read probe»)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import board_runtime_checks
import settings

REAL_RUN = subprocess.run


class NewPackagePreflight(unittest.TestCase):
    def test_checkout_without_remote_probes_a_public_gear(self):
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as tmp:
            checkout = Path(tmp) / 'koharu'
            checkout.mkdir()
            REAL_RUN(['git', 'init', '-q', str(checkout)], check=True)
            probed = []

            def run(args, *rest, **kwargs):
                if 'ls-remote' in args:  # the network read itself: recorded, not performed
                    probed.append(args[args.index('ls-remote') + 1])
                    return subprocess.CompletedProcess(args, 0, '', '')
                return REAL_RUN(args, *rest, **kwargs)
            with patch.object(board_runtime_checks.subprocess, 'run', side_effect=run), \
                    patch.object(board_runtime_checks.socket, 'getaddrinfo', return_value=[]):
                results = board_runtime_checks.checks(checkout)
        self.assertEqual(probed, [board_runtime_checks.NEW_PACKAGE_PROBE])
        self.assertTrue(any('No Git remote yet' in line for line in results))


if __name__ == '__main__':
    unittest.main()
