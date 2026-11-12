"""Log of external requests: who asked, what (URL / ssh command), how long it took.

`import netlog; netlog.enable()` at the start of a script:
- urllib.request requests of this process are timed and logged;
- scripts/bin is put first in PATH, so eget and ssh started by this process and its children
  (gita, rpmbs, git...) go through logging shims;
- NETLOG_WHO is set to the script name (kept if already set by a parent), so child requests
  are attributed to the script that caused them.
Log: ~/.cache/alt-packaging-agents/netlog.jsonl, one JSON object per request:
{"at", "who", "tool", "target", "ms", "rc"}. Report: scripts/netlog-report.py.
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

LOG = Path(os.environ.get('NETLOG_FILE') or Path.home() / '.cache/alt-packaging-agents/netlog.jsonl')
BIN = Path(__file__).resolve().parent / 'bin'


def who():
    return os.environ.get('NETLOG_WHO') or Path(sys.argv[0]).name


import contextvars

# set by scripts that run requests in another thread (altrepo_sync's event loop): the caller's where()
CALLER = contextvars.ContextVar('netlog_caller', default=None)


def where():
    """The calling functions of our scripts (outermost last 5), to find which loop of a long-running service asks:
    board-thread>method>helper. The board made 6-7 thousand requests an hour (2026-11-12) and the caller name
    alone did not say which of its loops."""
    import threading
    import traceback
    here = Path(__file__).resolve().parent
    names = [f.name for f in traceback.extract_stack()[:-2]
             if Path(f.filename).resolve().parent == here and Path(f.filename).name != 'netlog.py'
             and f.name not in ('<module>', 'run', '_bootstrap_inner', '_bootstrap')]
    thread = threading.current_thread().name
    return '>'.join(([] if thread == 'MainThread' else [thread]) + names[-5:])


def record(tool, target, started, rc):
    entry = {'at': datetime.now().isoformat(timespec='seconds'), 'who': who(), 'tool': tool,
             'target': target[:500], 'ms': int((time.monotonic() - started) * 1000), 'rc': rc}
    try:
        entry['where'] = CALLER.get() or where()
    except Exception:
        pass
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, 'a') as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


def enable(name=None):
    if getattr(urllib.request, '_netlog', False):
        return
    me = name or Path(sys.argv[0]).name  # a child script is shown after its parent: review-board.py>queue-refresh.py
    parent = os.environ.get('NETLOG_WHO')
    os.environ['NETLOG_WHO'] = me if not parent else parent if parent.split('>')[-1] == me else f'{parent}>{me}'
    if str(BIN) not in os.environ.get('PATH', '').split(':'):
        os.environ['PATH'] = f"{BIN}:{os.environ.get('PATH', '')}"
    original = urllib.request.OpenerDirector.open

    def open_logged(self, fullurl, *args, **kwargs):
        url = fullurl if isinstance(fullurl, str) else fullurl.full_url
        started = time.monotonic()
        try:
            reply = original(self, fullurl, *args, **kwargs)
        except Exception as error:
            record('urllib', url, started, getattr(error, 'code', None) or type(error).__name__)
            raise
        record('urllib', url, started, getattr(reply, 'status', 0))
        return reply

    urllib.request.OpenerDirector.open = open_logged
    urllib.request._netlog = True
