"""Per-patch PR proposals from the packaging spec; never publish anything."""
from pathlib import Path
import copy
import re
import subprocess

ALT_MAIL = re.compile(r'@(altlinux\.(org|ru)|basealt\.ru|etersoft\.ru)', re.I)
COMMIT_URL = re.compile(r'https?://\S+/commit/[0-9a-f]{7,40}')


def patch_origin(text):
    """('alt'|'upstream'|'foreign'|'', reference) from a patch header: not for upstream, a backport of upstream,
    a format-patch by a non-ALT author, ours."""
    head = text.split('\n---\n', 1)[0][:4000]
    if re.search(r'Upstream-Status:\s*(Inappropriate|Denied)|^Forwarded:\s*not-needed|^Origin:\s*vendor', head, re.I | re.M):
        return 'alt', 'marked not for upstream in the header'
    commit = COMMIT_URL.search(head)
    if commit or re.search(r'Upstream-Status:\s*(Backport|Accepted)|^Origin:\s*(upstream|backport)', head, re.I | re.M):
        return 'upstream', commit[0] if commit else ''
    author = re.search(r'^From:\s*(.+)$', head, re.M)
    if re.match(r'From [0-9a-f]{40} ', head) and author and not ALT_MAIL.search(author[1]):
        return 'foreign', author[1].strip()  # someone else's patch (Debian, Fedora...), not necessarily upstream
    return '', ''


def git(directory, *args):
    result = subprocess.run(['git', '-C', str(directory), *args], capture_output=True, text=True, errors='replace', timeout=30)
    return result.stdout if result.returncode == 0 else ''


def spec_expander(text):
    """Expand %name, %version, %release and simple %define/%global macros of a spec."""
    macros = dict(re.findall(r'^%(?:define|global)\s+(\w+)\s+(\S+)', text, re.M))
    macros.update({k.lower(): v for k, v in re.findall(r'^(Name|Version|Release):\s*(\S+)', text, re.M | re.I)})
    def expand(value):
        for _ in range(4):
            value = re.sub(r'%\{?(\w+)\}?', lambda m: macros.get(m[1], m[0]), value)
        return value
    return expand


FORGE = re.compile(r'https?://(?:github\.com|gitlab\.[^/]+|codeberg\.org|git\.sr\.ht|bitbucket\.org|salsa\.debian\.org|invent\.kde\.org)/[^/\s]+/[^/\s#?]+', re.I)


def upstream_project(text, expand):
    """Where a patch goes: Vcs:, else a forge Url:, else the forge of Source-url, else Url: (homepage)."""
    fields = {key.lower(): expand(value) for key, value in re.findall(r'^(Vcs|Url):\s*(\S+)', text, re.M | re.I)}
    sources = [expand(u) for u in re.findall(r'^#\s*Source\d*-url:\s*(\S+)', text, re.M | re.I)]
    for candidate in [fields.get('vcs', ''), fields.get('url', ''), *sources]:
        if match := FORGE.match(candidate):
            return match[0].removesuffix('.git')
    return (fields.get('vcs') or fields.get('url') or '').rstrip('/')


def sync_card(card):
    changed = False
    for directory in card.get('dirs') or []:
        name = Path(directory).name
        if not Path(directory, '.git').exists():
            continue
        line = next((p for p in card.get('packages', []) if p.split()[0] == name), '')
        target = line.split('->')[-1].strip() if '->' in line else ''
        revision = git(directory, 'rev-parse', '-q', '--verify', target + '^{commit}').strip() if target else ''
        if not revision and '-' in target:
            version, _, release = target.rpartition('-')
            for commit in git(directory, 'log', '-50', '--format=%H', '--', '*.spec').splitlines():
                paths = [p for p in git(directory, 'ls-tree', '-r', '--name-only', commit).splitlines() if p.endswith('.spec') and (p.count('/') == 0 or p.startswith('.gear/'))]
                if any(re.search(r'^Version:\s*' + re.escape(version) + r'\s*$', git(directory, 'show', f'{commit}:{p}'), re.M | re.I)
                       and re.search(r'^Release:\s*' + re.escape(release) + r'\s*$', git(directory, 'show', f'{commit}:{p}'), re.M | re.I)
                       for p in paths):
                    revision = commit
                    break
        if not revision:
            revision = 'HEAD'
        revision = git(directory, 'rev-parse', '--verify', revision + '^{commit}').strip()
        if not re.fullmatch(r'[0-9a-f]{40,64}', revision):
            continue
        tree = git(directory, 'ls-tree', '-r', '--name-only', revision).splitlines()
        for spec in [p for p in tree if p.endswith('.spec') and (p.count('/') == 0 or p.startswith('.gear/'))]:
            text = git(directory, 'show', f'{revision}:{spec}')
            expand = spec_expander(text)
            project = upstream_project(text, expand)
            for patch in re.findall(r'^Patch\d*:\s*(\S+)', text, re.M | re.I):
                filename = Path(expand(patch)).name
                paths = [p for p in tree if Path(p).name == filename]
                path = paths[0] if len(paths) == 1 else filename
                entries = card.setdefault('upstream', [])
                existing = next((e for e in entries if e.get('patch') == path or filename in e.get('title', '')), None)
                origin, reference = patch_origin(git(directory, 'show', f'{revision}:{path}'))
                if origin in ('alt', 'upstream') and not (existing and (existing.get('pr') or existing.get('by')
                                                                        or existing.get('status', 'proposed') != 'proposed')):
                    # taken from upstream or not for it: nothing to propose (mailman3 #439460)
                    if origin == 'upstream' and not existing:
                        existing = {'title': f'{name}: {filename}', 'patch': path, 'package': name, 'project': project, 'bugs': []}
                        entries.append(existing)
                    if origin == 'upstream':
                        existing.update(status='upstream', by='upstream', note=f'backport: {reference}' if reference else 'backport')
                        existing.update(patch_revision=revision, patch_directory=directory)
                        changed = True
                    elif existing:
                        entries.remove(existing)
                        changed = True
                    continue
                if existing:
                    if project and not existing.get('pr') and existing.get('project') != project:
                        existing['project'] = project
                        changed = True
                    if existing.get('patch') != path:
                        existing['patch'] = path
                        existing.update(patch_revision=revision, patch_directory=directory)
                        changed = True
                    # a rework rewrites the patch: follow the release until a PR pins what was sent
                    if not existing.get('pr') and existing.get('patch_revision') != revision:
                        existing.update(patch_revision=revision, patch_directory=directory)
                        changed = True
                    continue
                entries.append({'title': f'{name}: {filename}', 'patch': path, 'package': name,
                                'patch_revision': revision, 'patch_directory': directory,
                                'project': project, 'status': 'proposed', 'bugs': []})
                changed = True
    return changed


