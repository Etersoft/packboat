"""Is the passphrase of the signing key cached in gpg-agent? `rpmbs -B` signs tags without a tty and fails
"not ready for batch signing" when it is not; only the user caches it (`! rpmbs -G`).

A worker whose submission fails on signing asks nothing: it ends needs-input with next_action
`GPG_SIGNING: {"dir": ..., "task": ..., "command": ...}` (MARKER). Its board event waits in the ledger state
waiting-gpg (board_event_execution): no question, no diagnostic or resume budget spent. The event executor
checks the cache at most once a minute (refresh, before its ledger transaction) and, once it is cached,
resumes every waiting event in the Codex session of its job with resume_prompt(). The main page of the board
shows one line while works wait and the passphrase is not cached (banner, /api/watch).

  refresh(QUEUE, max_age=60)   check again when the last check is older; the state of evidence/gpg-cache.json
  status(QUEUE)                the last check: {cached: true|false|null, checked, key, error}
  parse(NEXT_ACTION)           the wait a worker reported ({dir, task, command}) or None
  waiting(QUEUE), banner(QUEUE)   the works waiting for the signature; the line of the main page

The check signs a line with the key (gpg2: gpg here is GnuPG 1.4 without --pinentry-mode):
  echo t | gpg2 --batch --pinentry-mode error -u KEY --clearsign
KEY is GPG_SIGN_KEY, else MAINTAINER (config.md); GPG_SIGN_CHECK: no turns the check off (the tests): waiting
events then continue only by `board-event-execution.py retry`. A successful check uses the cached passphrase
and so renews default-cache-ttl of gpg-agent, never beyond max-cache-ttl.
"""
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import settings
from jsonstore import locked

MARKER = 'GPG_SIGNING:'
STATE = 'waiting-gpg'  # the ledger event state of a work waiting for the signature
PATH = 'evidence/gpg-cache.json'
MAX_AGE = 60
TIMEOUT = 20
STALE = 600  # the banner trusts a check this recent
LEGACY = 'rpmbs -G'  # "waiting" of the older pending entries of review-board.json


def path(queue):
    return Path(queue) / PATH


def key():
    return settings.get('GPG_SIGN_KEY') or settings.maintainer()


def enabled():
    return settings.flag('GPG_SIGN_CHECK', True)


def probe(uid):
    """(cached, error): True when gpg-agent signs without asking, False when it would ask, None when unknown."""
    if not uid:
        return None, 'no signing key: set GPG_SIGN_KEY or MAINTAINER'
    try:
        done = subprocess.run(['gpg2', '--batch', '--pinentry-mode', 'error', '-u', uid, '--clearsign'],
                              input='t\n', stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                              timeout=TIMEOUT)
    except FileNotFoundError:
        return None, 'gpg2 not found'
    except subprocess.TimeoutExpired:
        return None, f'gpg2 did not answer in {TIMEOUT} s'
    if done.returncode == 0:
        return True, ''
    lines = [line for line in done.stderr.splitlines() if line.strip()]
    return False, (lines[-1] if lines else f'gpg2 exit {done.returncode}')[:300]


