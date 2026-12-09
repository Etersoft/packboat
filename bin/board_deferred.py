"""Deferred jobs of the board: something to do at a given time (STATE_DIR/manifests/deferred.json).

A job waits until its time, then the board does it once (the board checks every minute):
  question  a question on «Требуется решение» (board-decision.py add --id deferred-N), e.g. a reminder
            «check whether X is still so» with answer options;
  order     a build or check order on the Заказы page (build-order / check-order, like the form);
  event     the board event `deferred-due` {id, title, text, user}: the main session does the work
            (a kind without a dispatcher handler goes to the session).
Users add them on the page «Отложенные» or POST /api/deferred, sessions with board-deferred.py.
States: waiting -> firing -> done | failed; waiting -> cancelled. A job left «firing» by a board restart becomes
failed (it may or may not have run: look at its result before adding it again).
"""

import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import settings
from jsonstore import locked

ACTIONS = ('question', 'order', 'event')
ORDER_KINDS = ('build-order', 'check-order')
EVENT_KIND = 'deferred-due'
OPEN = ('waiting', 'firing')
MEANING = {'waiting': 'ждёт срока', 'firing': 'выполняется', 'done': 'выполнено', 'failed': 'ошибка',
           'cancelled': 'отменено'}
DEFAULT_HOUR = 9  # a date without a time: 09:00 local
RELATIVE = re.compile(r'\+(\d+)([mhdw])')
UNITS = {'m': 'minutes', 'h': 'hours', 'd': 'days', 'w': 'weeks'}


def path():
    return settings.deferred_file()


def now():
    return datetime.now(timezone.utc)


def stamp(moment=None):
    return (moment or now()).astimezone(timezone.utc).isoformat(timespec='seconds')


def parse_due(text, base=None):
    """UTC datetime for TEXT: ISO date/time (without a zone - local time; a date alone - 09:00 local) or +N[mhdw]."""
    text = str(text or '').strip()
    found = RELATIVE.fullmatch(text)
    if found:
        return (base or now()) + timedelta(**{UNITS[found[2]]: int(found[1])})
    try:
        moment = datetime.fromisoformat(text.replace(' ', 'T', 1) if re.fullmatch(r'\S+ \d\d:\d\d.*', text) else text)
    except ValueError:
        raise ValueError(f'срок «{text}»: нужна дата YYYY-MM-DD[ HH:MM] или +N(m|h|d|w)') from None
    if re.fullmatch(r'\d{4}-\d\d-\d\d', text):
        moment = moment.replace(hour=DEFAULT_HOUR)
    if moment.tzinfo is None:
        moment = moment.astimezone()  # local time of the board host
    return moment.astimezone(timezone.utc)


def jobs():
    try:
        data = json.loads(path().read_text())
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def add(due, action, title, text, user='', source='cli', package='', kind='', options=()):
    """A new deferred job (dict); ValueError on bad input."""
    if action not in ACTIONS:
        raise ValueError(f'действие: одно из {", ".join(ACTIONS)}')
    title, text, package = str(title or '').strip(), str(text or '').strip(), str(package or '').strip()
    options = [str(o).strip() for o in options or () if str(o).strip()]
    moment = parse_due(due)
    if moment <= now() - timedelta(minutes=1):
        raise ValueError(f'срок {moment.astimezone():%Y-%m-%d %H:%M} уже прошёл')
    if action == 'order':
        kind = kind or 'build-order'
        if kind not in ORDER_KINDS:
            raise ValueError(f'тип заказа: {" или ".join(ORDER_KINDS)}')
        if not re.fullmatch(r'[\w.+-]+', package):
            raise ValueError('для заказа нужен пакет (буквы, цифры, . + - _)')
        if kind == 'check-order' and not text:
            raise ValueError('для заказа на проверку нужен вопрос')
        title = title or f'{kind} {package}'
    elif not title:
        raise ValueError('нужен заголовок')
    if action == 'question' and not text:
        raise ValueError('для вопроса нужен текст')
    with locked(path(), []) as data:
        job = {'id': max((j['id'] for j in data), default=0) + 1, 'due': stamp(moment), 'action': action,
               'title': title[:300], 'text': text[:8000], 'status': 'waiting', 'user': user, 'source': source,
               'at': stamp()}
        if action == 'order':
            job.update(package=package, kind=kind)
        if action == 'question' and options:
            job['options'] = options[:8]
        data.append(job)
    return job


