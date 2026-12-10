#!/usr/bin/env python3
"""Backwards compatible one-shot sync entry point.

The implementation lives in mirror_sync.py; this wrapper keeps the documented
`python3 fetch-mirror.py` command working.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mirror_sync  # noqa: E402

if __name__ == "__main__":
    sys.exit(mirror_sync.main())