"""Storage of the job ledger (board_ledger.py): replaceable backends behind one interface.

The ledger logic never touches files or SQL; it works with a Store:

  with store.transaction() as tx:      exclusive; all changes are written together or not at all
                                       (tx.dirty: whether the block changed anything)
      tx.job(ident) / tx.jobs(state=None, event=None) / tx.put_job(row) / tx.delete_job(ident)
      tx.event(sha) / tx.events(state=None) / tx.put_event(row) / tx.delete_event(sha)
      tx.meta(key, default=None) / tx.set_meta(key, value)
  with store.snapshot() as view:       read-only, the same reading methods

Records are plain dicts (a job is keyed by 'id', an event by 'sha'); reads return copies, so
a change is stored only through put_*. Listing order is the order of first insertion. A store
checks only its own integrity: a damaged file or database raises LedgerCorrupt and is never
read as empty. The schema of the records is checked by board_ledger.

Backends (LEDGER_STORE in config.md): 'json' — QUEUE/jobs.json under flock, rewritten whole
through tmp + rename with the previous version in jobs.json.prev; 'sqlite' — QUEUE/jobs.sqlite,
BEGIN IMMEDIATE, rollback journal (WAL needs shared memory of one host and does not work on NFS).
export()/load() move a ledger between backends in one format (a JSON line per record).
"""

import copy
import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

FORMAT = 'packboat-ledger'
VERSION = 1
TABLES = ('jobs', 'events', 'meta')
KEYS = {'jobs': 'id', 'events': 'sha'}


class LedgerCorrupt(ValueError):
    """The store cannot be read reliably; nothing may be written over it."""


class Reader:
    """Reading methods shared by both backends; subclasses implement _rows/_row/_put/_delete."""

    writable = False

    def job(self, ident):
        return self._row('jobs', ident)

    def jobs(self, state=None, event=None):
        return [row for row in self._rows('jobs')
                if (state is None or row.get('state') == state) and (event is None or row.get('event') == event)]

    def event(self, sha):
        return self._row('events', sha)

    def events(self, state=None):
        return [row for row in self._rows('events') if state is None or row.get('state') == state]

    def meta(self, key, default=None):
        value = self._row('meta', key)
        return default if value is None else value

    def _check(self):
        if not self.writable:
            raise PermissionError('read-only ledger snapshot')

    def put_job(self, row):
        self._check()
        self._put('jobs', key(row, 'id'), row)

    def put_event(self, row):
        self._check()
        self._put('events', key(row, 'sha'), row)

    def set_meta(self, name, value):
        self._check()
        self._put('meta', key({'k': name}, 'k'), value)

    def delete_job(self, ident):
        self._check()
        self._delete('jobs', ident)

    def delete_event(self, sha):
        self._check()
        self._delete('events', sha)


def key(row, name):
    value = row.get(name) if isinstance(row, dict) else None
    if not isinstance(value, str) or not value:
        raise ValueError(f'ledger record needs a non-empty string {name!r}')
    return value


def plain(value):
    """A deep copy that is guaranteed to survive JSON (both backends store JSON)."""
    return json.loads(json.dumps(value, ensure_ascii=False))


class Store:
    name = ''

    def export(self):
        """The whole ledger as JSON lines, the same for every backend."""
        with self.snapshot() as view:
            yield json.dumps({'format': FORMAT, 'version': VERSION, 'store': self.name})
            for table in TABLES:
                for name, data in view._items(table):
                    yield json.dumps({'table': table, 'key': name, 'data': data}, ensure_ascii=False)

    def load(self, lines):
        """Replace the whole ledger by an export (of any backend)."""
        lines = iter(lines)
        try:
            head = json.loads(next(lines))
        except (StopIteration, ValueError):
            raise ValueError('not a ledger export') from None
        if head.get('format') != FORMAT or head.get('version') != VERSION:
            raise ValueError(f'unsupported ledger export: {head}')
        records = []
        for line in lines:
            if line.strip():
                record = json.loads(line)
                if record.get('table') not in TABLES or not isinstance(record.get('key'), str):
                    raise ValueError(f'bad ledger export line: {line[:200]}')
                records.append(record)
        with self.transaction() as tx:
            tx._clear()
            for record in records:
                tx._put(record['table'], record['key'], record['data'])
        return len(records)


class JsonTx(Reader):
    def __init__(self, document, writable):
        self.document = document
        self.writable = writable
        self.dirty = False

    def _items(self, table):
        return [(name, copy.deepcopy(data)) for name, data in self.document[table].items()]

    def _rows(self, table):
        return [copy.deepcopy(data) for data in self.document[table].values()]

    def _row(self, table, name):
        return copy.deepcopy(self.document[table].get(name))

    def _put(self, table, name, data):
        self.document[table][name] = plain(data)
        self.dirty = True

    def _delete(self, table, name):
        if self.document[table].pop(name, None) is not None:
            self.dirty = True

    def _clear(self):
        self.document.update({table: {} for table in TABLES})
        self.dirty = True


