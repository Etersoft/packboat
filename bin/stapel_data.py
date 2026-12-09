"""The data of packboat-stapel (package tests) that Packboat reads: a contract on files, never stapel code.

Packboat does not import or run stapel: stapel writes these files, the board and the dispatcher only read
them (stapel itself reads them with these functions, so the format has one owner):

  STATE_DIR/manifests/test-findings.json   journal of test findings: [{id, at, by, package, task, test,
                                           test_kind, kind, bug, upstream, text}] (stapel test-findings.py add)
  STATE_DIR/manifests/test-stands.json     test stands: [{id, status active|removed, created, kind vm|ct|docker,
                                           name, vmid, instance, ip, access, url, script, note, task, packages,
                                           keep, noted}] (stapel board-stand.py)
  STATE_DIR/manifests/stapel-tests.json    the index of the package tests: {"generated", "root", "generic",
                                           "tests": {NAME: {"kind": service|gui|smoke, "path": tests/...}}}
                                           (stapel test-findings.py index, by its periodic timer)
  UPDATE_QUEUE/evidence/screenshots/       index.json [{package, task, title, before, after, comparison, image,
                                           ...}] and the PNGs it names (stapel screenshots.py)
  UPDATE_QUEUE/evidence/docker-tests/NAME.json   docker test results (stapel package-docker-test.sh)

and the other direction, written by the board for stapel's periodic runner:

  UPDATE_QUEUE/evidence/docker-tests-missing.json   {"generated", "tests": [{task, branch, state, package}]}:
                                           tests TESTED tasks miss for Commit, never run for their build
                                           (stapel branch-docker-tests.py --run --missing-only)
"""
import json
import re
import time
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import quote

import settings

KINDS = {'bug-repro': 'воспроизвёл баг', 'bug-found': 'нашёл ошибку', 'regression': 'регрессия',
         'packaging': 'ошибка сборки пакета'}
PROXMOX_UI = {}  # instance -> Proxmox web UI; the setting PROXMOX_UI is used first
MISSING_TESTS = 'evidence/docker-tests-missing.json'


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


# --- test findings ---------------------------------------------------------------------------
def findings_file():
    return settings.queues_dir() / 'test-findings.json'


def findings():
    return read_json(findings_file(), [])


def findings_stats(entries):
    by = lambda key: dict(sorted(Counter(e.get(key) or '' for e in entries).items()))  # noqa: E731
    return {'total': len(entries),
            'bugs_reproduced': len({e['bug'] for e in entries if e.get('kind') == 'bug-repro' and e.get('bug')}),
            'errors_found': sum(1 for e in entries if e.get('kind') != 'bug-repro'),
            'packages': len({e.get('package') for e in entries}),
            'by_kind': by('kind'), 'by_test': by('test_kind'),
            'by_month': dict(sorted(Counter((e.get('at') or '')[:7] for e in entries).items()))}


# --- the index of the package tests ----------------------------------------------------------
def tests_index_file():
    return settings.queues_dir() / 'stapel-tests.json'


def tests_index():
    return read_json(tests_index_file(), {})


def specific_test(name, index=None):
    """(kind, path relative to the stapel repository) of the own test of package NAME, or None."""
    found = ((index if index is not None else tests_index()).get('tests') or {}).get(name)
    return (found['kind'], found['path']) if found else None


def test_description(name):
    """The text the board shows for the docker test of NAME: its own test description, else the generic checks.
    The description is read as text from the path stapel published (no stapel code runs)."""
    index = tests_index()
    root = Path(index.get('root') or settings.stapel_dir())
    found = specific_test(name, index)
    if found:
        path = root / found[1]
        try:
            return f'{found[0]}-тест {name}: {path}\n\n' + path.read_text(errors='replace')
        except OSError:
            return f'{found[0]}-тест {name}: {path} (не читается)'
    generic = index.get('generic') or '(stapel не опубликовал индекс тестов: test-findings.py index)'
    return (f'Для {name} нет своего описания теста: общий (generic) smoke по содержимому пакета.\n'
            f'Своё описание: {root}/tests/smoke/NAME.sh (pkgs, deps, check) или tests/service / tests/gui.\n\n'
            + generic)


# --- test stands -----------------------------------------------------------------------------
def stands_file():
    return settings.queues_dir() / 'test-stands.json'


def proxmox_url(stand):
    """Link to the VM/CT in the Proxmox web UI, or ''."""
    if stand.get('kind') not in ('vm', 'ct') or not stand.get('vmid'):
        return ''
    base = settings.get('PROXMOX_UI') or PROXMOX_UI.get(stand.get('instance') or 'etersoft', '')
    return f"{base}/#v1:0:={'qemu' if stand['kind'] == 'vm' else 'lxc'}%2F{stand['vmid']}" if base else ''


def stands(active_only=True):
    rows = read_json(stands_file(), [])
    for stand in rows:
        stand['proxmox_url'] = proxmox_url(stand)
    return [s for s in rows if s.get('status') == 'active'] if active_only else rows


