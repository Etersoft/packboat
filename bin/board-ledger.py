#!/usr/bin/python3
"""The job ledger from the command line (board_ledger.py, docs/design/2026-10-26-job-ledger.md).

  board-ledger.py status [--queue DIR] [--store NAME]       jobs and events by state, the queue gate
  board-ledger.py export [--queue DIR] [--store NAME]       the whole ledger as JSON lines (stdout)
  board-ledger.py import --store NAME [--queue DIR] < FILE  replace a store's ledger by an export

Moving to another backend (stop the dispatcher first):
  board-ledger.py export --store json > dump.jsonl && board-ledger.py import --store sqlite < dump.jsonl
then set LEDGER_STORE: sqlite in config.local.md.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import board_ledger as ledger  # noqa: E402
import board_ledger_store  # noqa: E402
import settings  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('command', choices=('status', 'export', 'import'))
    parser.add_argument('--queue', type=Path)
    parser.add_argument('--store', choices=sorted(board_ledger_store.BACKENDS))
    args = parser.parse_args()
    if args.command == 'import' and not args.store:
        parser.error('import needs an explicit --store')
    store = board_ledger_store.open_store((args.queue or settings.require_queue()).resolve(), args.store)
    if args.command == 'export':
        for line in store.export():
            print(line)
    elif args.command == 'import':
        print(f'{store.load(sys.stdin)} records into {store.path}')
    else:
        with store.snapshot() as view:
            jobs, events = view.jobs(), view.events()
            print(f'store: {store.name} {store.path}')
            print('jobs:  ', len(jobs), dict(sorted(Counter(r['state'] for r in jobs).items())))
            print('events:', len(events), dict(sorted(Counter(r['state'] for r in events).items())))
            gate = ledger.gate(view)
            print('gate:  ', 'paused' if gate.get('paused') else 'open',
                  json.dumps({k: gate[k] for k in ('categories', 'manual', 'decision_id', 'held') if gate.get(k)},
                             ensure_ascii=False), str(gate.get('reason', ''))[:200] if gate.get('paused') else '')
            for row in ledger.queued(view) + ledger.running(view):
                print(f'  {row["state"]:8} {row["id"]}: {row.get("description", "")}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