class JsonStore(Store):
    name = 'json'

    def __init__(self, directory):
        self.path = Path(directory) / 'jobs.json'

    def read(self):
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return {'format': FORMAT, 'version': VERSION, **{table: {} for table in TABLES}}
        try:
            document = json.loads(text)
        except ValueError as error:
            raise LedgerCorrupt(f'{self.path}: {error}') from None
        if (not isinstance(document, dict) or document.get('format') != FORMAT
                or document.get('version') != VERSION
                or any(not isinstance(document.get(table), dict) for table in TABLES)):
            raise LedgerCorrupt(f'{self.path}: not a version {VERSION} ledger')
        return document

    @contextmanager
    def locked(self, mode):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # a+: on NFS flock becomes a POSIX lock, and a shared one needs the file open for reading
        with open(self.path.with_name(self.path.name + '.lock'), 'a+') as lock:
            fcntl.flock(lock, mode)
            yield

    @contextmanager
    def transaction(self):
        with self.locked(fcntl.LOCK_EX):
            tx = JsonTx(self.read(), writable=True)
            yield tx
            if tx.dirty:
                self.write(tx.document)

    @contextmanager
    def snapshot(self):
        with self.locked(fcntl.LOCK_SH):
            yield JsonTx(self.read(), writable=False)

    def write(self, document):
        text = json.dumps(document, ensure_ascii=False, indent=1) + '\n'
        tmp = self.path.with_name(self.path.name + '.tmp')
        with open(tmp, 'w') as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if self.path.exists():
            os.replace(self.path, self.path.with_name(self.path.name + '.prev'))
        os.replace(tmp, self.path)


SCHEMA = '''
CREATE TABLE IF NOT EXISTS ledger(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, state TEXT, event TEXT, data TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS jobs_event ON jobs(event);
CREATE TABLE IF NOT EXISTS events(sha TEXT PRIMARY KEY, state TEXT, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, data TEXT NOT NULL);
'''
COLUMNS = {'jobs': ('id', 'state', 'event'), 'events': ('sha', 'state'), 'meta': ('name',)}


class SqliteTx(Reader):
    def __init__(self, connection, writable):
        self.db = connection
        self.writable = writable
        self.dirty = False

    def _select(self, table, where=''):
        column = COLUMNS[table][0]
        return self.db.execute(f'SELECT {column}, data FROM {table} {where} ORDER BY rowid')

    def _items(self, table):
        return [(name, json.loads(data)) for name, data in self._select(table)]

    def _rows(self, table):
        return [json.loads(data) for _, data in self._select(table)]

    def _row(self, table, name):
        found = self.db.execute(f'SELECT data FROM {table} WHERE {COLUMNS[table][0]} = ?', (name,)).fetchone()
        return json.loads(found[0]) if found else None

    def jobs(self, state=None, event=None):
        clauses, values = [], []
        for column, value in (('state', state), ('event', event)):
            if value is not None:
                clauses.append(f'{column} = ?')
                values.append(value)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        return [json.loads(data) for _, data in
                self.db.execute(f'SELECT id, data FROM jobs {where} ORDER BY rowid', values)]

    def _put(self, table, name, data):
        data = plain(data)
        columns = COLUMNS[table]
        values = [name] + [data.get(column) if isinstance(data, dict) else None for column in columns[1:]]
        names = ', '.join(columns + ('data',))
        marks = ', '.join('?' * (len(columns) + 1))
        updates = ', '.join(f'{column} = excluded.{column}' for column in columns[1:] + ('data',))
        # UPSERT keeps the rowid, so the listing order stays the order of first insertion.
        self.dirty = True
        self.db.execute(f'INSERT INTO {table}({names}) VALUES ({marks}) '
                        f'ON CONFLICT({columns[0]}) DO UPDATE SET {updates}',
                        values + [json.dumps(data, ensure_ascii=False)])

    def _delete(self, table, name):
        self.dirty = True
        self.db.execute(f'DELETE FROM {table} WHERE {COLUMNS[table][0]} = ?', (name,))

    def _clear(self):
        self.dirty = True
        for table in TABLES:
            self.db.execute(f'DELETE FROM {table}')


class SqliteStore(Store):
    name = 'sqlite'

    def __init__(self, directory):
        self.path = Path(directory) / 'jobs.sqlite'

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            db = sqlite3.connect(self.path, timeout=120, isolation_level=None)
            db.execute('PRAGMA journal_mode=DELETE')  # never WAL: it needs shared memory of one host
            db.execute('PRAGMA synchronous=FULL')
            db.executescript(SCHEMA)
            found = db.execute("SELECT value FROM ledger WHERE name = 'version'").fetchone()
            if not found:
                db.execute("INSERT INTO ledger VALUES ('format', ?), ('version', ?)", (FORMAT, str(VERSION)))
            elif found[0] != str(VERSION):
                raise LedgerCorrupt(f'{self.path}: ledger version {found[0]}, expected {VERSION}')
        except sqlite3.DatabaseError as error:
            raise LedgerCorrupt(f'{self.path}: {error}') from None
        return db

    @contextmanager
    def session(self, begin, writable):
        db = self.connect()
        try:
            db.execute(begin)
            try:
                yield SqliteTx(db, writable)
            except BaseException:
                db.execute('ROLLBACK')
                raise
            db.execute('COMMIT')
        except sqlite3.DatabaseError as error:
            raise LedgerCorrupt(f'{self.path}: {error}') from None
        finally:
            db.close()

    def transaction(self):
        return self.session('BEGIN IMMEDIATE', writable=True)

    def snapshot(self):
        return self.session('BEGIN', writable=False)


BACKENDS = {'json': JsonStore, 'sqlite': SqliteStore}


def open_store(directory, name=None):
    """The configured backend (LEDGER_STORE, default json) for the queue DIRECTORY."""
    if name is None:
        import settings
        name = settings.get('LEDGER_STORE') or 'json'
    if name not in BACKENDS:
        raise ValueError(f'LEDGER_STORE must be one of {", ".join(BACKENDS)}, not {name!r}')
    return BACKENDS[name](directory)
