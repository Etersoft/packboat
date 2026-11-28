#!/usr/bin/env python3
"""order_target: the version of a queue build order is decided by script."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(BIN))
import order_target  # noqa: E402


class TargetTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.queue = Path(self.dir.name)
        rows = [{'name': 'paste', 'target_version': '3.11.0', 'candidate_versions': ['3.11.0'],
                 'target_urls': ['https://pypi.org/project/Paste/3.11.0/']},
                {'name': 'old', 'target_version': '1.0', 'candidate_versions': ['0.9']}]
        (self.queue / 'inventory.json').write_text(json.dumps({'packages': rows}))
        self.versions = {'paste': '3.10.1', 'old': '1.0'}
        order_target.sisyphus_version = lambda name: self.versions.get(name)

    def tearDown(self):
        self.dir.cleanup()

    def test_newer_version(self):
        self.assertEqual(order_target.target(self.queue, 'paste'),
                         {'current': '3.10.1', 'target': '3.11.0', 'source': 'https://pypi.org/project/Paste/3.11.0/'})

    def test_stale(self):
        self.assertEqual(order_target.target(self.queue, 'old'), {'current': '1.0', 'target': None})

    def test_undecidable(self):
        self.assertIsNone(order_target.target(self.queue, 'unknown'))
        self.versions['paste'] = None  # new package
        self.assertIsNone(order_target.target(self.queue, 'paste'))


if __name__ == '__main__':
    unittest.main()
