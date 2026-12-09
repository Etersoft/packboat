#!/usr/bin/python3
"""Repology for scripts and agents: package names and versions across distributions (python3-module-repology-client).

  repology.py names NAME... [--distro fedora,debian,...|--all] [--project P] [--json]
      how our Sisyphus package NAME is called in other distributions (source package, version, repository);
      not in ALT yet - --project with the Repology project name (usually the upstream name)
  repology.py alt NAME... --repo fedora|debian|ubuntu|arch|aur|rosa|gentoo|opensuse|nix|REPO [--binary] [--json]
      the Sisyphus source package for a package of another distribution (a BuildRequires of a Fedora
      spec, a Debian Build-Depends, an Arch makedepends): python3-foo (fedora) -> python3-module-foo
  repology.py newest NAME... [--json]       newest upstream versions known to Repology and ours in Sisyphus
  repology.py outdated [--maintainer M] [--json]
      our Sisyphus packages Repology considers outdated (M: NICK or NICK@altlinux.org, default - us)

Python: names(), alt(), newest(), outdated(), packages(). Answers are cached for a day (bin/cache.py
'repology', --refresh asks again; while Repology fails the last answer is used). Repology data is noisy: a project can
join neighbouring packages (certbot + acme), so names are chosen by name match and a guess is flagged
(exact: False). Requests go to the netlog.

Repology's terms (https://repology.org/api, read 2026-12-09): at most 1 request a second; more than 1000 requests
a day are bulk use (a database dump is advised), and such clients MUST send a custom User-Agent with a link to their
source code repository with an accessible issue tracker; others are blocked. The library's «Mozilla/5.0 (compatible;
repology-client...)» got us banned (2026-11-29). The link is the setting REPOLOGY_CONTACT (https://...); without it
Repology is not asked and only cached answers are used. The pace and a daily cap (DAILY_CAP) are kept across all
processes (board, agents, CLI) by a lock file.
REPOLOGY_PROXY (socks5://HOST:PORT, http://HOST:PORT) sends the requests through a proxy.
"""

import argparse
import asyncio
import atexit
import fcntl
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cache  # noqa: E402
import netlog  # noqa: E402

ALT_REPO = 'altsisyphus'
# distro families shown by default and their repository for `alt --repo FAMILY`
import settings  # noqa: E402
# the distributions we follow (settings DISTROS, comma-separated); names/fetch show these by default
DISTROS = tuple(re.split(r'[\s,]+', (settings.get('DISTROS') or 'fedora aur arch rosa ubuntu debian').strip()))
FAMILY_REPO = {'fedora': 'fedora_rawhide', 'debian': 'debian_unstable', 'ubuntu': 'debian_unstable',
               'arch': 'arch', 'aur': 'aur', 'rosa': 'rosa_13', 'gentoo': 'gentoo',
               'opensuse': 'opensuse_tumbleweed', 'nix': 'nix_unstable', 'alpine': 'alpine_edge',
               'freebsd': 'freebsd', 'mageia': 'mageia_cauldron', 'openmandriva': 'openmandriva_cooker'}
PREFIXES = ('python3-module-', 'python3-', 'python-', 'py3-', 'perl-', 'ruby-', 'rubygem-', 'node-', 'nodejs-',
            'golang-', 'rust-', 'php-', 'php8-', 'lib')
STALE = ('legacy', 'ignored', 'noscheme', 'incorrect', 'untrusted')
refresh = False
_loop = None
_lock = threading.Lock()
PACE = 1.25  # seconds between requests of all our processes (Repology: at most 1 request a second)
DAILY_CAP = 900  # requests a day of all our processes (Repology: more than 1000 is bulk use)


def contact():
    """REPOLOGY_CONTACT when it is a link (the terms want a source repository with an issue tracker), else ''."""
    value = (settings.get('REPOLOGY_CONTACT') or '').strip()
    return value if value.startswith(('https://', 'http://')) else ''


def user_agent():
    return f'packboat-repology/1.0 (ALT Linux Sisyphus packaging assistant; +{contact()})'