def status(queue):
    try:
        value = json.loads(path(queue).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def refresh(queue, max_age=MAX_AGE):
    """The state of the cache, checked again when the last check is older than MAX_AGE seconds."""
    current = status(queue)
    if not enabled():
        return {'cached': None, 'disabled': True}
    if isinstance(current.get('ts'), (int, float)) and time.time() - current['ts'] < max_age:
        return current
    uid = key()
    cached, error = probe(uid)  # outside the lock: a slow agent must not hold the readers
    value = {'cached': cached, 'checked': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
             'ts': time.time(), 'key': uid, 'error': error}
    if cached is not current.get('cached'):
        value['changed'] = value['checked']
    else:
        value['changed'] = current.get('changed') or value['checked']
    with locked(path(queue), {}) as data:
        data.clear()
        data.update(value)
    return value


def parse(next_action):
    """The signing wait a worker reported in next_action, or None. Its JSON may be malformed: the wait stands."""
    text = str(next_action or '').strip()
    if not text.startswith(MARKER):
        return None
    rest = text[len(MARKER):].strip()
    try:
        value = json.loads(rest)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        return {'raw': rest[:600]}
    return {k: str(value[k])[:600] for k in ('dir', 'task', 'command') if value.get(k) not in (None, '')}


def instruction():
    """The worker rule (dispatcher header of package-build jobs)."""
    return ('GPG signing (current explicit operator instruction; it supersedes asking the user on the board '
            'about `rpmbs -G` in docs/commands.md and older roles): when rpmbs -B fails because signing is not '
            'ready ("not ready for batch signing", the passphrase is not cached in gpg-agent), do not create a '
            'board question, do not run rpmbs -G and do not retry in a loop. Finish everything else that does not '
            'need the signature, then report status needs-input with next_action exactly '
            f'`{MARKER} {{"dir": "PACKAGE_CHECKOUT", "task": GIRAR_TASK_OR_null, "command": "EXACT_RPMBS_COMMAND"}}` '
            '(the submission command to repeat, e.g. `rpmbs -B -u` or `rpmbs -B -a TASK -F`). The board waits '
            'for the user to cache the passphrase and then continues this session. A sandbox error reaching '
            'gpg-agent alone does not mean the passphrase expired.\n')


def resume_prompt(wait):
    wait = wait or {}
    where = f' in {wait["dir"]}' if wait.get('dir') else ''
    command = f'`{wait["command"]}`' if wait.get('command') else 'the submission that failed'
    task = f' (girar task {wait["task"]})' if wait.get('task') else ''
    return ('The GPG signing passphrase is cached now (the board checked gpg-agent). Repeat only the submission '
            f'that failed on signing{where}: {command}{task}. First check that it was not sent meanwhile (the tag, '
            'the task state); do not rebuild or repeat the checks unless the checkout changed. Then finish the '
            'remaining steps (task card, queue sync, history) and report as usual.')


def label(row):
    event = row.get('event') or {}
    packages = event.get('packages') if isinstance(event.get('packages'), list) else []
    name = event.get('package') or ', '.join(map(str, packages)) or row.get('packages') and ', '.join(row['packages'])
    task = (row.get('gpg') or {}).get('task') or event.get('task')
    return (str(name or f'событие {row.get("line")}') + (f' (#{task})' if task and str(task) != 'null' else ''))


def waiting(queue):
    """Works waiting for the signature: ledger events in waiting-gpg and pending entries of review-board.json
    that wait for `rpmbs -G` (the older agents' record)."""
    import board_ledger
    items = []
    try:
        with board_ledger.snapshot(queue) as view:
            rows = [r for r in view.events() if r['state'] == STATE]
    except (OSError, ValueError, TypeError, KeyError):
        rows = []
    for row in sorted(rows, key=lambda r: r.get('line', 0)):
        wait = row.get('gpg') or {}
        items.append({'label': label(row), 'line': row.get('line'), 'job': wait.get('job'),
                      'dir': wait.get('dir'), 'command': wait.get('command'), 'since': wait.get('since')})
    try:
        from board_store import read
        board = read(Path(queue) / 'review-board.json')
    except (OSError, ValueError):
        board = {}
    for entry in board.get('pending') or []:
        if isinstance(entry, dict) and LEGACY in str(entry.get('waiting') or ''):
            items.append({'label': ', '.join(map(str, entry.get('packages') or [])) or '?', 'pending': True})
    return items


def works_word(n):
    if n % 10 == 1 and n % 100 != 11:
        return 'работа'
    return 'работы' if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else 'работ'


def banner(queue):
    """The line of the main page: shown only while works wait and the passphrase is not cached."""
    works, state = waiting(queue), status(queue)
    cached = state.get('cached')
    if not isinstance(state.get('ts'), (int, float)) or time.time() - state['ts'] > STALE:
        cached = None  # nobody checks (the dispatcher is stopped): an old «cached» proves nothing
    show = bool(works) and cached is not True
    result = {'show': show, 'cached': cached, 'checked': state.get('checked'), 'waiting': works}
    if show:
        names = ', '.join(item['label'] for item in works)
        if cached is False:
            note = ''
        elif not enabled():
            note = ' (проверка кеша выключена: GPG_SIGN_CHECK)'
        else:
            note = ' (кеш не проверен: ' + (state.get('error') or 'нет свежей проверки, работает ли диспетчер?') + ')'
        result['text'] = (f'Подпись не закеширована — {"ждёт" if works_word(len(works)) == "работа" else "ждут"} '
                          f'{len(works)} {works_word(len(works))}: {names}; выполни `! rpmbs -G`{note}')
    return result
