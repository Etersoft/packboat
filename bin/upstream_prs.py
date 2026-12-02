#!/usr/bin/python3
"""Upstream PRs of the review board cards, checked against GitHub.

Cards of review-board.json keep a list "upstream" of fixes worth a PR ({title, project, status, pr}).
reconcile() fills the gaps that agents leave:
  - a fix without "pr" that already has our recent PR on GitHub (same repository, same title, or the
    only PR of ours there for the only open fix of that repository) gets the PR URL and status "pr";
  - every fix with a PR gets "pr_state": open | merged | closed (closed without merge);
  - the PR URL is written once to history/PKG.md of the card's packages.
Our PRs and issues come from the public GitHub search API (author GITHUB_USER of config.local.md, cached
CACHE_TTL seconds; without GITHUB_USER nothing is looked up); issues are only listed on the /prs page;
a GitLab merge request on a card (https://HOST/GROUP/PROJECT/-/merge_requests/N) gets its pr_state from
the public GitLab API of that host (cached an hour); other non-GitHub projects are left as they are.
Our merge requests and issues on the GitLab hosts of GITLAB_ACCOUNTS (HOST:USER, config.local.md) come from
the anonymous API of each host (cached an hour) and are listed on the /prs page next to the GitHub ones.

Dependencies between PRs (one PR needs another one merged first) live in STATE_DIR/manifests/pr-deps.json
{PR URL: {"depends_on": [URL, ...], "note": text}}: set_dep(), and pr_list() shows "depends_on" (with the
states of the PRs) / "needed_by" / "blocked" on the /prs page. A PR is given as its URL or OWNER/REPO#N.

  upstream_prs.py [UPDATE_QUEUE] [--dry-run]
"""

import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'bin'))
import cache  # noqa: E402
import settings  # noqa: E402
import netlog  # noqa: E402
from jsonstore import locked  # noqa: E402

GITHUB_USER = settings.github_user()  # empty: no PR lookups
RECENT_DAYS = 30
# fixes that get no PR of ours: a PR found for the repository is not theirs
NO_PR_STATUSES = ('already-fixed-upstream', 'not-needed', 'archived', 'not-sent', 'declined')
HISTORY = settings.history_dir()


def github_items(force=False):
    """[{kind: pr|issue, repo, number, title, url, state}] of GITHUB_USER's PRs and issues, newest first
    ([] without GITHUB_USER); GitHub search is cached an hour (bin/cache.py 'github-prs'), the old
    list while it fails."""
    if not GITHUB_USER:
        return []
    try:
        return cache.cached('github-prs', GITHUB_USER, _search, refresh=force)
    except cache.Unavailable:
        return []


def gitlab_items(force=False):
    """The same items for our merge requests and issues on the GITLAB_ACCOUNTS hosts."""
    items = []
    for host, user in settings.gitlab_accounts():
        try:
            items += cache.cached('gitlab-prs', f'{host}:{user}', lambda: _search_gitlab(host, user), refresh=force)
        except cache.Unavailable:
            pass
    return items


def our_items(force=False):
    """GitHub and GitLab items of ours, newest first (the /prs page)."""
    return sorted(github_items(force) + gitlab_items(force), key=lambda item: item.get('created', ''), reverse=True)


def our_prs(force=False):
    """[{repo, number, title, url, state}] of GITHUB_USER's GitHub PRs, newest first (card reconcile)."""
    return [item for item in github_items(force) if item.get('kind', 'pr') == 'pr']


def cache_info():
    """PR cache deadline for the UI, using the same file and TTL as our_prs()."""
    if not GITHUB_USER:
        return None
    path = cache.path_of('github-prs', GITHUB_USER)
    has, _, _, _ = cache.status('github-prs', GITHUB_USER)
    if not has:
        return None
    try:
        updated = path.stat().st_mtime
    except OSError:
        return None
    ttl = cache.TTL['github-prs']
    return {'updated_at': updated, 'expires_at': updated + ttl if ttl is not None else None,
            'server_time': time.time()}


