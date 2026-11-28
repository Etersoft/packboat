#!/usr/bin/env python3
"""Offline checks: polls and cached answers back off while nothing changes and come back on user activity
(lav 2026-11-12: «если изменений нет, удваивай интервал… сбросить по активности пользователя»)."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import cache
import poll_backoff
import settings


class PollBackoff(unittest.TestCase):
    def test_unchanged_doubles_up_to_cap_change_resets(self):
        backoff = poll_backoff.Backoff('t-double', 10, cap=8)
        for expected in (20, 40, 80, 80):
            backoff.done(False)
            self.assertEqual(backoff.interval, expected)
        backoff.done(True)
        self.assertEqual(backoff.interval, 10)

    def test_activity_resets_and_wakes_a_sleeping_poll(self):
        backoff = poll_backoff.Backoff('t-wake', 0.05)
        for _ in range(6):
            backoff.done(False)
        self.assertGreater(backoff.interval, 1)
        woke = threading.Event()
        threading.Thread(target=lambda: (backoff.sleep(), woke.set()), daemon=True).start()
        time.sleep(0.05)
        with patch.object(cache, 'touch_activity', lambda: None):
            poll_backoff.activity()
        self.assertTrue(woke.wait(1))
        self.assertEqual(backoff.interval, 0.05)

    def test_changes_fingerprint(self):
        changes = poll_backoff.Changes()
        self.assertTrue(changes.changed({'a': 1}))
        self.assertFalse(changes.changed({'a': 1}))
        self.assertTrue(changes.changed({'a': 2}))


class AdaptiveCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for mock in (patch.object(cache, 'ROOT', root), patch.object(cache, 'ACTIVITY', root / 'board-activity')):
            mock.start()
            self.addCleanup(mock.stop)
        self.path = cache.path_of('t', 'k')

    def age(self, seconds):  # the entry was written SECONDS ago
        then = time.time() - seconds
        os.utime(self.path, (then, then))

    def test_same_answer_doubles_the_lifetime_changed_resets(self):
        cache.cached('t', 'k', lambda: 1, ttl=100)
        self.age(150)
        cache.cached('t', 'k', lambda: 1, ttl=100)
        self.assertEqual(cache._mult(self.path), 2)
        self.age(150)
        self.assertTrue(cache.status('t', 'k', ttl=100)[2])  # 150 s < 2 x 100 s
        self.age(250)
        cache.cached('t', 'k', lambda: 2, ttl=100)
        self.assertEqual(cache._mult(self.path), 1)

    def test_volatile_fields_do_not_count_as_a_change(self):
        cache.cached('t', 'k', lambda: {'state': 'TESTED', 'updated': 1}, ttl=100)
        self.age(150)
        cache.cached('t', 'k', lambda: {'state': 'TESTED', 'updated': 2}, ttl=100)
        self.assertEqual(cache._mult(self.path), 2)

    def test_activity_after_the_entry_brings_back_the_base_lifetime(self):
        cache.cached('t', 'k', lambda: 1, ttl=100)
        self.age(150)
        cache.cached('t', 'k', lambda: 1, ttl=100)
        self.age(150)
        cache.touch_activity()
        self.assertEqual(cache._mult(self.path), 1)
        self.assertFalse(cache.status('t', 'k', ttl=100)[2])


if __name__ == '__main__':
    unittest.main()
