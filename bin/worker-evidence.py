#!/usr/bin/env python3
"""Search package evidence with a hard 8 KiB output cap; agent journals are forbidden."""
import argparse
from pathlib import Path
import subprocess
import sys

LIMIT = 8192
FORBIDDEN = {'cli-jobs', 'cli-inputs', 'events.jsonl', 'review-events.jsonl',
             'agent-journal.json', 'supervisor.log', 'prompt.txt', 'effective-prompt.txt'}


def search(pattern, paths):
    for path in paths:
        if FORBIDDEN.intersection(Path(path).resolve().parts):
            raise ValueError('Agent journals and event streams are forbidden; use the task card')
    command = ['rg', '--no-config', '--no-heading', '--color', 'never', '-n', '--max-columns', '500',
               '--max-count', '40']
    for name in sorted(FORBIDDEN):
        command += ['--glob', '!' + name, '--glob', '!**/' + name + '/**']
    command += ['--', pattern, *paths]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as child:
        output = child.stdout.read(LIMIT + 1)
        truncated = len(output) > LIMIT
        if truncated:
            child.terminate()
        try:
            code = child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            code = 2
    # The marker is inside the limit too, even for one enormous JSON line.
    marker = b'\n[Output limited to 8 KiB; narrow the path/pattern.]\n'
    if truncated:
        output = output[:LIMIT - len(marker)] + marker
    return output, 0 if truncated else code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('pattern')
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    try:
        output, code = search(args.pattern, args.paths)
    except (ValueError, OSError) as error:
        parser.exit(2, str(error) + '\n')
    sys.stdout.buffer.write(output)
    return code


if __name__ == '__main__':
    sys.exit(main())
