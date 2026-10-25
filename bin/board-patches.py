#!/usr/bin/env python3
"""Add missing per-patch PR proposals to existing task cards."""
import argparse
import settings
from jsonstore import locked
from board_patch_proposals import sync_card


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', type=int, action='append')
    args = parser.parse_args()
    changed = []
    with locked(settings.require_queue() / 'review-board.json', {'tasks': []}) as board:
        for card in board.get('tasks', []):
            if args.task and card['task'] not in args.task:
                continue
            if sync_card(card):
                changed.append(card['task'])
    print('Updated cards:', ', '.join(map(str, changed)) or 'none')


if __name__ == '__main__':
    main()
