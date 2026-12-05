"""SQLite connection helpers."""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def db_connection(database: str | Path) -> Generator[sqlite3.Connection, None, None]:
    connection = sqlite3.connect(database)
    try:
        with connection:
            yield connection
    finally:
        connection.close()
