#!/usr/bin/env python3
"""Convenience entry point: python3 ticket_ledger.py <command> (same as python3 -m agent_ticket_ledger)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_ticket_ledger.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
