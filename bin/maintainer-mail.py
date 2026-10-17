#!/usr/bin/python3
"""Letters to ALT maintainers with a fixed subject tag, and their replies picked up automatically.

Usage:
  maintainer-mail.py subject PKG TEXT        the subject to send with: "[alt-pkg] PKG: TEXT"
  maintainer-mail.py sent PKG --to ADDR --subject S [--task N] [--bug N]
                                             record a sent letter (after mail_send was confirmed)
  maintainer-mail.py poll [--dry-run]        new replies -> STATE_DIR/manifests/maintainer-mail.json, history/PKG.md
                                             and a board question «Ответ сопровождающего» (the board runs it
                                             every 10 min)
  maintainer-mail.py list [--json]

Bugzilla stays the first channel (docs/rules.md «Связь с сопровождающими»); a letter is the fallback.
Letters go through lavtomate `mail_send` from mailbox Etersoft with from "Vitaly Lipatov <lav@altlinux.ru>"
and the subject made by `subject`: replies keep the tag ("Re: [alt-pkg] PKG: ..."), so `poll` finds them
in INBOX of that mailbox through the lavtomate REST API (read only, no confirmation needed).
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import jsonstore  # noqa: E402
import settings  # noqa: E402

TAG = '[alt-pkg]'
MAILBOX = 'Etersoft'
FROM = 'Vitaly Lipatov <lav@altlinux.ru>'
OURS = re.compile(r'lav@(altlinux|etersoft|basealt)\.(ru|org)', re.I)
STORE = settings.state_dir() / 'manifests/maintainer-mail.json'
SUBJECT_PACKAGE = re.compile(r'\[alt-pkg\]\s*([^\s:]+)\s*:', re.I)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def subject(package, text):
    return f'{TAG} {package}: {text}'


def history(package, line):
    path = settings.history_dir() / f'{package}.md'
    if path.parent.is_dir():
        with open(path, 'a') as stream:
            stream.write(line.rstrip() + '\n')


def client():
    from lavtomate_api import Client, DESCRIPTION
    return Client(ttl='30d', description=DESCRIPTION)


def reply_text(body):
    """The reply without the quoted lines (answers may be inline), the attribution line and the signature."""
    lines = []
    for line in (body or '').replace('\r\n', '\n').split('\n'):
        if re.match(r'^-- ?$', line):
            break
        if line.startswith('>'):
            if lines and lines[-1] != '[…]':
                lines.append('[…]')
            continue
        if re.match(r'^(On .* wrote:|.*пишет:|.*написал\(а\)?:)\s*$', line):
            continue
        lines.append(line)
    text = '\n'.join(lines).strip()
    return re.sub(r'(\n?\[…\])+$', '', re.sub(r'\n{3,}', '\n\n', text)).strip()[:4000]


def poll(dry_run=False):
    api = client()
    criteria = quote('SUBJECT alt-pkg')
    found = api.get(f'/api/v1/mail/{MAILBOX}/messages?criteria={criteria}&limit=50').get('messages', [])
    new = []
    with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
        seen = set(data.setdefault('seen', []))
        for message in found:
            uid = message.get('uid')
            if uid in seen or OURS.search(message.get('from') or '') or TAG not in (message.get('subject') or '').lower():
                continue
            full = api.get(f'/api/v1/mail/{MAILBOX}/messages/{uid}')
            match = SUBJECT_PACKAGE.search(full.get('subject') or '')
            package = match[1] if match else ''
            letter = next((x for x in reversed(data.setdefault('letters', []))
                           if x.get('package') == package), None)
            reply = {'uid': uid, 'from': full.get('from'), 'date': full.get('date'), 'subject': full.get('subject'),
                     'message_id': full.get('message_id'), 'text': reply_text(full.get('body_text')), 'package': package,
                     'task': (letter or {}).get('task'), 'picked_at': now()}
            new.append(reply)
            if dry_run:
                continue
            seen.add(uid)
            if letter is not None:
                letter.setdefault('replies', []).append(reply)
            else:
                data['letters'].append({'package': package, 'subject': full.get('subject'), 'to': full.get('from'),
                                        'sent_at': None, 'replies': [reply]})
        data['seen'] = sorted(seen)
    for reply in new:
        if dry_run:
            continue
        if reply['package']:
            history(reply['package'], f"- Ответ на письмо от {reply['from']} ({reply['date']}, «{reply['subject']}»): "
                                      + reply['text'].replace('\n', ' ')[:600])
        command = [sys.executable, str(ROOT / 'scripts/board-decision.py'), 'add',
                   '--title', f"Ответ сопровождающего: {reply['package'] or reply['subject']}",
                   '--text', f"{reply['from']}, {reply['date']}, «{reply['subject']}»:\n\n{reply['text']}",
                   '--option', 'Разобрать и ответить (черновик ответа — сюда же)',
                   '--option', 'Принять к сведению', '--id', f"mail-{reply['uid']}"]
        if reply['package']:
            command += ['--package', reply['package']]
        if reply['task']:
            command += ['--task', str(reply['task'])]
        subprocess.run(command, capture_output=True, text=True, timeout=120)
    return new


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    make = sub.add_parser('subject')
    make.add_argument('package')
    make.add_argument('text', nargs='+')
    sent = sub.add_parser('sent')
    sent.add_argument('package')
    sent.add_argument('--to', required=True, action='append')
    sent.add_argument('--subject', required=True)
    sent.add_argument('--task', type=int)
    sent.add_argument('--bug', type=int)
    check = sub.add_parser('poll')
    check.add_argument('--dry-run', action='store_true')
    show = sub.add_parser('list')
    show.add_argument('--json', action='store_true')
    args = parser.parse_args()

    if args.command == 'subject':
        print(subject(args.package, ' '.join(args.text)))
    elif args.command == 'sent':
        if TAG not in args.subject.lower():
            print(f'subject has no {TAG} tag: make it with `maintainer-mail.py subject {args.package} ...`',
                  file=sys.stderr)
            return 2
        with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
            data.setdefault('letters', []).append({'package': args.package, 'to': args.to, 'subject': args.subject,
                                                   'task': args.task, 'bug': args.bug, 'from': FROM,
                                                   'sent_at': now(), 'replies': []})
        history(args.package, f"- Письмо {', '.join(args.to)} ({now()[:10]}, «{args.subject}»)"
                              + (f', задача #{args.task}' if args.task else ''))
        print(f'recorded: {args.subject}')
    elif args.command == 'poll':
        from lavtomate_api import LoginRequired
        try:
            new = poll(args.dry_run)
        except LoginRequired as error:
            print(f'lavtomate: {error}', file=sys.stderr)
            return 3
        for reply in new:
            print(f"{reply['package'] or '?'}: {reply['from']} {reply['date']} «{reply['subject']}»")
        if not new:
            print('no new replies')
    else:
        try:
            data = json.loads(STORE.read_text())
        except (OSError, ValueError):
            data = {'letters': []}
        if args.json:
            print(json.dumps(data['letters'], ensure_ascii=False, indent=2))
        for letter in data['letters'] if not args.json else []:
            print(f"{letter.get('sent_at') or '-'} {letter['package']} → {letter.get('to')}: {letter['subject']}"
                  f" ({len(letter.get('replies', []))} replies)")
    return 0


if __name__ == '__main__':
    sys.exit(main())
