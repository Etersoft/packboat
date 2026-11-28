#!/usr/bin/env python3
"""Settings of alt-packaging-agents for the current user.

Read config.md of the repository (shared template with generic defaults), then config.local.md
(personal values, not in git; ALT_PACKAGING_AGENTS_CONFIG points to another file); a non-empty key of
config.local.md overrides the same key of config.md.

Syntax of both files (markdown, everything else is prose):
  KEY: value            a scalar
  KEY:                  a list: the "- item" lines right after it
  - item
  - name: value         list items "name: value" also read as a map (get_map)

Values expand $VARS and a leading ~. Derived values (functions below):
  maintainer()     MAINTAINER, else %packager of ~/.rpmmacros
  nick()           login part of the maintainer e-mail (else the Unix user)
  gitery_user()    GITERY_USER, else nick()
  girar_host()     GIRAR_HOST (ssh alias of girar, default gyle); gitery_host(): GITERY_HOST (gitery)
  github_user()    GITHUB_USER, empty: features that need it are off
  state_dir()      STATE_DIR (default ~/.local/share/alt-packaging-agents; relative = to the repo)
  history_dir()    STATE_DIR/history (build history per package)
  mentees_file()   STATE_DIR/manifests/mentees.json
  package_groups_file()  PACKAGE_GROUPS, else STATE_DIR/manifests/package-groups.json
  pr_deps_file()   STATE_DIR/manifests/pr-deps.json (dependencies between upstream PRs)
  latest_queue()   the newest STATE_DIR/manifests/updates-* (None if there is none)
  update_queue()   UPDATE_QUEUE (relative = to STATE_DIR), else latest_queue()
  stapel_dir()     env STAPEL_DIR, else STAPEL_DIR (default ../packboat-stapel; relative = to the repo):
                   packboat-stapel, the package tests (bin/package-docker-test.sh, tests/, ...)
  stapel_import(FILE)  a module of STAPEL_DIR/bin (screenshots.py, test-findings.py, board-stand.py)
  stapel_env()     os.environ + STAPEL_DIR and PACKAGING_AGENTS_DIR (this checkout) for running stapel

CLI (for shell scripts and checks):
  settings.py KEY|function...   print values, e.g. `settings.py nick latest_queue SPECS_DIR`
  settings.py --dump            all keys and derived values
"""
import getpass
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / 'config.md'
LOCAL = Path(os.environ.get('ALT_PACKAGING_AGENTS_CONFIG') or ROOT / 'config.local.md')
DEFAULT_STATE_DIR = '~/.local/share/alt-packaging-agents'
DEFAULT_STAPEL_DIR = '../packboat-stapel'
KEY_RE = re.compile(r'^([A-Z][A-Z0-9_]*):[ \t]*(.*?)\s*$')
TRUE = ('yes', 'true', '1', 'on')


def parse(text):
    """{KEY: str | [str]} of one file; the first definition of a key wins."""
    values, lines = {}, text.splitlines()
    for number, line in enumerate(lines):
        match = KEY_RE.match(line)
        if not match or match[1] in values:
            continue
        key, value = match[1], match[2]
        if not value:
            items = []
            for follow in lines[number + 1:]:
                if not follow.startswith('- '):
                    break
                items.append(follow[2:].strip())
            value = items if items else ''
        values[key] = value
    return values


