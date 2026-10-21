"""Local reply lifecycle; only an agent's confirmed post marks a reply as sent."""


def posted(entry):
    reply = entry.get('reply') or {}
    # A pending request alongside an old timestamp is ambiguous: do not retire it.
    if reply.get('status') in ('requested', 'after-commit'):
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


def set_draft(entry, text):
    """A new draft starts a new reply without losing the previous posted text."""
    if posted(entry):
        finish(entry)
        entry.setdefault('replies', []).append(entry.pop('reply'))
        entry.pop('replied', None)
    entry['draft'] = text