def cancel(ident, user=''):
    """Cancel waiting job IDENT; the job, or None when there is no such waiting job."""
    with locked(path(), []) as data:
        for job in data:
            if job['id'] == ident and job['status'] == 'waiting':
                job.update(status='cancelled', cancelled_at=stamp(), cancelled_by=user)
                return dict(job)
    return None


def interrupted():
    """Jobs left «firing» by a previous board process become failed (called once at the board start)."""
    found = []
    with locked(path(), []) as data:
        for job in data:
            if job['status'] == 'firing':
                job.update(status='failed', error='прервано перезапуском доски: проверьте, выполнилось ли')
                found.append(job['id'])
    return found


def _claim(moment):
    with locked(path(), []) as data:
        due = [j for j in data if j['status'] == 'waiting' and j['due'] <= stamp(moment)]
        for job in due:
            job.update(status='firing', fired_at=stamp())
        return [dict(j) for j in due]


def _finish(ident, result=None, error=None):
    with locked(path(), []) as data:
        for job in data:
            if job['id'] == ident:
                job.update(status='failed' if error else 'done', finished_at=stamp())
                if result is not None:
                    job['result'] = result
                if error:
                    job['error'] = str(error)[:1000]


def question(directory, job):
    """Put JOB on «Требуется решение» (board-decision.py add); the decision id."""
    ident = f'deferred-{job["id"]}'
    text = job['text'] + f'\n\n(Отложенное задание #{job["id"]} от {job.get("user") or job.get("source")}, ' \
                         f'срок {job["due"][:16].replace("T", " ")} UTC.)'
    command = [sys.executable, str(Path(__file__).with_name('board-decision.py')), 'add', '--id', ident,
               '--if-absent', '--title', job['title'], '--text', text]
    for option in job.get('options') or ():
        command += ['--option', option]
    subprocess.run(command + [str(directory)], check=True, capture_output=True, text=True, timeout=120)
    return {'decision': ident}


def fire_due(directory, add_order, event, moment=None):
    """Do every job whose time has come: ADD_ORDER(package, text, user, source, kind=) -> (status, body),
    EVENT(kind, task, **data) as Board.event. The ids done."""
    done = []
    for job in _claim(moment or now()):
        try:
            if job['action'] == 'question':
                result = question(directory, job)
            elif job['action'] == 'order':
                code, body = add_order(job['package'], job['text'], job.get('user') or '', 'deferred',
                                       kind=job['kind'], attach=True)
                if code != 200:
                    raise RuntimeError(body.get('error') or f'HTTP {code}')
                result = {'order': body.get('id'), 'order_status': body.get('status')}
            else:
                event(EVENT_KIND, None, id=job['id'], title=job['title'], text=job['text'], user=job.get('user', ''))
                result = {'event': EVENT_KIND}
        except subprocess.CalledProcessError as error:
            _finish(job['id'], error=(error.stderr or error.stdout or str(error)).strip())
            continue
        except Exception as error:  # noqa: BLE001 - the job is failed with the reason, the loop goes on
            _finish(job['id'], error=f'{type(error).__name__}: {error}')
            continue
        _finish(job['id'], result=result)
        done.append(job['id'])
    return done


def overview(limit_days=30):
    """Jobs for the page: open ones and the finished ones of the last LIMIT_DAYS, newest due first."""
    old = stamp(now() - timedelta(days=limit_days))
    rows = [dict(j, meaning=MEANING.get(j['status'], '')) for j in jobs()]
    waiting = sorted((j for j in rows if j['status'] in OPEN), key=lambda j: j['due'])
    finished = sorted((j for j in rows if j['status'] not in OPEN
                       and (j.get('finished_at') or j.get('cancelled_at') or j['due']) >= old),
                      key=lambda j: j['due'], reverse=True)
    return waiting + finished