class Settings:
    def __init__(self, values):
        self.values = values

    @classmethod
    def from_text(cls, *texts):
        """Later texts override earlier ones (config.md, config.local.md); an empty value keeps the earlier one."""
        values = {}
        for text in texts:
            values.update({k: v for k, v in parse(text).items() if v or k not in values})
        return cls(values)

    @classmethod
    def load(cls):
        texts = [path.read_text() for path in (CONFIG, LOCAL) if path.is_file()]
        return cls.from_text(*texts)

    # --- raw values ------------------------------------------------------------------------
    @staticmethod
    def expand(value):
        value = os.path.expandvars(value)
        return os.path.expanduser(value) if value.startswith('~') else value

    def get(self, key, default=''):
        value = self.values.get(key)
        if value is None or value == '' or value == []:
            return default
        if isinstance(value, list):
            return self.expand(value[0])
        return self.expand(value)

    def get_list(self, key):
        """A list key; a scalar is split on whitespace."""
        value = self.values.get(key) or []
        return [self.expand(v) for v in (value if isinstance(value, list) else value.split())]

    def get_map(self, key):
        """A list of "name: value" items as a dict."""
        value = self.values.get(key) or []
        result = {}
        for item in value if isinstance(value, list) else []:
            name, sep, rest = item.partition(':')
            if sep:
                result[name.strip()] = self.expand(rest.strip())
        return result

    def flag(self, key, default=False):
        value = self.get(key)
        return value.lower() in TRUE if value else default

    BOARD_AUTH = ('none', 'kerberos')

    def board_auth(self):
        """Sign-in mode of the web page: REVIEW_BOARD_AUTH none | kerberos; the older REVIEW_BOARD_KERBEROS: yes
        still means kerberos when REVIEW_BOARD_AUTH is unset."""
        value = (self.get('REVIEW_BOARD_AUTH') or '').strip().lower()
        if value:
            if value not in self.BOARD_AUTH:
                raise ValueError(f'REVIEW_BOARD_AUTH: {value}: expected one of {", ".join(self.BOARD_AUTH)}')
            return value
        return 'kerberos' if self.flag('REVIEW_BOARD_KERBEROS') else 'none'

    def board_service_host(self):
        """The only host the board and its dispatcher may run on (BOARD_SERVICE_HOST, else REVIEW_BOARD_FQDN);
        '' - any host. $HOME is shared by many hosts over NFS: a copy elsewhere would take the service lock."""
        return self.get('BOARD_SERVICE_HOST') or self.get('REVIEW_BOARD_FQDN')

    def foreign_board_host(self):
        """None on the board host (or with no host set), else a message why the board must not run here."""
        import socket
        wanted = self.board_service_host().strip().lower()
        if not wanted:
            return None
        names = {socket.gethostname().lower(), socket.getfqdn().lower()}
        names |= {name.split('.')[0] for name in names}
        if wanted in names or wanted.split('.')[0] in names:  # builder64 = builder64.office.etersoft.ru
            return None
        return (f'this is {socket.getfqdn()}, the board runs only on {wanted} '
                '(BOARD_SERVICE_HOST / REVIEW_BOARD_FQDN of config.local.md)')

    def board_hosts(self):
        """Addresses the web page listens on (REVIEW_BOARD_HOSTS, default localhost)."""
        return self.get_list('REVIEW_BOARD_HOSTS') or ['localhost']

    def path(self, key, default=None, base=None):
        """A path key (None if unset and no default); relative paths are taken from base (the repo)."""
        value = self.get(key) or (self.expand(default) if default else '')
        if not value:
            return None
        path = Path(value)
        return path if path.is_absolute() else (base or ROOT) / path

    # --- derived ---------------------------------------------------------------------------
    def maintainer(self):
        """"Full Name <login@altlinux.org>": MAINTAINER, else %packager of ~/.rpmmacros."""
        value = self.get('MAINTAINER')
        if value:
            return value
        try:
            text = (Path.home() / '.rpmmacros').read_text(errors='replace')
        except OSError:
            return ''
        match = re.search(r'^%packager[ \t]+(.+?)\s*$', text, re.M)
        return match[1] if match else ''

    def nick(self):
        match = re.search(r'<([^@<>]+)@', self.maintainer())
        return match[1] if match else getpass.getuser()

    def gitery_user(self):
        return self.get('GITERY_USER') or self.nick()

    def girar_host(self):
        return self.get('GIRAR_HOST') or 'gyle'

    def gitery_host(self):
        return self.get('GITERY_HOST') or 'gitery'

    def github_user(self):
        return self.get('GITHUB_USER')

    def gitlab_accounts(self):
        """[(host, user)] of GITLAB_ACCOUNTS ("HOST:USER" items)."""
        return [tuple(item.split(':', 1)) for item in self.get_list('GITLAB_ACCOUNTS') if ':' in item]

    def update_also_for(self):
        return [n for n in self.get_list('UPDATE_ALSO_FOR') if n != self.nick()]

    def state_dir(self):
        return self.path('STATE_DIR', DEFAULT_STATE_DIR)

    def queues_dir(self):
        return self.state_dir() / 'manifests'

    def history_dir(self):
        return self.state_dir() / 'history'

    def mentees_file(self):
        return self.queues_dir() / 'mentees.json'

    def orders_file(self):
        return self.queues_dir() / 'orders.json'

    def build_plan_file(self):
        return self.queues_dir() / 'build-plan.json'

    def pr_deps_file(self):
        return self.queues_dir() / 'pr-deps.json'

    def package_groups_file(self):
        return self.path('PACKAGE_GROUPS', base=self.state_dir()) or self.queues_dir() / 'package-groups.json'

    def queues(self):
        return sorted(p for p in self.queues_dir().glob('updates-*') if p.is_dir())

    def latest_queue(self):
        queues = self.queues()
        return queues[-1] if queues else None

    def require_queue(self):
        """latest_queue(), or exit with a hint when STATE_DIR has no queue yet."""
        queue = self.latest_queue()
        if not queue:
            sys.exit(f'no update queue in {self.queues_dir()}/updates-*: run scripts/doctor.py --init '
                     'or pass the queue directory')
        return queue

    def update_queue(self):
        return self.path('UPDATE_QUEUE', base=self.state_dir()) or self.latest_queue()

    def stapel_dir(self):
        """packboat-stapel (package tests): env STAPEL_DIR, else the STAPEL_DIR key; relative = to the repo."""
        value = os.environ.get('STAPEL_DIR')
        if value:
            path = Path(value).expanduser()
            return (path if path.is_absolute() else ROOT / path).resolve()
        return self.path('STAPEL_DIR', DEFAULT_STAPEL_DIR).resolve()

    def stapel_env(self, env=None):
        """Environment for a stapel script: it uses this checkout as its alt-packaging-agents."""
        return {**(os.environ if env is None else env), 'STAPEL_DIR': str(self.stapel_dir()),
                'PACKAGING_AGENTS_DIR': str(ROOT)}

    def stapel_import(self, filename, name=None):
        """Load STAPEL_DIR/bin/FILENAME as a module (its bin/ goes to the end of sys.path for stapel_env)."""
        import importlib.util
        bin_dir = self.stapel_dir() / 'bin'
        if str(bin_dir) not in sys.path:
            sys.path.append(str(bin_dir))
        name = name or Path(filename).stem.replace('-', '_')
        if name in sys.modules:
            return sys.modules[name]
        if not (bin_dir / filename).is_file():
            raise ImportError(f'no {bin_dir / filename}: STAPEL_DIR (config.local.md) must point to packboat-stapel')
        spec = importlib.util.spec_from_file_location(name, bin_dir / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[name]
            raise
        return module

    def tmp_base(self):
        """Per-user private tmp of ALT (pam_mktemp): $TMPDIR, else /tmp/.private/USER."""
        return Path(os.environ.get('TMPDIR') or f'/tmp/.private/{getpass.getuser()}')

    def tmp_dir(self):
        """Disposable agent work under $TMPDIR/claude; inherit TMPDIR unchanged."""
        directory = self.tmp_base() / 'claude'
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def hasher_dir(self):
        return self.path('HASHER_DIR') or self.tmp_base() / 'hasher-sisyphus-64'

    def package_dirs(self, name):
        """Exact indexed matches; additional configured roots take precedence."""
        import project_index
        extra = [Path(p).expanduser() / name for p in self.get_list('PACKAGE_EXTRA_ROOTS')]
        found = [p for p in extra if (p / '.git').exists()]
        if found:
            return found
        root = self.path('PACKAGE_ROOT')
        return [root / p for p in project_index.search(root, name, exact=True)
                if (root / p / '.git').exists()] if root else []

    def package_dir(self, name):
        """Preferred checkout from the shared index, without a directory scan."""
        found = self.package_dirs(name)
        return min(found, key=lambda p: (len(p.parts), str(p))) if found else None


SETTINGS = Settings.load()

# module-level shortcuts: `from settings import SETTINGS` or `import settings; settings.nick()`
get, get_list, get_map, flag, path = SETTINGS.get, SETTINGS.get_list, SETTINGS.get_map, SETTINGS.flag, SETTINGS.path
board_auth, board_hosts, foreign_board_host = SETTINGS.board_auth, SETTINGS.board_hosts, SETTINGS.foreign_board_host
maintainer, nick, gitery_user, girar_host = SETTINGS.maintainer, SETTINGS.nick, SETTINGS.gitery_user, SETTINGS.girar_host
gitery_host, github_user, update_also_for = SETTINGS.gitery_host, SETTINGS.github_user, SETTINGS.update_also_for
gitlab_accounts = SETTINGS.gitlab_accounts
state_dir, queues_dir, history_dir, mentees_file = (SETTINGS.state_dir, SETTINGS.queues_dir, SETTINGS.history_dir,
                                                    SETTINGS.mentees_file)
orders_file = SETTINGS.orders_file
build_plan_file = SETTINGS.build_plan_file
queues, latest_queue, update_queue = SETTINGS.queues, SETTINGS.latest_queue, SETTINGS.update_queue
require_queue = SETTINGS.require_queue


def queue_arg(directory):
    """An explicit UPDATE_QUEUE argument, or the latest queue: a directory that is not a queue (no
    review-board.json) exits - a stray positional made scripts write review-board.json into package
    checkouts (taskflow, wine, 2026-11-26)."""
    if not directory:
        return require_queue()
    path = Path(directory)
    if not (path / 'review-board.json').exists():
        sys.exit(f'{directory}: not an update queue (no review-board.json); an extra positional argument? '
                 'omit it to use the current queue')
    return path
tmp_dir = SETTINGS.tmp_dir
tmp_base, hasher_dir, package_dir = SETTINGS.tmp_base, SETTINGS.hasher_dir, SETTINGS.package_dir
stapel_dir, stapel_env, stapel_import = SETTINGS.stapel_dir, SETTINGS.stapel_env, SETTINGS.stapel_import

DERIVED = ('maintainer', 'nick', 'gitery_user', 'girar_host', 'gitery_host', 'github_user', 'update_also_for',
           'state_dir', 'queues_dir', 'history_dir', 'mentees_file', 'orders_file', 'build_plan_file', 'latest_queue', 'update_queue', 'hasher_dir', 'tmp_dir',
           'stapel_dir')


def show(value):
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return ' '.join(map(str, value))
    return str(value)


def main(argv):
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__)
        return 0 if argv else 2
    if argv[0] == '--dump':
        print(f'# {CONFIG}' + (f' + {LOCAL}' if LOCAL.is_file() else ' (no config.local.md)'))
        for key in sorted(SETTINGS.values):
            value = SETTINGS.values[key]
            print(f'{key}: ' + (show([SETTINGS.expand(v) for v in value]) if isinstance(value, list)
                                else SETTINGS.expand(value)))
        for name in DERIVED:
            print(f'{name}(): {show(getattr(SETTINGS, name)())}')
        return 0
    for name in argv:
        if name in DERIVED:
            print(show(getattr(SETTINGS, name)()))
        elif KEY_RE.match(name + ':'):
            value = SETTINGS.values.get(name)
            print(show(SETTINGS.get_list(name)) if isinstance(value, list) else SETTINGS.get(name))
        else:
            print(f'settings.py: unknown key or function {name!r}', file=sys.stderr)
            return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
