#!/usr/bin/env python3
"""Convenience wrapper: python scripts/run_accuracy_benchmark.py --mode offline|live."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks.run_benchmark import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