def _pace():
    """Wait for our turn: one request per PACE seconds over every process sharing the cache."""
    path = cache.path_of('repology', 'pace').with_name('.pace')
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a+') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            last, day, count = f.read().split()
            last, count = float(last), int(count)
        except ValueError:
            last, day, count = 0, '', 0
        today = time.strftime('%Y-%m-%d')
        count = count if day == today else 0
        if count >= DAILY_CAP:
            raise RuntimeError(f'repology: {DAILY_CAP} requests today already, the rest waits for tomorrow')
        wait = last + PACE - time.time()
        if wait > 0:
            time.sleep(min(wait, PACE))
        f.seek(0)
        f.truncate()
        f.write(f'{time.time()} {today} {count + 1}\n')


def _run(coroutine, timeout=180):  # a worker's command runner kills longer waits
    """Run COROUTINE in one background event loop: the client's rate limiter is bound to a single loop."""
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True).start()
            atexit.register(_loop.call_soon_threadsafe, _loop.stop)
    return asyncio.run_coroutine_threadsafe(coroutine, _loop).result(timeout)


def _connector():
    """A connector through REPOLOGY_PROXY (socks5://, http://), None - directly."""
    proxy = (settings.get('REPOLOGY_PROXY') or '').strip()
    if not proxy:
        return None
    from aiohttp_socks import ProxyConnector
    return ProxyConnector.from_url(proxy, rdns=True)


async def _call(function, *args, **kwargs):
    import aiohttp

    trace = aiohttp.TraceConfig()

    async def start(session, context, params):
        await asyncio.to_thread(_pace)
        context.started = time.monotonic()

    async def end(session, context, params):
        netlog.record('repology', str(params.url), context.started, params.response.status)

    trace.on_request_start.append(start)
    trace.on_request_end.append(end)
    async with aiohttp.ClientSession(headers={'user-agent': user_agent()}, timeout=aiohttp.ClientTimeout(total=60),
                                     trace_configs=[trace], connector=_connector()) as session:
        return await function(*args, session=session, **kwargs)


def _client():
    try:
        import repology_client
        return repology_client
    except ImportError:
        sys.exit('needs python3-module-repology-client (epm install python3-module-repology-client)')


# Repology rebuilds its data about once a day. «Not in Repology» seldom changes: kept a week (a third of the
# answers were empty and asked again every day, 2026-11-28)
EMPTY_TTL = 7 * cache.DAY
# only what our readers use (names, best, newest, outdated, distro_sources): summary/licenses/categories of
# hundreds of repositories made the cache 43 MB, read whole on every lookup
FIELDS = ('repo', 'subrepo', 'srcname', 'binname', 'visiblename', 'version', 'origversion', 'status', 'maintainers')


def _cached(key, compute):
    has, value, fresh, _ = cache.status('repology', key)
    ttl = EMPTY_TTL if has and value == [] else ...
    if not contact() and not (fresh and not refresh):
        if has:
            return value
        raise cache.Unavailable('repology: REPOLOGY_CONTACT is not a link (Repology terms need our source '
                                'repository in the User-Agent), only cached answers are used')
    return cache.cached('repology', key, compute, refresh=refresh, ttl=ttl)


def _dump(packages):
    return [{k: v for k, v in p.model_dump().items() if k in FIELDS} for p in packages]


def _known(key):
    """The cached answer for KEY of any age, or None."""
    has, value, _, _ = cache.status('repology', key)
    return value if has else None


def by_package(repo, name, binary=False):
    """Packages of the Repology project that has NAME in REPO ([] when there is none)."""
    client = _client()
    from repology_client.exceptions.resolve import ProjectNotFound
    from repology_client.types import ResolvePackageType

    def compute():
        try:
            return _dump(_run(_call(client.resolve_package, repo, name,
                                    ResolvePackageType.BINARY if binary else ResolvePackageType.SOURCE)))
        except ProjectNotFound:
            return []
    return _cached(f'by-{repo}-{"bin" if binary else "src"}-{name}', compute)


def by_project(project):
    """Packages of the Repology PROJECT ([] when there is none)."""
    client = _client()
    import aiohttp
    from repology_client.exceptions import EmptyResponse

    def compute():
        try:
            return _dump(_run(_call(client.get_packages, project)))
        except (EmptyResponse, aiohttp.ClientResponseError):
            return []
    return _cached(f'project-{project}', compute)


