#!/usr/bin/python3
"""Bugzilla of ALT for the scripts and agents of this repository: read-only, anonymous REST first.

Public bugs and their comments need no login: bug() and bug_comments() read
bugzilla.altlinux.org/rest directly. Lavtomate (REST API, described below) is the fallback: a
private bug (security groups), an error, or the JS "Security check" page the site sometimes shows to
scripts instead of JSON. Agents read bugs with this module, not with the lavtomate MCP server
(codex workers cannot call MCP tools that ask for approval); writes stay with the main session.

Lavtomate part:

A thin layer over python3-module-lavtomate-client (lavtomate-mcp): the key is minted with the
Kerberos ticket, cached and renewed by the library (description below); `lavtomate-api` is
its CLI (keys, revoke, get PATH...).

  from lavtomate_api import bug, bug_comments
  bug(49730) -> {'id', 'summary', 'status', 'resolution', 'product', 'component', ...}
  bug_comments(49730) -> [{'id', 'count', 'author', 'text', 'creation_time', 'is_private'}]

Scripts only read: writes with an API key need the user's confirmation in lavtomate
(ConfirmationRequired). No Kerberos ticket and no valid key -> LoginRequired (CLI exit code 3).
Command line: lavtomate_api.py bug ID...    one line per bug (status, product/component, summary)
              lavtomate_api.py text ID...   the bug with its description and all comments
"""

import json
import socket
import subprocess
import sys
from pathlib import Path

try:
    from lavtomate_client import Bugzilla, Client, LoginRequired  # noqa: F401  (re-exported)
except ImportError:  # optional: without the client bug texts are unavailable, the rest works
    Bugzilla = Client = None

    class LoginRequired(RuntimeError):
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402

BUGZILLA = 'altlinux'  # lavtomate Bugzilla instance of bugzilla.altlinux.org
REST = 'https://bugzilla.altlinux.org/rest/bug/'

DESCRIPTION = f'alt-packaging-agents scripts ({socket.gethostname()})'
_bugzilla = None


def bugzilla():
    global _bugzilla
    if Bugzilla is None:
        raise LoginRequired('python3-module-lavtomate-client is not installed: bug texts are unavailable')
    if _bugzilla is None:
        _bugzilla = Bugzilla(Client(ttl='30d', description=DESCRIPTION))
    return _bugzilla


def anonymous(path):
    """JSON of the public REST API, None when it cannot answer (private bug, error, Security check page)."""
    try:
        answer = json.loads(cache.eget(REST + path, timeout=60))
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return None if answer.get('error') else answer


def bug(bug_id):
    answer = anonymous(str(int(bug_id)))
    if answer and answer.get('bugs'):
        return answer['bugs'][0]
    return bugzilla().bug(BUGZILLA, int(bug_id))


def bug_comments(bug_id):
    answer = anonymous(f'{int(bug_id)}/comment')
    comments = ((answer or {}).get('bugs') or {}).get(str(int(bug_id)), {}).get('comments')
    if comments is not None:
        # the shape lavtomate gives: the writer is 'author'
        return [dict(comment, author=comment.get('creator', '')) for comment in comments]
    answer = bugzilla().comments(BUGZILLA, int(bug_id))
    return answer['comments'] if isinstance(answer, dict) else answer


def main():
    netlog.enable()
    if len(sys.argv) < 3 or sys.argv[1] not in ('bug', 'text'):
        print(__doc__)
        return 2
    try:
        for bug_id in sys.argv[2:]:
            row = bug(bug_id)
            print(f"#{row['id']} [{row['status']}{'/' + row['resolution'] if row.get('resolution') else ''}] "
                  f"{row['product']}/{row['component']}: {row['summary']}")
            if sys.argv[1] == 'text':
                print(f"https://bugzilla.altlinux.org/{row['id']} assigned to {row.get('assigned_to', '')}")
                for comment in bug_comments(bug_id):
                    print(f"\n--- #{comment['count']} {comment['author']} {comment['creation_time'][:16]}\n{comment['text']}")
    except LoginRequired as error:
        print(error, file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
