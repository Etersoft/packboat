#!/usr/bin/python3
"""Lavtomate REST API for the scripts (agents use the lavtomate MCP server instead).

Bugzilla is reached through lavtomate: bugzilla.altlinux.org answers scripts with a JS
"Security check" page (Cap proof of work), lavtomate talks to it with its own credentials.

  lavtomate_api.py login [--ttl 30d]   get an API key with the Kerberos ticket (done by itself on
                                       any call when the key is missing/expired/rejected):
                                       POST /api/auth/api-keys (Negotiate), stored 0600 in KEY_FILE
  lavtomate_api.py status              key prefix and expiry (no request)
  lavtomate_api.py logout              delete the key on the server and locally
  lavtomate_api.py get PATH            GET an API path with the key, print JSON
  lavtomate_api.py bug ID...           summary/status/product of bugs (Bugzilla instance altlinux)

From Python:
  from lavtomate_api import bug, bug_comments
  bug(49730) -> {'id', 'summary', 'status', 'resolution', 'product', 'component', ...}
  bug_comments(49730) -> [{'id', 'count', 'author', 'text', 'creation_time', 'is_private'}]

Writes (comments, status) are NOT done by scripts: with an API key lavtomate requires the
user's confirmation for them, the agents post through MCP after the user's request.
The key is created without a scope (lavtomate scopes list exact paths, unusable per bug id);
a machine key can only read without confirmation. Expired or revoked key is renewed by
itself while there is a Kerberos ticket; without a ticket -> LoginRequired (exit code 3).
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import netlog  # noqa: E402

BASE = os.environ.get('LAVTOMATE_URL', 'https://lavtomate.office.etersoft.ru').rstrip('/')
KEY_FILE = Path(os.environ.get('LAVTOMATE_KEY_FILE') or Path.home() / '.config/alt-packaging-agents/lavtomate-key.json')
BUGZILLA = 'altlinux'  # lavtomate Bugzilla instance of bugzilla.altlinux.org


class LoginRequired(RuntimeError):
    def __init__(self, reason):
        super().__init__(f'{reason}, and no Kerberos ticket to get a new one: kinit '
                         '(then any call logs in by itself)')


def read_key():
    try:
        data = json.loads(KEY_FILE.read_text())
    except (OSError, ValueError):
        raise LoginRequired('no lavtomate API key') from None
    if data.get('expires_at') and data['expires_at'] < time.time():
        raise LoginRequired('lavtomate API key expired')
    return data


def get(path, params=None, timeout=60):
    """GET BASE+path with the API key; JSON answer. A missing, expired or rejected key is
    replaced by itself (login with the Kerberos ticket) once; without a ticket -> LoginRequired."""
    try:
        return _get(path, params, timeout)
    except LoginRequired:
        if subprocess.run(['klist', '-s']).returncode:
            raise
        login('30d')
        return _get(path, params, timeout)


def _get(path, params, timeout):
    key = read_key()['api_key']
    url = BASE + path + ('?' + urllib.parse.urlencode(params) if params else '')
    request = urllib.request.Request(url, headers={'X-API-Key': key, 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            body = reply.read().decode()
            if 'json' not in (reply.headers.get('Content-Type') or ''):
                raise RuntimeError(f'{path}: not JSON (redirect to login?): {body[:120]!r}')
            return json.loads(body)
    except urllib.error.HTTPError as error:
        if error.code in (401, 302, 303):
            raise LoginRequired(f'lavtomate rejected the key ({error.code})') from None
        try:
            message = json.loads(error.read().decode()).get('error')
        except ValueError:
            message = error.reason
        raise RuntimeError(f'{path}: HTTP {error.code}: {message}') from None


def bug(bug_id):
    return get(f'/api/v1/bugzilla/{BUGZILLA}/bugs/{int(bug_id)}')


def bug_comments(bug_id):
    return get(f'/api/v1/bugzilla/{BUGZILLA}/bugs/{int(bug_id)}/comments')['comments']


def negotiate(method, path, payload=None):
    """curl --negotiate (Kerberos ticket of the user) -> (http code, JSON or text)."""
    command = ['curl', '-sS', '--negotiate', '-u', ':', '-X', method, '-w', '\n%{http_code}',
               '-H', 'Accept: application/json']
    if payload is not None:
        command += ['-H', 'Content-Type: application/json', '--data', json.dumps(payload)]
    out = subprocess.run(command + [BASE + path], capture_output=True, text=True, timeout=60)
    body, _, code = out.stdout.rpartition('\n')
    try:
        return int(code), json.loads(body)
    except ValueError:
        return int(code or 0), (body or out.stderr).strip()[:300]


def login(ttl):
    if subprocess.run(['klist', '-s']).returncode:
        raise LoginRequired('no Kerberos ticket')
    code, data = negotiate('POST', '/api/auth/api-keys',
                           {'description': f'alt-packaging-agents scripts ({socket.gethostname()})', 'ttl': ttl})
    if code != 200 or not isinstance(data, dict) or not data.get('api_key'):
        raise RuntimeError(f'key not issued: HTTP {code}: {data}')
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump({'api_key': data['api_key'], 'key_prefix': data['key_prefix'],
                   'expires_at': data.get('expires_at'), 'created_at': int(time.time())}, stream)
    return data


def main():
    netlog.enable()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('login').add_argument('--ttl', default='30d')
    sub.add_parser('status')
    sub.add_parser('logout')
    sub.add_parser('get').add_argument('path')
    sub.add_parser('bug').add_argument('ids', nargs='+', type=int)
    args = parser.parse_args()
    try:
        if args.command == 'login':
            data = login(args.ttl)
            expires = time.strftime('%Y-%m-%d', time.localtime(data['expires_at'])) if data.get('expires_at') else 'never'
            print(f"key {data['key_prefix']}… saved to {KEY_FILE} (expires {expires})")
        elif args.command == 'status':
            data = read_key()
            expires = time.strftime('%Y-%m-%d %H:%M', time.localtime(data['expires_at'])) if data.get('expires_at') else 'never'
            print(f"key {data['key_prefix']}… expires {expires} ({KEY_FILE})")
        elif args.command == 'logout':
            data = read_key()
            code, answer = negotiate('DELETE', f"/api/auth/api-keys/{data['key_prefix']}")
            print(f'server: HTTP {code} {answer}')
            KEY_FILE.unlink()
        elif args.command == 'get':
            print(json.dumps(get(args.path), indent=2, ensure_ascii=False))
        elif args.command == 'bug':
            for bug_id in args.ids:
                row = bug(bug_id)
                print(f"#{row['id']} [{row['status']}{'/' + row['resolution'] if row.get('resolution') else ''}] "
                      f"{row['product']}/{row['component']}: {row['summary']}")
    except LoginRequired as error:
        print(error, file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