def _search():
    prs = []
    for kind in ('pr', 'issue'):
        for page in (1, 2, 3):
            url = (f'https://api.github.com/search/issues?q=is:{kind}+author:{GITHUB_USER}'
                   f'&sort=created&order=desc&per_page=100&page={page}')
            request = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json',
                                                           'User-Agent': 'alt-packaging-agents'})
            with urllib.request.urlopen(request, timeout=30) as response:  # rate limit, network: raises
                items = json.load(response).get('items', [])
            for item in items:
                repo = re.sub(r'^https://api\.github\.com/repos/', '', item['repository_url'])
                merged = (item.get('pull_request') or {}).get('merged_at')
                # an issue closed as fixed is "completed", as won't fix "not_planned"
                state = 'merged' if merged else 'completed' if item.get('state_reason') == 'completed' else item['state']
                prs.append({'kind': kind, 'repo': repo, 'number': item['number'], 'title': item['title'],
                            'url': item['html_url'], 'state': state, 'created': item['created_at'][:16].replace('T', ' '),
                            'updated': item['updated_at'][:16].replace('T', ' '), 'comments': item.get('comments', 0),
                            'draft': item.get('draft', False)})
            if len(items) < 100:
                break
    # the search counts only conversation comments; review comments on the code (often the real feedback)
    # need the PR itself: one request per open PR, inside the same hourly cache
    for pr in prs:
        if pr['state'] != 'open' or pr['kind'] != 'pr':
            continue
        request = urllib.request.Request(f"https://api.github.com/repos/{pr['repo']}/pulls/{pr['url'].rsplit('/', 1)[1]}",
                                         headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'alt-packaging-agents'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                pr['review_comments'] = json.load(response).get('review_comments', 0)
        except Exception:  # rate limit: keep the search answer
            pass
    return prs


def _gitlab_get(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'alt-packaging-agents'})
    with urllib.request.urlopen(request, timeout=30) as response:  # network: raises
        return json.load(response)


def _search_gitlab(host, user):
    # old GitLab (gitlab.eterfund.ru) ignores author_username and lists everybody's items; author_id works everywhere
    users = _gitlab_get(f'https://{host}/api/v4/users?username={urllib.parse.quote(user)}')
    author = f'author_id={users[0]["id"]}' if users else f'author_username={urllib.parse.quote(user)}'
    items = []
    for kind, endpoint in (('pr', 'merge_requests'), ('issue', 'issues')):
        for page in (1, 2, 3):
            # the instance-wide list with scope=all is served anonymously (gitlab.gnome.org, freedesktop, kitware)
            found = _gitlab_get(f'https://{host}/api/v4/{endpoint}?{author}&scope=all'
                                f'&state=all&order_by=created_at&sort=desc&per_page=100&page={page}')
            for item in found:
                if (item.get('author') or {}).get('username', user) != user:
                    continue
                reference = (item.get('references') or {}).get('full', '')
                # old GitLab (gitlab.eterfund.ru) has no "references" and no "/-/" in web_url
                repo = re.split(r'[!#]\d+$', reference)[0] or \
                    re.sub(r'(/-)?/(merge_requests|issues)/\d+$', '', item['web_url']).split(f'{host}/', 1)[-1]
                state = 'merged' if item.get('merged_at') or item['state'] == 'merged' else \
                    'open' if item['state'] in ('opened', 'locked') else item['state']
                items.append({'kind': kind, 'repo': repo, 'number': item['iid'], 'title': item['title'],
                              'url': item['web_url'], 'state': state, 'host': host,
                              'created': item['created_at'][:16].replace('T', ' '),
                              'updated': item['updated_at'][:16].replace('T', ' '),
                              'comments': item.get('user_notes_count', 0), 'draft': item.get('draft', False)})
            if len(found) < 100:
                break
    return items


