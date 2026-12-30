"""Driver seam: one place that knows which DB-API we are talking to.

`sqlcipher3.dbapi2` is a standalone DB-API implementation — its `DatabaseError` is NOT a
subclass of `sqlite3.DatabaseError` (verified). Catching the stdlib class therefore
swallows nothing and lets a wrong key propagate as a traceback, so every module catches
`DB_ERRORS` from here instead.
"""

from __future__ import annotations

import sqlite3

try:  # the declared dependency
    from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore[import-not-found]

    HAS_SQLCIPHER = True
    IMPORT_ERROR: BaseException | None = None
except Exception as exc:  # pragma: no cover - a broken install, explained to the user
    sqlcipher = None  # type: ignore[assignment]
    HAS_SQLCIPHER = False
    IMPORT_ERROR = exc

DB_ERRORS: tuple[type[BaseException], ...] = (
    (sqlcipher.Error,) if HAS_SQLCIPHER else (sqlite3.Error,)
)

__all__ = ["DB_ERRORS", "HAS_SQLCIPHER", "IMPORT_ERROR", "sqlcipher", "sqlite3"]
