"""Per-patch PR proposals from the packaging spec; never publish anything."""
from pathlib import Path
import copy
import re
import subprocess


def git(directory, *args):
    result = subprocess.run(['git', '-C', str(directory), *args], capture_output=True, text=True, errors='replace', timeout=30)
    return result.stdout if result.returncode == 0 else ''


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
            macros = dict(re.findall(r'^%(?:define|global)\s+(\w+)\s+(\S+)', text, re.M))
            macros.update({k.lower(): v for k, v in re.findall(r'^(Name|Version|Release):\s*(\S+)', text, re.M | re.I)})
            def expand(value):
                for _ in range(4):
                    value = re.sub(r'%\{?(\w+)\}?', lambda m: macros.get(m[1], m[0]), value)
                return value
            url = re.search(r'^Url:\s*(\S+)', text, re.M | re.I)
            project = expand(url[1]).rstrip('/') if url else ''
            for patch in re.findall(r'^Patch\d*:\s*(\S+)', text, re.M | re.I):
                filename = Path(expand(patch)).name
                paths = [p for p in tree if Path(p).name == filename]
                path = paths[0] if len(paths) == 1 else filename
                entries = card.setdefault('upstream', [])
                existing = next((e for e in entries if e.get('patch') == path or filename in e.get('title', '')), None)
                if existing:
                    if existing.get('patch') != path:
                        existing['patch'] = path
                        existing.update(patch_revision=revision, patch_directory=directory)
                        changed = True
                    if not existing.get('patch_revision'):
                        existing.update(patch_revision=revision, patch_directory=directory)
                        changed = True
                    continue
                entries.append({'title': f'{name}: {filename}', 'patch': path, 'package': name,
                                'patch_revision': revision, 'patch_directory': directory,
                                'project': project, 'status': 'proposed', 'bugs': []})
                changed = True
    return changed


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
        return 404, 'Патч отсутствует в сохранённой ревизии.\n'
    size = git(directory, 'cat-file', '-s', obj).strip()
    if not size.isdigit() or int(size) > 2 * 1024 * 1024:
        return 413, 'Патч слишком большой для просмотра (лимит 2 МиБ).\n'
    result = subprocess.run(['git', '-C', directory, 'show', obj], capture_output=True,
                            text=True, errors='replace', timeout=30)
    if result.returncode:
        return 404, 'Не удалось прочитать патч из сохранённой ревизии.\n'
    return 200, f'Патч: {path}\nКоммит: {revision}\n\n{result.stdout}'
