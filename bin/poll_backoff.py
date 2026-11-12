"""Adaptive intervals for the board's periodic polls of external services (taskoteka, RDB, girar...).

A poll that found nothing new doubles its interval (up to CAP times the base), so a long quiet time with
nobody on the page stops the external requests almost entirely; any user activity on the board (a page
opened or brought to the front, a click, a button) resets every interval to its base at once and wakes
the sleeping polls (lav 2026-11-12: the board made 6-7 thousand requests an hour to git.altlinux.org and
rdb.altlinux.org with nobody looking; «если изменений нет, удваивай интервал… сбросить по активности»).

    backoff = Backoff('queue', 60)
    while True:
        backoff.sleep()                       # the current interval, cut short by user activity
        changed = poll()                      # True when the poll found something new
        backoff.done(changed)

    poll_backoff.activity()                   # the board calls it on every user action

`status()` lists the polls with their current intervals (the board shows it on /api/backoff).
"""

import threading
import time

CAP = 64  # an idle poll waits at most 64 base intervals (an hour for a minute poll, ~11 h for 10 min)

_lock = threading.Condition()
_last_activity = time.time()
_polls = {}


_touched = 0


def activity():
    """A user did something on the board: every poll goes back to its base interval now, and the cached
    answers written before it live their base lifetime again (cache.ACTIVITY, read by every process)."""
    global _last_activity, _touched
    if time.time() - _touched > 10:
        _touched = time.time()
        try:
            import cache
            cache.touch_activity()
        except Exception:
            pass
    with _lock:
        _last_activity = time.time()
        for poll in _polls.values():
            poll.interval = poll.base
        _lock.notify_all()


def last_activity():
    return _last_activity


def idle_seconds():
    return time.time() - _last_activity


class Backoff:
    def __init__(self, name, base, cap=CAP):
        self.name, self.base, self.cap = name, base, base * cap
        self.interval = base
        self.unchanged = 0
        self.polled_at = None
        with _lock:
            _polls[name] = self

    def done(self, changed):
        """After a poll: an unchanged result doubles the interval, a change brings it back to the base."""
        with _lock:
            self.polled_at = time.time()
            if changed:
                self.interval, self.unchanged = self.base, 0
            else:
                self.interval, self.unchanged = min(self.interval * 2, self.cap), self.unchanged + 1

    def sleep(self):
        """Wait the current interval; user activity during the wait ends it early (the interval is reset)."""
        started = time.time()
        with _lock:
            while True:
                if _last_activity > started:
                    return
                left = started + self.interval - time.time()
                if left <= 0:
                    return
                _lock.wait(left)


def status():
    return {'idle': round(idle_seconds()), 'polls': {
        name: {'base': p.base, 'interval': p.interval, 'unchanged': p.unchanged,
               'polled_ago': p.polled_at and round(time.time() - p.polled_at)} for name, p in _polls.items()}}


class Changes:
    """Fingerprint of a poll result: changed(value) is True the first time and whenever the value differs."""
    def __init__(self):
        self.last = object()

    def changed(self, value):
        import json
        try:
            key = json.dumps(value, sort_keys=True, default=str)
        except (TypeError, ValueError):
            key = repr(value)
        different = key != self.last
        self.last = key
        return different