def packages(name, project=None):
    """(how, packages) for our package NAME: by its Sisyphus srcname, else NAME/PROJECT as the project name."""
    if project:
        return f'project {project}', by_project(project)
    # a package Repology already knew by its Sisyphus srcname: that answer is the whole project, the second lookup
    # by project name only repeated it (half of all requests, 2026-11-28)
    if _known(f'by-{ALT_REPO}-src-{name}'):
        found = by_package(ALT_REPO, name)
        if found:
            return 'Sisyphus srcname', found
    # otherwise both lookups at once (lav 2026-11-26: the Sisyphus srcname lookup timed out before the project one
    # started); the srcname answer wins, the project one is used when it is empty or failed
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as pool:
        ours, theirs = pool.submit(by_package, ALT_REPO, name), pool.submit(by_project, name.lower())
        try:
            found = ours.result()
        except cache.Unavailable as error:
            found, failed = [], error
        else:
            failed = None
        if found:
            return 'Sisyphus srcname', found
        try:
            found = theirs.result()
        except cache.Unavailable:
            if failed:
                raise failed
            raise
    return (f'project {name.lower()}', found) if found else ('not found', [])


def family(repo):
    for name in (*DISTROS, *FAMILY_REPO):
        if repo == name or repo.startswith(name + '_'):
            return name
    return repo.split('_')[0]


def repo_rank(repo):
    """Newer repositories rank higher: rawhide/unstable/devel, then by the numbers in the name."""
    if repo.endswith(('_rawhide', '_unstable', '_devel', '_cauldron', '_cooker', '_tumbleweed', '_edge')):
        return (2, ())
    if repo.endswith(('_proposed', '_testing', '_backports', '_updates')) or '_testing_' in repo:
        return (0, ())  # staging repositories: only when nothing else has the package
    numbers = [int(n) for n in re.findall(r'\d+', repo)]
    if repo.startswith('rosa_') and numbers and numbers[0] < 1000:  # ROSA 13 came after 2023.1
        numbers[0] += 3000
    return (1, tuple(numbers))


def normalize(name):
    name = name.lower()
    for prefix in PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return re.sub(r'[-_.+]+', '', name)


def best(packages, wanted, families=None):
    """{family: {srcname, version, repo, exact}} - per distro family the package matching WANTED names best."""
    found = {}
    for package in packages:
        distro = family(package['repo'])
        src = package.get('srcname') or package.get('binname')
        if not src or (families and distro not in families):
            continue
        exact = normalize(src) in wanted or normalize(package.get('binname') or '') in wanted
        score = (exact, not re.search(r'-(git|bin|svn|hg|nightly)$', src), repo_rank(package['repo']),
                 package.get('status') not in STALE)
        if distro not in found or score > found[distro][0]:
            found[distro] = (score, {'srcname': src, 'version': package.get('origversion') or package['version'],
                                     'repo': package['repo'], 'exact': exact})
    return {distro: value for distro, (score, value) in found.items()}


def names(name, project=None, families=DISTROS):
    """(how, {family: {srcname, version, repo, exact}}) for our package NAME; families=None - all."""
    how, found = packages(name, project)
    return how, best(found, {normalize(name)}, families)


def alt(name, repo, binary=False):
    """Sisyphus source packages for package NAME of REPO (family name or Repology repo), best match first."""
    def ours(found):
        return sorted({p['srcname'] for p in found if p['repo'] == ALT_REPO and p.get('srcname')},
                      key=lambda src: (normalize(src) != normalize(name), src))

    found = ours(by_package(FAMILY_REPO.get(repo, repo), name, binary))
    if found:
        return found
    # Repology may keep the other distro's package in a project without us (Debian yarl vs python:yarl):
    # try the project names derived from NAME
    base = re.sub(r'^(python3?-|py3-|perl-|ruby-|rubygem-|node-|nodejs-|golang-|rust-)', '', name.lower())
    base = re.sub(r'(-dev|-devel|-perl|-doc)$', '', base)
    kind = next((k for prefix, k in (('py', 'python'), ('perl', 'perl'), ('ruby', 'ruby'), ('rubygem', 'ruby'),
                                     ('node', 'node'), ('golang', 'go'), ('rust', 'rust'))
                 if name.lower().startswith(prefix)), None)
    for project in dict.fromkeys([f'{kind}:{base}', base] if kind else [base, f'python:{base}']):
        found = ours(by_project(project))
        if found:
            return found
    return []


