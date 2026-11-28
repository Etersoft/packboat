#!/usr/bin/python3
"""Tests of host_env.py: the stable ssh-agent link of the services follows a live agent with keys."""

from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(BIN))
import host_env  # noqa: E402


class AgentLink(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.old, self.new, self.dead = (str(root / name) for name in ('old.sock', 'new.sock', 'dead.sock'))
        self.keys = {self.old: 0, self.new: 0, self.dead: None}
        env = patch.dict(os.environ, {'XDG_RUNTIME_DIR': str(root), 'SSH_AUTH_SOCK': self.dead})
        env.start()
        self.addCleanup(env.stop)
        for target, value in ((host_env, 'agent_keys'), (host_env, 'candidates')):
            mock = patch.object(target, value, side_effect=getattr(self, value))
            mock.start()
            self.addCleanup(mock.stop)

    def agent_keys(self, path):
        return self.keys.get(path)

    def candidates(self):
        return [self.old, self.new]  # longest-lived first

    def refresh(self):
        return host_env.refresh(max_age=0)

    def test_link_points_at_longest_lived_agent_with_keys(self):
        self.assertEqual(self.refresh(), self.old)
        self.assertEqual(os.environ['SSH_AUTH_SOCK'], host_env.link_path())
        self.assertEqual(os.readlink(host_env.link_path()), self.old)

    def test_link_keeps_its_agent_while_it_works(self):
        host_env.point_link(self.new)
        self.assertEqual(self.refresh(), self.new)
        self.assertEqual(os.readlink(host_env.link_path()), self.new)

    def test_link_moves_when_its_agent_closes(self):
        self.refresh()
        self.keys[self.old] = None  # the ssh connection that forwarded it is gone
        self.assertEqual(self.refresh(), self.new)
        self.assertEqual(os.readlink(host_env.link_path()), self.new)

    def test_agent_without_keys_only_when_none_has_them(self):
        self.keys.update({self.old: 1, self.new: 1})
        self.assertEqual(self.refresh(), self.old)
        self.keys[self.new] = 0
        self.assertEqual(self.refresh(), self.new)


if __name__ == '__main__':
    unittest.main()
