"""Local reply lifecycle; only an agent's confirmed post marks a reply as sent."""


def posted(entry):
    reply = entry.get('reply') or {}
    # A pending request alongside an old timestamp is ambiguous: do not retire it.
    if reply.get('status') in ('requested', 'after-commit', 'declined'):
        return False
    return bool(entry.get('replied') or reply.get('status') == 'posted')


def finish(entry, at=None):
    """Retire the draft, retaining both the submitted text and any original draft."""
    if at:
        entry['replied'] = at
    reply = entry.setdefault('reply', {})
    reply['status'] = 'posted'
    if entry.get('replied'):
        reply['posted_at'] = entry['replied']
    draft = entry.pop('draft', None)
    if draft:
        reply.setdefault('text', draft)
        if draft != reply['text']:
            reply['draft'] = draft


def reschedule(entry, task, at):
    """A requested reply whose text went stale: keep it in the history, send the current draft after TASK."""
    reply = entry.get('reply') or {}
    if posted(entry) or reply.get('status') != 'requested' or not entry.get('draft'):
        raise ValueError('needs an unposted requested reply and a draft')
    entry.setdefault('replies', []).append(reply | {'status': 'superseded'})
    entry['reply'] = {'text': entry['draft'], 'close': reply.get('close', False), 'status': 'after-commit',
                      'user': reply.get('user'), 'at': at, 'task': int(task)}


def set_draft(entry, text):
    """A new draft retains previous posts and decisions in the reply history."""
    if posted(entry):
        finish(entry)
        entry.setdefault('replies', []).append(entry.pop('reply'))
        entry.pop('replied', None)
    elif (entry.get('reply') or {}).get('status') == 'declined' and text != entry.get('draft'):
        entry.setdefault('replies', []).append(entry.pop('reply'))
        entry.pop('replied', None)
    entry['draft'] = text
