"""Small, nonrecursive evidence views; raw command outputs are never prompt context."""
import json
import re
import shlex


ERROR = re.compile(r"^(?:No user exists for uid \d+|(?:fatal|error): .*Read-only file system|ssh: Could not resolve hostname .*|hsh: Failed to deduce hasher config number from directory ownership\.)$")


def runtime_query(command):
    """Recognize simple gita queries outside quotes/heredocs, never prove safety.

    This deliberately incomplete shell reader only selects ambiguous evidence
    for an independently authorized probe. It never executes the input.
    """
    if len(command) > 16384 or re.search(r'No user exists for uid|Read-only file system|Could not resolve hostname|Failed to deduce hasher config', command):
        return False
    try:
        args = shlex.split(command)
        if len(args) == 3 and args[0] in ('/bin/bash', 'bash', '/bin/sh', 'sh') and args[1] in ('-lc', '-c'):
            command = args[2]
        # Keep quotes so a quoted separator or command name is not shell syntax.
        lexer = shlex.shlex(command, posix=False, punctuation_chars=True)
        lexer.whitespace = ' \t\r'
        segment, heredocs = [], []
        found = False
        while True:
            token = lexer.get_token()
            if token in ('<<', '<<-'):
                delimiter = shlex.split(lexer.get_token())
                if len(delimiter) != 1:
                    return False
                heredocs.append((delimiter[0], token == '<<-'))
                segment.append('heredoc')
                continue
            if token in ('', '\n', ';', '&&', '||', '|', '&'):
                if ((len(segment) == 4 and segment[:3] == ['gita', 'acl', 'show']) or
                        (len(segment) == 3 and segment[:2] == ['gita', 'find'])):
                    found |= bool(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9+_.-]*', segment[-1]))
                segment = []
                if token == '\n':
                    for delimiter, strip_tabs in heredocs:
                        for line in lexer.instream:
                            if (line.lstrip('\t') if strip_tabs else line).rstrip('\n') == delimiter:
                                break
                        else:
                            return False
                    heredocs = []
                if not token:
                    return found and not heredocs
            else:
                segment.append(token)
    except ValueError:
        return False


def summary(directory):
    result = {'commands': [], 'command_count': 0, 'errors': [], 'runtime_candidates': [], 'complete': True}
    path = directory / 'events.jsonl'
    result['trace_path'] = str(path)
    if not path.exists():
        result['complete'] = False
        return result
    with path.open() as stream:
        for raw in stream:
            try:
                event = json.loads(raw)
            except ValueError:
                result['complete'] = False
                continue
            if not isinstance(event, dict):
                result['complete'] = False
                continue
            item = event.get('item', {})
            if not isinstance(item, dict):
                continue
            if event.get('type') != 'item.completed' or item.get('type') != 'command_execution':
                continue
            result['command_count'] += 1
            command = item.get('command', '')
            if len(result['commands']) < 24:
                result['commands'].append({'id': item.get('id'), 'command': command[:240],
                                           'command_truncated': len(command) > 240,
                                           'exit_code': item.get('exit_code')})
            else:
                result['complete'] = False
            # Reading older traces/results does not reproduce their errors. Never
            # parse nested JSON or treat quoted historical failures as current.
            if re.search(r'(?:^|[/\s])(?:events\.jsonl|state\.json|receipt\.json)\b|history/', command):
                continue
            if item.get('exit_code') in (None, 0) or re.search(r'\b(?:cat|echo|printf|rg|grep|sed|tail|head|python[0-9.]*)\b', command):
                if type(item.get('exit_code')) is not int or not runtime_query(command):
                    continue
                errors = result['runtime_candidates']
            else:
                errors = result['errors']
            for line in item.get('aggregated_output', '').splitlines():
                if len(line) <= 500 and ERROR.fullmatch(line.strip()) and len(errors) < 8:
                    errors.append({'id': item.get('id'), 'error': line.strip()})
    return result


def environment_diagnosis(evidence):
    if not evidence['errors']:
        return None
    return {'safe_to_resume': False, 'intervention_owner': 'internal',
            'reason': 'Worker environment failure: ' + '; '.join(dict.fromkeys(e['error'] for e in evidence['errors'])),
            'intervention': 'Verify the affected operation in the worker environment after fixing its identity, '
                            'hostname, hasher configuration or permitted filesystem access. Host checkout bootstrap does not fix these failures. '
                            'Record the concrete change and check result in the original receipt/history; do not broaden sandbox access.',
            'evidence': [evidence['trace_path'] + '#' + str(e['id']) + ': ' + e['error'] for e in evidence['errors']]}


def runtime_diagnosis(evidence):
    """Ambiguous output can request a probe, but cannot establish a failure."""
    failure = environment_diagnosis(evidence)
    if failure:
        return failure
    candidates = evidence.get('runtime_candidates', [])
    if not candidates:
        return None
    return {'safe_to_resume': False, 'intervention_owner': 'internal',
            'reason': 'Ambiguous runtime error output alongside package access queries',
            'intervention': 'Require authority-gated deterministic runtime preflight and separate '
                            'reconciliation of original side effects; this output proves neither failure nor safety.',
            'evidence': [evidence['trace_path'] + '#' + str(e['id']) + ': ' + e['error'] for e in candidates]}