def newest(name, project=None):
    """{'how', 'newest': [versions], 'sisyphus': version|None, 'status'} for our package NAME."""
    how, found = packages(name, project)
    ours = [p for p in found if p['repo'] == ALT_REPO and p.get('srcname') == name] or \
           [p for p in found if p['repo'] == ALT_REPO]
    return {'how': how, 'newest': sorted({p['version'] for p in found if p.get('status') == 'newest'}),
            'sisyphus': ours[0]['version'] if ours else None, 'status': ours[0]['status'] if ours else None}


def outdated(maintainer):
    """{srcname: {'sisyphus', 'newest'}} - our outdated Sisyphus packages by Repology."""
    client = _client()

    def compute():
        projects = _run(_call(client.get_projects, count=5000, maintainer=maintainer, inrepo=ALT_REPO, outdated='1'))
        return {project: _dump(found) for project, found in projects.items()}
    result = {}
    for project, found in _cached(f'outdated-{maintainer}', compute).items():
        newest_versions = sorted({p['version'] for p in found if p.get('status') == 'newest'})
        for p in found:
            if p['repo'] == ALT_REPO and p.get('status') == 'outdated' and maintainer in (p.get('maintainers') or []):
                result[p.get('srcname') or project] = {'sisyphus': p['version'], 'newest': newest_versions,
                                                       'project': project}
    return result


def main():
    global refresh
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--refresh', action='store_true', help='ask Repology again, ignoring the cache')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('names')
    p.add_argument('names', nargs='+')
    p.add_argument('--project')
    group = p.add_mutually_exclusive_group()
    group.add_argument('--distro', help='comma-separated families (default: ' + ','.join(DISTROS) + ')')
    group.add_argument('--all', action='store_true', help='every distribution Repology knows')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('alt')
    p.add_argument('names', nargs='+')
    p.add_argument('--repo', required=True)
    p.add_argument('--binary', action='store_true', help='NAME is a binary package name')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('newest')
    p.add_argument('names', nargs='+')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('outdated')
    p.add_argument('--maintainer')
    p.add_argument('--json', action='store_true')
    args = parser.parse_args()
    refresh = args.refresh

    if args.command == 'names':
        families = None if args.all else tuple(d.strip() for d in (args.distro or ','.join(DISTROS)).split(','))
        result = {}
        for name in args.names:
            how, found = names(name, args.project, families)
            result[name] = {'how': how, 'distros': found}
            if args.json:
                continue
            print(f'{name}: Repology by {how}')
            for distro in families or sorted(found):
                d = found.get(distro)
                print(f'  {distro:12} ' + (f"{d['srcname']} {d['version']} ({d['repo']})"
                                           + ('' if d['exact'] else '  [same project, name differs: check]')
                                           if d else '-'))
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'alt':
        result = {name: alt(name, args.repo, args.binary) for name in args.names}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        for name, found in result.items() if not args.json else ():
            print(f"{name} ({args.repo}) -> " + (' '.join(found) if found else 'not in Sisyphus (by Repology)'))
    elif args.command == 'newest':
        result = {name: newest(name) for name in args.names}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        for name, r in result.items() if not args.json else ():
            print(f"{name}: Sisyphus {r['sisyphus'] or '-'} ({r['status'] or r['how']}), "
                  f"newest {', '.join(r['newest']) or '-'}")
    else:
        import settings
        maintainer = args.maintainer or settings.SETTINGS.nick()
        maintainer = maintainer if '@' in maintainer else f'{maintainer}@altlinux.org'
        result = outdated(maintainer)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        for name, r in sorted(result.items()) if not args.json else ():
            print(f"{name} {r['sisyphus']} -> {', '.join(r['newest'])}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
