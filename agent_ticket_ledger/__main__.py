"""Allow "python -m agent_ticket_ledger"."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
