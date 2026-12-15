#!/usr/bin/env python3
"""The main session's address in the Lavtomate agent registry: keep it online and notice its mail.

Lavtomate marks an agent offline when it has not called the agent tools for a while; the session only
calls them when it acts, so between events it dropped offline and peers saw nobody there (lav, 2026-11-26:
«Надо сделать, чтобы регистрация не слетала в offline»). The board watch (board-events.py wait) runs all
the time: it calls heartbeat() every BEAT seconds, which re-registers the stored identity (agent_register
with the same client_session_id keeps the address) and returns the unread count, so a peer's message
wakes the session.

  lavtomate_agent.py register --session ID [--name NAME] [--task TEXT]   store the identity and register
  lavtomate_agent.py heartbeat                                            register again, print unread
  lavtomate_agent.py show

Identity: STATE_DIR/evidence/lavtomate-agent.json. Transport: the Lavtomate MCP endpoint over HTTP
(JSON-RPC tools/call), URL and token of the user's Claude Code config (~/.claude.json mcpServers.lavtomate).
"""
import argparse
import json
import os
import socket
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import settings  # noqa: E402

BEAT = 300  # s: Lavtomate shows an agent online for a few minutes after its last call
ROOT = settings.agents_dir()  # the main session works in the repository of the packaging agents


def identity_path():
    return Path(settings.state_dir()) / 'evidence/lavtomate-agent.json'


def identity():
    try:
        return json.loads(identity_path().read_text())
    except (OSError, ValueError):
        return {}


def endpoint():
    config = json.loads((Path.home() / '.claude.json').read_text())
    server = (config.get('mcpServers') or {}).get('lavtomate') or {}
    if not server.get('url'):
        raise RuntimeError('no lavtomate MCP server in ~/.claude.json')
    return server['url'], (server.get('headers') or {}).get('Authorization', '')


def call(tool, arguments, timeout=30):
    """tools/call TOOL on the Lavtomate MCP server -> the parsed JSON text of the result."""
    url, token = endpoint()
    headers = {'Authorization': token, 'Content-Type': 'application/json',
               'Accept': 'application/json, text/event-stream'}

    def post(body, session=None):
        extra = {'Mcp-Session-Id': session} if session else {}
        request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers | extra)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.headers.get('Mcp-Session-Id'), response.read().decode()

    session, _ = post({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-06-18', 'capabilities': {},
        'clientInfo': {'name': 'packboat-heartbeat', 'version': '1'}}})
    post({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, session)
    _, text = post({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                    'params': {'name': tool, 'arguments': arguments}}, session)
    if text.lstrip().startswith(('event:', 'data:')):  # an SSE reply: the last data line carries the result
        text = [line[5:] for line in text.splitlines() if line.startswith('data:')][-1]
    reply = json.loads(text)
    if 'error' in reply:
        raise RuntimeError(f"{tool}: {reply['error']}")
    content = reply['result'].get('content') or [{}]
    return json.loads(content[0].get('text') or '{}')


def register(me):
    return call('agent_register', {k: v for k, v in {
        'client': me.get('client', 'claude'), 'client_session_id': me.get('session'), 'machine': me.get('machine'),
        'project': me.get('project'), 'cwd': me.get('cwd'), 'name': me.get('name'), 'task': me.get('task')}.items() if v})


def heartbeat(agent=None):
    """Re-register the stored identity; -> (name, unread messages) or None without an identity."""
    # Codex has no Claude SessionStart hook. Keep its thread separate from the shared Claude identity.
    if agent and agent.strip() and agent.split()[0].lower() == 'codex':
        me = dict(client='codex', session=os.environ.get('CODEX_THREAD_ID'),
                  machine=socket.gethostname().split('.')[0], project=ROOT.name, cwd=str(ROOT),
                  task='Packboat main session: ALT packaging board')
    else:
        me = identity()
    if not me.get('session'):
        return None
    name = register(me).get('name') or me.get('name')
    rows = call('agent_list', {'q': name}).get('agents') or []
    row = next((r for r in rows if r.get('name') == name), {})
    return name, int(row.get('unread') or 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    reg = sub.add_parser('register')
    reg.add_argument('--session', required=True, help='client_session_id (the Claude Code session id)')
    reg.add_argument('--name')
    reg.add_argument('--task', default='Packboat main session: ALT packaging board')
    sub.add_parser('heartbeat')
    sub.add_parser('show')
    args = parser.parse_args()
    if args.command == 'register':
        me = {'session': args.session, 'machine': socket.gethostname().split('.')[0], 'project': ROOT.name,
              'cwd': str(ROOT), 'task': args.task, **({'name': args.name} if args.name else {})}
        me['name'] = register(me).get('name') or me.get('name')
        path = identity_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(me, ensure_ascii=False, indent=2) + '\n')
        print(me['name'])
    elif args.command == 'heartbeat':
        beat = heartbeat()
        if not beat:
            sys.exit(f'no identity: lavtomate_agent.py register --session ID ({identity_path()})')
        print(f'{beat[0]}: {beat[1]} unread')
    else:
        print(json.dumps(identity(), ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
