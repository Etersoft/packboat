#!/usr/bin/env python3
"""Read tasks, package versions, clone URLs and ACL through python3-module-altrepo.

JSON output; failures exit nonzero, never masquerade as an empty search result.
All requests share the repository disk cache. This command does not change girar.
"""
import argparse
import json
import sys

import cache
import settings
from altrepo_sync import rdb, taskoteka


def query(args):
    if args.command == 'tasks':
        params = {'state': args.state}
        if not args.all_users:
            params['user'] = args.user
        if args.repo:
            params['repo'] = args.repo
        if args.package:
            params['q'] = args.package
        return cache.cached('taskoteka-tasks', json.dumps(params, sort_keys=True),
                            lambda: taskoteka('get', '/tasks', params), stale=False)
    if args.command == 'task':
        return cache.cached('taskoteka-task', str(args.id),
                            lambda: taskoteka('tasks', task_id=args.id), stale=False)
    if args.command == 'acl':
        # The endpoint expects comma-separated names; the installed typed method sends a list.
        params = {'branch': args.repo, 'packages_names': ','.join(args.packages)}
        return cache.cached('altrepo-query', json.dumps(['acl/by_packages', params], sort_keys=True),
                            lambda: rdb('get', '/acl/by_packages', params), stale=False)
    elif args.command == 'package':
        method, params = 'site.source_package_versions', {'name': args.name}
    else:
        method, params = 'package.clone_url', {'name': args.name}
    result = cache.cached('altrepo-query', json.dumps([method, params], sort_keys=True),
                          lambda: rdb(method, **params), stale=False)
    if args.command == 'package' and args.repo:
        found = [row for row in (result or {}).get('versions', []) if row['branch'] == args.repo]
        return {'name': args.name, 'branch': args.repo, 'package_type': 'source',
                'present': bool(found), 'versions': found}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    tasks = commands.add_parser('tasks', help='Task summaries without per-task enrichment')
    users = tasks.add_mutually_exclusive_group()
    users.add_argument('--all-users', action='store_true')
    users.add_argument('--user', default=settings.gitery_user())
    tasks.add_argument('--state', default='ALL')
    tasks.add_argument('--repo')
    tasks.add_argument('--package', help='Taskoteka search query')
    task = commands.add_parser('task')
    task.add_argument('id', type=int)
    task.add_argument('--first-subtask', action='store_true')
    acl = commands.add_parser('acl')
    acl.add_argument('packages', nargs='+')
    acl.add_argument('--repo', default='sisyphus')
    for name in ('package', 'clone-url'):
        command = commands.add_parser(name)
        command.add_argument('name')
        if name == 'package':
            command.add_argument('--repo', help='Check exact source package presence in this branch')
    args = parser.parse_args(argv)
    try:
        result = query(args)
        if args.command == 'task' and args.first_subtask:
            numbers = (result or {}).get('subtasks') or {}
            if not numbers:
                raise ValueError(f'Task {args.id} has no subtasks')
            print(min(numbers, key=int))
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:
        print(f'altrepo: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
