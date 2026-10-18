#!/usr/bin/python3
"""Letters to ALT maintainers and their replies, picked up automatically by the Message-ID of the letter.

Usage:
  maintainer-mail.py draft PKG --to ADDR --subject S [--task N] [--bug N]
                                             record a letter saved to Drafts (mail_send draft=true, confirmed): the
                                             user sends it from the mail client; `poll` finds it in Sent by subject
                                             and recipient and starts watching its replies
  maintainer-mail.py sent PKG --to ADDR --subject S [--task N] [--bug N] [--message-id ID]
                                             record a sent letter (after mail_send was confirmed): its Message-ID
                                             is taken from the Sent folder (latest letter with that subject and
                                             recipient) unless given
  maintainer-mail.py poll [--dry-run]        new replies -> STATE_DIR/manifests/maintainer-mail.json, history/PKG.md
                                             and a board question «Ответ сопровождающего» (the board runs it
                                             every 10 min)
  maintainer-mail.py list [--json]

Bugzilla stays the first channel (docs/rules.md «Связь с сопровождающими»); a letter is the fallback.
Letters go through lavtomate `mail_send` with draft=true (every letter is sent by the user from Drafts)
from mailbox Etersoft with from "Vitaly Lipatov <lav@altlinux.ru>" and an ordinary subject. Nothing is added to the letter: the mark is its Message-ID, which every reply
carries in In-Reply-To/References; `poll` searches INBOX for those headers through the lavtomate REST API
(read only, no confirmation needed). A thread is watched for TRACK_DAYS after the last letter or reply.
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import jsonstore  # noqa: E402
import settings  # noqa: E402

MAILBOX = 'Etersoft'
SENT = 'Sent'
FROM = 'Vitaly Lipatov <lav@altlinux.ru>'
OURS = re.compile(r'lav@(altlinux|etersoft|basealt)\.(ru|org)', re.I)
STORE = settings.state_dir() / 'manifests/maintainer-mail.json'
TRACK_DAYS = 90


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def history(package, line):
    path = settings.history_dir() / f'{package}.md'
    if path.parent.is_dir():
        with open(path, 'a') as stream:
            stream.write(line.rstrip() + '\n')


def client():
    from lavtomate_api import Client, DESCRIPTION
    return Client(ttl='30d', description=DESCRIPTION)


def messages(api, criteria=None, folder='INBOX', limit=50):
    query = f'limit={limit}&folder={quote(folder)}' + (f'&criteria={quote(criteria)}' if criteria else '')
    return api.get(f'/api/v1/mail/{MAILBOX}/messages?{query}').get('messages', [])


def message(api, uid, folder='INBOX'):
    return api.get(f'/api/v1/mail/{MAILBOX}/messages/{uid}?folder={quote(folder)}')


def sent_message_id(api, subject, to):
    """Message-ID of the newest letter in Sent with this subject to one of these addresses."""
    want = [re.sub(r'.*<|>.*', '', address).lower() for address in to]
    for row in messages(api, folder=SENT, limit=30):
        recipients = ' '.join(row.get('to') or []).lower()
        if row.get('subject') == subject and any(address in recipients for address in want):
            return message(api, row['uid'], SENT).get('message_id')
    return None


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


def active(letter):
    last = max([letter.get('sent_at') or ''] + [r.get('picked_at') or '' for r in letter.get('replies', [])])
    try:
        return datetime.fromisoformat(last) > datetime.now(timezone.utc) - timedelta(days=TRACK_DAYS)
    except ValueError:
        return False


def drafted(letter):
    try:
        return datetime.fromisoformat(letter.get('drafted_at') or '') > datetime.now(timezone.utc) - timedelta(days=TRACK_DAYS)
    except ValueError:
        return False


def sent_drafts(api, dry_run=False):
    """Drafts the user has sent since: their Message-ID from Sent, the thread is watched from now on."""
    with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
        waiting = [x for x in data.setdefault('letters', []) if not x.get('message_id') and drafted(x)]
    found = [(letter, mid) for letter in waiting if (mid := sent_message_id(api, letter['subject'], letter['to']))]
    if dry_run or not found:
        return found
    with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
        for letter, mid in found:
            for stored in data['letters']:
                if not stored.get('message_id') and stored.get('drafted_at') == letter.get('drafted_at') \
                        and stored.get('subject') == letter['subject']:
                    stored.update(message_id=mid, sent_at=now())
    for letter, mid in found:
        history(letter.get('package'), f"- Письмо {', '.join(letter['to'])} отправлено ({now()[:10]}, «{letter['subject']}»)")
    return found


def poll(dry_run=False):
    api = client()
    for letter, mid in sent_drafts(api, dry_run):
        print(f"{letter.get('package')}: draft sent, watching {mid}")
    with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
        letters = [x for x in data.setdefault('letters', []) if x.get('message_id') and active(x)]
        seen = set(data.setdefault('seen', []))
    new = []
    for letter in letters:
        ids = [letter['message_id']] + [r['message_id'] for r in letter.get('replies', []) if r.get('message_id')]
        rows = {}
        for mid in ids:
            bare = mid.strip('<>')
            for header in ('In-Reply-To', 'References'):
                for row in messages(api, f'HEADER {header} {bare}', limit=20):
                    rows[row['uid']] = row
        for uid, row in sorted(rows.items()):
            if uid in seen or OURS.search(row.get('from') or ''):
                continue
            full = message(api, uid)
            new.append((letter, {'uid': uid, 'from': full.get('from'), 'date': full.get('date'),
                                 'subject': full.get('subject'), 'message_id': full.get('message_id'),
                                 'text': reply_text(full.get('body_text')), 'picked_at': now()}))
            seen.add(uid)
    if dry_run or not new:
        return new
    with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
        for letter, reply in new:
            stored = next((x for x in data['letters'] if x.get('message_id') == letter['message_id']), None)
            if stored is not None and reply['uid'] not in {r['uid'] for r in stored.get('replies', [])}:
                stored.setdefault('replies', []).append(reply)
        data['seen'] = sorted(set(data.get('seen', [])) | {reply['uid'] for _, reply in new})
    for letter, reply in new:
        package = letter.get('package')
        history(package, f"- Ответ на письмо «{letter['subject']}» от {reply['from']} ({reply['date']}): "
                         + reply['text'].replace('\n', ' ')[:600])
        command = [sys.executable, str(ROOT / 'scripts/board-decision.py'), 'add',
                   '--title', f"Ответ сопровождающего: {package}",
                   '--text', f"{reply['from']}, {reply['date']}, «{reply['subject']}»:\n\n{reply['text']}",
                   '--option', 'Разобрать и ответить (черновик ответа — сюда же)',
                   '--option', 'Принять к сведению', '--id', f"mail-{reply['uid']}", '--package', package]
        if letter.get('task'):
            command += ['--task', str(letter['task'])]
        subprocess.run(command, capture_output=True, text=True, timeout=120)
    return new


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sent = sub.add_parser('sent')
    draft = sub.add_parser('draft')
    for each in (sent, draft):
        each.add_argument('package')
        each.add_argument('--to', required=True, action='append')
        each.add_argument('--subject', required=True)
        each.add_argument('--task', type=int)
        each.add_argument('--bug', type=int)
    sent.add_argument('--message-id')
    check = sub.add_parser('poll')
    check.add_argument('--dry-run', action='store_true')
    show = sub.add_parser('list')
    show.add_argument('--json', action='store_true')
    args = parser.parse_args()

    from lavtomate_api import LoginRequired
    try:
        if args.command == 'draft':
            with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
                data.setdefault('letters', []).append({'package': args.package, 'to': args.to, 'subject': args.subject,
                                                       'task': args.task, 'bug': args.bug, 'from': FROM,
                                                       'drafted_at': now(), 'replies': []})
            history(args.package, f"- Черновик письма {', '.join(args.to)} ({now()[:10]}, «{args.subject}»): "
                                  'в «Черновиках» Etersoft, отправляет пользователь')
            print(f'draft recorded: {args.subject}')
        elif args.command == 'sent':
            mid = args.message_id or sent_message_id(client(), args.subject, args.to)
            if not mid:
                print(f'no letter «{args.subject}» to {", ".join(args.to)} in {SENT}: not sent yet? '
                      'Pass --message-id', file=sys.stderr)
                return 1
            with jsonstore.locked(STORE, {'letters': [], 'seen': []}) as data:
                data.setdefault('letters', []).append({'package': args.package, 'to': args.to, 'subject': args.subject,
                                                       'task': args.task, 'bug': args.bug, 'from': FROM,
                                                       'message_id': mid, 'sent_at': now(), 'replies': []})
            history(args.package, f"- Письмо {', '.join(args.to)} ({now()[:10]}, «{args.subject}»)"
                                  + (f', задача #{args.task}' if args.task else ''))
            print(f'recorded {mid}: {args.subject}')
        elif args.command == 'poll':
            new = poll(args.dry_run)
            for letter, reply in new:
                print(f"{letter.get('package')}: {reply['from']} {reply['date']} «{reply['subject']}»")
            if not new:
                print('no new replies')
        else:
            try:
                data = json.loads(STORE.read_text())
            except (OSError, ValueError):
                data = {'letters': []}
            if args.json:
                print(json.dumps(data['letters'], ensure_ascii=False, indent=2))
            else:
                for letter in data['letters']:
                    print(f"{letter.get('sent_at') or 'draft ' + (letter.get('drafted_at') or '-')} {letter['package']} → {', '.join(letter.get('to') or [])}: "
                          f"{letter['subject']} ({len(letter.get('replies', []))} replies"
                          f"{'' if active(letter) else ', not watched'})")
    except LoginRequired as error:
        print(f'lavtomate: {error}', file=sys.stderr)
        return 3
    return 0


if __name__ == '__main__':
    sys.exit(main())
