#!/usr/bin/env python3
"""CLI of scripts/watch_mismatches.py: false versions of the ALT watch service (see its docstring)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import watch_mismatches  # noqa: E402

if __name__ == '__main__':
    sys.exit(watch_mismatches.main())