def stamp(value):
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0


def describe(stand):
    where = ' '.join(x for x in (f"VMID {stand['vmid']}" if stand.get('vmid') else '', stand.get('ip') or '') if x)
    return f"{stand['kind']} {stand['name']}" + (f' ({where})' if where else '')


def idle_stands(directory=None, hours=None):
    """[{stand, reason}] for active stands nobody works on: the task is closed or gone, or no running agent
    has their packages for HOURS (STAND_IDLE_HOURS, default 2)."""
    hours = float(hours if hours is not None else settings.get('STAND_IDLE_HOURS') or 2)
    directory = Path(directory) if directory else settings.require_queue()
    rows = [s for s in stands() if not s.get('keep')]
    if not rows:
        return []
    try:
        import girar_tasks
        open_tasks = {int(r['task']) for r in girar_tasks.task_rows()}
    except Exception:  # noqa: BLE001 - taskoteka unavailable: judge by agents only
        open_tasks = None
    import board_ledger
    working = set()
    for agent in board_ledger.agent_rows(directory):
        if not agent.get('done'):
            working.update(agent.get('packages') or [])
    result = []
    for stand in rows:
        last = max(stamp(stand.get(k)) for k in ('created', 'noted'))
        if stand.get('task') and open_tasks is not None and int(stand['task']) not in open_tasks:
            result.append({'stand': stand, 'reason': f"задача #{stand['task']} закрыта или удалена"})
        elif not working.intersection(stand.get('packages') or []) and time.time() - last > hours * 3600:
            result.append({'stand': stand, 'reason': f'нет работающего агента по пакету больше {hours:g} ч'})
    return result


# --- screenshots -----------------------------------------------------------------------------
def component(value):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.+-]{0,150}', str(value)) or '..' in str(value):
        raise ValueError(f'invalid path component: {value!r}')
    return str(value)


def screenshots_root(queue):
    return Path(queue) / 'evidence/screenshots'


def screenshots(queue):
    return read_json(screenshots_root(queue) / 'index.json', [])


def screenshot_path(queue, name):
    """Serve only registered PNGs, never arbitrary files or symlinks outside evidence."""
    parts = name.split('/')
    if len(parts) != 2 or not parts[1].endswith('.png'):
        raise ValueError('invalid screenshot path')
    for part in parts:
        component(part)
    base = screenshots_root(queue).resolve()
    path = (base / name).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise ValueError('screenshot not found')
    allowed = {r.get(k) for r in screenshots(queue) for k in ('before', 'after', 'comparison', 'image')}
    if name not in allowed:
        raise ValueError('unregistered screenshot')
    return path


def screenshot_pairs(rows):
    """Before/after evidence only: a single shot does not prove a GUI fix."""
    return [r for r in rows if r.get('before')]


def screenshot_gallery(rows):
    """HTML is shared by the task, PR and bug preview; all strings are escaped."""
    out = []
    for row in rows:
        if row.get('image'):
            url = '/screenshots/' + quote(row['image'], safe='/')
            out.append('<div class="screenshots"><b>Скриншот: ' + escape(row['title']) + '</b><br>'
                       f'<a href="{url}" target="_blank" rel="noopener" title="Открыть в полном размере">'
                       f'<img src="{url}" alt="{escape(row["title"])}" loading="lazy" '
                       'style="display:block;max-width:min(100%,492px);max-height:240px;height:auto"></a></div>')
            continue
        links = []
        for column, (kind, label) in enumerate((('before', 'до'), ('after', 'после')), 1):
            if not row.get(kind):
                continue
            url = '/screenshots/' + quote(row[kind], safe='/')
            links.append(f'<a href="{url}" target="_blank" rel="noopener" '
                         f'style="grid-column:{column};min-width:0">{label}<br>'
                         f'<img src="{url}" alt="{label}" loading="lazy" '
                         'style="display:block;max-width:100%;max-height:160px;height:auto"></a>')
        out.append('<div class="screenshots"><b>Скриншоты: ' + escape(row['title']) + '</b><div '
                   'style="display:grid;grid-template-columns:repeat(2,minmax(0,1fr));'
                   'gap:12px;max-width:492px">' + ''.join(links) + '</div></div>')
    return ''.join(out)


# --- docker tests the board wants run (board -> stapel) --------------------------------------
def missing_tests_file(queue):
    return Path(queue) / MISSING_TESTS


def write_missing_tests(queue, tests):
    """The board's list of never-run docker tests of TESTED tasks, for stapel's periodic runner."""
    from jsonstore import locked
    with locked(missing_tests_file(queue), {}) as data:
        data.clear()
        data.update(generated=datetime.now().astimezone().isoformat(timespec='seconds'), tests=list(tests))


def missing_tests(queue):
    return read_json(missing_tests_file(queue), {}).get('tests') or []
