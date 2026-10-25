#!/usr/bin/env python3
"""Archive proven completed cards and consumed answers, preserving history."""
import argparse
from pathlib import Path
import json
import settings
from board_store import archive_completed

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--queue', type=Path, default=settings.require_queue())
args = parser.parse_args()
print(json.dumps(archive_completed(args.queue.resolve()), ensure_ascii=False))
