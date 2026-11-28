#!/usr/bin/env python3
"""Entry point for the core's commands: python3 cp.py <command> (see musain/cli.py)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from musain import cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.main())