def pr_list(directory, force=False):
    """Our PRs and issues for the /prs page: each with the ALT packages and tasks it belongs to (cards, history)."""
    prs = [{'kind': 'pr'} | pr for pr in our_items(force)]
    try:
        board = __import__('board_store').read(directory / 'review-board.json')
    except (OSError, ValueError):
        board = {}
    by_url = {}
    for card in board.get('tasks', []):
        for fix in card.get('upstream') or []:
            if fix.get('pr'):
                by_url.setdefault(fix['pr'], []).append({'task': card['task'], 'packages': card_names(card),
                                                         'bugs': fix.get('bugs', [])})
    histories = {}
    for path in HISTORY.glob('*.md'):
        try:
            histories[path.stem] = path.read_text()
        except OSError:
            pass
    for pr in prs:
        cards = by_url.get(pr['url'], [])
        pr['tasks'] = sorted({c['task'] for c in cards})
        pr['bugs'] = sorted({b for c in cards for b in c['bugs']})
        names = {n for c in cards for n in c['packages']}
        names |= {name for name, text in histories.items() if pr['url'] in text}
        pr['packages'] = sorted(names)
    links, by = deps(), {pr['url']: pr for pr in prs}
    brief = lambda url: {k: (by.get(url) or {}).get(k) for k in ('title', 'repo', 'number', 'state')} | {'url': url}
    for pr in prs:
        pr['depends_on'] = [brief(u) for u in (links.get(pr['url']) or {}).get('depends_on', [])]
        pr['needed_by'] = [brief(u) for u, r in links.items() if pr['url'] in r.get('depends_on', [])]
        pr['dep_note'] = (links.get(pr['url']) or {}).get('note', '')
        pr['blocked'] = [d['url'] for d in pr['depends_on'] if d['state'] != 'merged']
    return prs


def pr_url(text):
    """URL of a GitHub PR from its URL or OWNER/REPO#N (None if neither)."""
    text = text.strip()
    match = re.fullmatch(r'https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/?', text) or \
        re.fullmatch(r'([\w.-]+/[\w.-]+)#(\d+)', text)
    return f'https://github.com/{match[1]}/pull/{match[2]}' if match else None


def deps():
    try:
        return json.loads(settings.SETTINGS.pr_deps_file().read_text())
    except (OSError, ValueError):
        return {}


def set_dep(url, on, remove=False, note=None):
    """PR URL depends on PR ON (remove=True drops it); returns the record of URL."""
    url, on = pr_url(url), pr_url(on)
    if not url or not on or url == on:
        raise ValueError('нужны два разных PR: URL или OWNER/REPO#N')
    with locked(settings.SETTINGS.pr_deps_file(), {}) as data:
        record = data.setdefault(url, {'depends_on': []})
        if remove:
            record['depends_on'] = [u for u in record['depends_on'] if u != on]
        elif on not in record['depends_on']:
            if url in transitive(data, on):
                raise ValueError(f'цикл: {on} уже зависит от {url}')
            record['depends_on'].append(on)
        if note is not None:
            record['note'] = note
        if not record['depends_on'] and not record.get('note'):
            data.pop(url)
        return dict(record)


def transitive(data, url, seen=None):
    """Every PR URL depends on, directly or through others."""
    seen = set() if seen is None else seen
    for dep in (data.get(url) or {}).get('depends_on', []):
        if dep not in seen:
            seen.add(dep)
            transitive(data, dep, seen)
    return seen


def card_names(card):
    return [line.split()[0] for line in card.get('packages', []) if line.split()]


def note_history(names, line):
    for name in names:
        path = HISTORY / f'{name}.md'
        try:
            if line.split()[-1] in path.read_text():
                continue  # this PR URL is already there
        except OSError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as stream:
            stream.write(line + '\n')


GITLAB_MR = re.compile(r'https://([^/]+)/(.+?)/-/merge_requests/(\d+)')


