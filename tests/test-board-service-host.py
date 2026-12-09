#!/usr/bin/env python3
"""The board and its dispatcher run only on BOARD_SERVICE_HOST: $HOME is shared by many hosts over NFS."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import unittest
from unittest.mock import patch

import settings


class BoardServiceHost(unittest.TestCase):
    def foreign(self, values, hostname, fqdn):
        board = settings.Settings({**values})
        with patch('socket.gethostname', return_value=hostname), patch('socket.getfqdn', return_value=fqdn):
            return board.foreign_board_host()

    def test_host_names(self):
        here = ('board', 'board.example.org')
        self.assertIsNone(self.foreign({'BOARD_SERVICE_HOST': 'board.example.org'}, *here))
        self.assertIsNone(self.foreign({'BOARD_SERVICE_HOST': 'board'}, *here))
        self.assertIsNone(self.foreign({'REVIEW_BOARD_FQDN': 'Board.example.org'}, *here))
        self.assertIn('server.example', self.foreign({'REVIEW_BOARD_FQDN': 'board.example.org'},
                                                    'server', 'server.example.org'))
        self.assertIsNone(self.foreign({}, 'server', 'server.example.org'))  # nothing set: any host


if __name__ == '__main__':
    unittest.main()
