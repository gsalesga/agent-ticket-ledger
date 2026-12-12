"""Path resolution. Every location is configurable by CLI flag or environment variable.

  ATL_DB         full path of the SQLite database file
  ATL_DIR        data directory (database = <dir>/ledger.db, attachments = <dir>/attachments)
  ATL_CONTRACTS  contracts directory (default: <repo>/contracts)
  ATL_SCHEMA     schema file (default: <repo>/schema.sql)
  ATL_SEED       seed file (default: <repo>/seed/auditable_types.json)
"""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = "ledger-data"
DB_FILENAME = "ledger.db"


def resolve_db(db: str | None = None, directory: str | None = None) -> Path:
    if db:
        return Path(db)
    if os.environ.get("ATL_DB") and not directory:
        return Path(os.environ["ATL_DB"])
    return Path(directory or os.environ.get("ATL_DIR") or DEFAULT_DATA_DIR) / DB_FILENAME


def attachments_dir(db_path: Path) -> Path:
    return Path(db_path).parent / "attachments"


def contracts_dir(override: str | None = None) -> Path:
    return Path(override or os.environ.get("ATL_CONTRACTS") or REPO_ROOT / "contracts")


def schema_path(override: str | None = None) -> Path:
    return Path(override or os.environ.get("ATL_SCHEMA") or REPO_ROOT / "schema.sql")


def seed_path(override: str | None = None) -> Path:
    return Path(override or os.environ.get("ATL_SEED") or REPO_ROOT / "seed" / "auditable_types.json")