def gitlab_mr_state(url):
    """open | merged | closed of a GitLab merge request URL (anonymous API of its host), None when unknown."""
    match = GITLAB_MR.match(url or '')
    if not match:
        return None
    host, project, iid = match.groups()

    def fetch():
        # the list filtered by iid, not .../merge_requests/N: gitlab.gnome.org answers 406 to the single
        # merge request endpoint (its anti-bot front), the list endpoint is served
        api = f'https://{host}/api/v4/projects/{urllib.parse.quote(project, safe="")}/merge_requests?iids[]={iid}'
        request = urllib.request.Request(api, headers={'User-Agent': 'alt-packaging-agents'})
        with urllib.request.urlopen(request, timeout=30) as response:
            found = json.load(response)
        if not found:
            raise cache.Unavailable(f'{url}: no such merge request')
        state = found[0]['state']
        return {'opened': 'open', 'locked': 'open'}.get(state, state)
    try:
        return cache.cached('gitlab-mr', url, fetch)
    except cache.Unavailable:
        return None


def github_repo(project):
    """owner/repo of a GitHub project ("owner/repo", "github.com/owner/repo", URL), else None."""
    project = re.sub(r'^(https?://)?(www\.)?github\.com/', '', (project or '').strip()).rstrip('/')
    return project.lower() if re.fullmatch(r'[\w.-]+/[\w.-]+', project) else None


def reconcile(directory, dry_run=False, force=False):
    prs = our_prs(force)
    by_url = {pr['url']: pr for pr in prs}
    changes = []
    try:
        with locked(directory / 'review-board.json', {'tasks': []}) as board:
            _reconcile(board, prs, by_url, changes, dry_run)
            if dry_run:
                raise DryRun  # an exception inside the lock leaves the file unwritten
    except DryRun:
        pass
    return changes


class DryRun(Exception):
    pass


def _reconcile(board, prs, by_url, changes, dry_run):
    for card in board.get('tasks', []):
        fixes = card.get('upstream') or []
        for fix in fixes:
            if GITLAB_MR.match(fix.get('pr') or ''):
                state = gitlab_mr_state(fix['pr'])
                if state and fix.get('pr_state') != state:
                    fix['pr_state'] = state
                    changes.append(f"#{card['task']} {fix['pr']}: {state}")
                    if not dry_run:  # note_history skips a known URL: every new state is its own line
                        for name in card_names(card):
                            with open(HISTORY / f'{name}.md', 'a') as stream:
                                stream.write(f"- upstream PR «{fix['title']}» {fix['pr']}: {state}\n")
                continue
            repo = github_repo(fix.get('project'))
            if not repo:
                continue
            if not fix.get('pr') and fix.get('status') not in NO_PR_STATUSES:
                # a PR of ours there from the last RECENT_DAYS (older ones are other fixes)
                recent = time.strftime('%Y-%m-%d', time.gmtime(time.time() - RECENT_DAYS * 86400))
                mine = [pr for pr in prs if pr['repo'].lower() == repo and pr.get('created', '') >= recent]
                same = [pr for pr in mine if pr['title'].strip().lower() == fix['title'].strip().lower()]
                open_fixes = [f for f in fixes if github_repo(f.get('project')) == repo and not f.get('pr')
                              and f.get('status') not in NO_PR_STATUSES]
                found = same[0] if same else (mine[0] if len(mine) == 1 and len(open_fixes) == 1 else None)
                if found:
                    fix.update(pr=found['url'], status='pr')
                    changes.append(f"#{card['task']} {fix['title']}: {found['url']}")
            pr = by_url.get(fix.get('pr'))
            if pr and fix.get('pr_state') != pr['state']:
                fix['pr_state'] = pr['state']
                changes.append(f"#{card['task']} {pr['url']}: {pr['state']}")
            if fix.get('pr') and not dry_run:
                note_history(card_names(card), f"- upstream PR «{fix['title']}»: {fix['pr']}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('-')]
    directory = Path(args[0]) if args else settings.require_queue()
    netlog.enable()
    for line in reconcile(directory, '--dry-run' in sys.argv, force=True):
        print(line)


if __name__ == '__main__':
    main()
