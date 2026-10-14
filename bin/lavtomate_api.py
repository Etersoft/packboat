#!/usr/bin/python3
"""Lavtomate REST API for the scripts of this repository (agents use the lavtomate MCP server).

A thin layer over python3-module-lavtomate-client (lavtomate-mcp): the key is minted with the
Kerberos ticket, cached and renewed by the library (description below); `lavtomate-api` is
its CLI (keys, revoke, get PATH...). Bugzilla is reached through lavtomate because
bugzilla.altlinux.org answers scripts with a JS "Security check" page.

  from lavtomate_api import bug, bug_comments
  bug(49730) -> {'id', 'summary', 'status', 'resolution', 'product', 'component', ...}
  bug_comments(49730) -> [{'id', 'count', 'author', 'text', 'creation_time', 'is_private'}]

Scripts only read: writes with an API key need the user's confirmation in lavtomate
(ConfirmationRequired). No Kerberos ticket and no valid key -> LoginRequired (CLI exit code 3).
Command line: lavtomate_api.py bug ID...
"""

import socket
import sys
from pathlib import Path

try:
    from lavtomate_client import Bugzilla, Client, LoginRequired  # noqa: F401  (re-exported)
except ImportError:  # optional: without the client bug texts are unavailable, the rest works
    Bugzilla = Client = None

    class LoginRequired(RuntimeError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402

BUGZILLA = 'altlinux'  # lavtomate Bugzilla instance of bugzilla.altlinux.org
DESCRIPTION = f'alt-packaging-agents scripts ({socket.gethostname()})'
_bugzilla = None


def bugzilla():
    global _bugzilla
    if Bugzilla is None:
        raise LoginRequired('python3-module-lavtomate-client is not installed: bug texts are unavailable')
    if _bugzilla is None:
        _bugzilla = Bugzilla(Client(ttl='30d', description=DESCRIPTION))
    return _bugzilla


def bug(bug_id):
    return bugzilla().bug(BUGZILLA, int(bug_id))


def bug_comments(bug_id):
    answer = bugzilla().comments(BUGZILLA, int(bug_id))
    return answer['comments'] if isinstance(answer, dict) else answer


def main():
    netlog.enable()
    if len(sys.argv) < 3 or sys.argv[1] != 'bug':
        print(__doc__)
        return 2
    try:
        for bug_id in sys.argv[2:]:
            row = bug(bug_id)
            print(f"#{row['id']} [{row['status']}{'/' + row['resolution'] if row.get('resolution') else ''}] "
                  f"{row['product']}/{row['component']}: {row['summary']}")
    except LoginRequired as error:
        print(error, file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
