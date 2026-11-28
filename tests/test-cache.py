#!/usr/bin/env python3
"""Offline tests of bin/cache.py: TTL, failure backoff, stale value on failure, refresh, memo."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import settings
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(BIN))
import cache  # noqa: E402


class Fetch:
    def __init__(self, *answers):
        self.answers, self.calls = list(answers), 0

    def __call__(self):
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def age(path, seconds):
    then = time.time() - seconds
    os.utime(path, (then, then))


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=settings.tmp_dir())
        patcher = patch.object(cache, 'ROOT', Path(self.temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp.cleanup)

    def test_fresh_answer_is_reused(self):
        fetch = Fetch({'v': 1})
        self.assertEqual(cache.cached('repology', 'a/b', fetch), {'v': 1})
        self.assertEqual(cache.cached('repology', 'a/b', fetch), {'v': 1})
        self.assertEqual(fetch.calls, 1)
        age(cache.path_of('repology', 'a/b'), cache.DAY + 1)
        cache.cached('repology', 'a/b', fetch)
        self.assertEqual(fetch.calls, 2)

    def test_hung_fetch_of_another_process_does_not_hang_the_caller(self):
        import fcntl
        cache.cached('repology', 'warm', Fetch([1]))
        warm = next(cache.ROOT.rglob('*warm*.lock'))
        with open(warm.with_name(warm.name.replace('warm', 'busy')), 'w') as held, patch.object(cache, 'LOCK_WAIT', 1):
            fcntl.flock(held, fcntl.LOCK_EX)  # another process is fetching 'busy'
            with self.assertRaises(cache.Unavailable):
                cache.cached('repology', 'busy', Fetch([2]))

    def test_failure_backoff_and_stale_value(self):
        path = cache.path_of('beehive', 'ftbfs')
        self.assertEqual(cache.cached('beehive', 'ftbfs', Fetch(['old'])), ['old'])
        age(path, cache.HOUR + 1)
        down = Fetch(OSError('503'))
        self.assertEqual(cache.cached('beehive', 'ftbfs', down), ['old'])  # stale beats nothing
        self.assertEqual(cache.cached('beehive', 'ftbfs', down), ['old'])  # backoff: not asked again
        self.assertEqual(down.calls, 1)
        self.assertEqual(cache.cached('beehive', 'ftbfs', Fetch(['new']), refresh=True), ['new'])
        self.assertFalse(path.with_name(path.name + '.fail').exists())

    def test_failure_without_value_raises_and_backs_off(self):
        down = Fetch(OSError('timeout'))
        for _ in range(2):
            with self.assertRaises(cache.Unavailable):
                cache.cached('osv', 'x', down)
        self.assertEqual(down.calls, 1)

    def test_explicit_path_keeps_plain_value(self):
        path = Path(self.temp.name) / 'evidence/rdeps/foo.json'
        cache.cached('rdb-rdeps', 'foo', Fetch({'build': []}), path=path)
        self.assertEqual(path.read_text().strip().replace(' ', '').replace('\n', ''), '{"build":[]}')

    def test_never_expires(self):
        fetch = Fetch('log')
        cache.cached('beehive-log', 'n', fetch)
        age(cache.path_of('beehive-log', 'n'), 100 * cache.DAY)
        cache.cached('beehive-log', 'n', fetch)
        self.assertEqual(fetch.calls, 1)

    def test_memo(self):
        calls = []

        @cache.memo('taskoteka-task')
        def task(n):
            calls.append(n)
            if n == 2:
                raise OSError('down')
            return {'n': n}

        self.assertEqual(task(1), {'n': 1})
        self.assertEqual(task(1), {'n': 1})
        self.assertEqual(calls, [1])
        for _ in range(2):
            with self.assertRaises(cache.Unavailable):
                task(2)
        self.assertEqual(calls, [1, 2])
        task(1, refresh=True)
        self.assertEqual(calls, [1, 2, 1])


if __name__ == '__main__':
    unittest.main()
