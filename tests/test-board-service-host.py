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
        here = ('builder64', 'builder64.office.etersoft.ru')
        self.assertIsNone(self.foreign({'BOARD_SERVICE_HOST': 'builder64.office.etersoft.ru'}, *here))
        self.assertIsNone(self.foreign({'BOARD_SERVICE_HOST': 'builder64'}, *here))
        self.assertIsNone(self.foreign({'REVIEW_BOARD_FQDN': 'Builder64.office.etersoft.ru'}, *here))
        self.assertIn('server.office', self.foreign({'REVIEW_BOARD_FQDN': 'builder64.office.etersoft.ru'},
                                                    'server', 'server.office.etersoft.ru'))
        self.assertIsNone(self.foreign({}, 'server', 'server.office.etersoft.ru'))  # nothing set: any host


if __name__ == '__main__':
    unittest.main()