def gear_diff(directory, revision, filename):
    """A patch made by a `diff: OLD NEW [exclude=GLOB] [name=NAME]` rule of .gear/rules: (rule, diff) or None."""
    rules = git(directory, 'show', f'{revision}:.gear/rules')
    spec = next((p for p in git(directory, 'ls-tree', '-r', '--name-only', revision).splitlines()
                 if p.endswith('.spec') and (p.count('/') == 0 or p.startswith('.gear/'))), '')
    macro = spec_expander(git(directory, 'show', f'{revision}:{spec}') if spec else '')
    def expand(value):
        return re.sub(r'@(\w+)@', lambda m: macro('%' + m[1]), value)
    for rule in re.findall(r'^diff:\s*(.+)$', rules, re.M):
        words = rule.split()
        options = dict(w.split('=', 1) for w in words[2:] if '=' in w)
        name = expand(options.get('name', '@name@-@version@-@release@.patch'))
        if len(words) < 2 or name != filename:
            continue
        def commit(ref):
            """A ref of the repository, or a tag kept only in .gear/tags (gear-store-tags)."""
            if ref.startswith('-') or git(directory, 'rev-parse', '-q', '--verify', '--end-of-options', ref + '^{commit}').strip():
                return ref
            stored = re.search(r'^(\w+) ' + re.escape(ref) + '$', git(directory, 'show', f'{revision}:.gear/tags/list'), re.M)
            target = stored and re.match(r'object (\w+)', git(directory, 'show', f'{revision}:.gear/tags/{stored[1]}'))
            return target[1] if target else ref
        def tree(word):
            ref, _, sub = expand(word).rpartition(':') if ':' in word else (revision, '', word)
            return f"{commit(ref) if ref else revision}:{'' if sub in ('', '.') else sub}"
        excludes = [f':(exclude,glob){g}' for k, g in (w.split('=', 1) for w in words[2:] if '=' in w) if k == 'exclude']
        old, new = tree(words[0]), tree(words[1])
        if old.startswith('-') or new.startswith('-'):  # a rule word must never become a git option
            return None
        return rule, git(directory, 'diff', '--end-of-options', old, new, '--', '.', *excludes)
    return None


def read_patch(card, index):
    """Read the proposal's pinned Git blob, never an arbitrary working-tree file."""
    fixes = card.get('upstream') or []
    if not 0 <= index < len(fixes):
        return 404, 'Нет такого исправления.\n'
    fix = fixes[index]
    if not fix.get('patch_revision'):
        card = copy.deepcopy(card)
        sync_card(card)
        fix = card['upstream'][index]
    directory, revision, path = (fix.get(key, '') for key in ('patch_directory', 'patch_revision', 'patch'))
    if (directory not in (card.get('dirs') or []) or not re.fullmatch(r'[0-9a-f]{40,64}', revision)
            or not path or Path(path).is_absolute() or '..' in Path(path).parts):
        return 404, 'Исходный патч не привязан к предложению.\n'
    obj = f'{revision}:{path}'
    if git(directory, 'cat-file', '-t', obj).strip() != 'blob':
        generated = gear_diff(directory, revision, Path(path).name)
        if generated is None:
            return 404, 'Патч отсутствует в сохранённой ревизии.\n'
        return 200, f'Патч: {path} (правило .gear/rules: {generated[0]})\nКоммит: {revision}\n\n{generated[1]}'
    size = git(directory, 'cat-file', '-s', obj).strip()
    if not size.isdigit() or int(size) > 2 * 1024 * 1024:
        return 413, 'Патч слишком большой для просмотра (лимит 2 МиБ).\n'
    result = subprocess.run(['git', '-C', directory, 'show', obj], capture_output=True,
                            text=True, errors='replace', timeout=30)
    if result.returncode:
        return 404, 'Не удалось прочитать патч из сохранённой ревизии.\n'
    return 200, f'Патч: {path}\nКоммит: {revision}\n\n{result.stdout}'
