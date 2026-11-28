"""Imported first by every test: puts bin/ of this checkout on sys.path, nothing else.

    from packboat_tests import BIN  # noqa: F401,E402

The tests need no other repository: run them with tests/run.sh (PACKAGING_AGENTS_DIR is pointed at a
throwaway directory with the role files the dispatcher contracts name).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / 'bin'
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
