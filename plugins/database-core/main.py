"""Persistent per-consumer SQLite storage with scoped transactions."""

import re
import sqlite3
from contextlib import closing, contextmanager

from fastapi import APIRouter
from core.settings import settings

router = APIRouter()


@contextmanager
def service_for(plugin_id):
    if not re.fullmatch(r"[a-z][a-z0-9-]*", plugin_id):
        raise ValueError("Invalid database owner")
    directory = settings.data_dir / "databases"
    directory.mkdir(exist_ok=True)
    path = directory / f"{plugin_id}.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")

    @contextmanager
    def transaction():
        # Create connections on the caller's thread. No shared cursor or
        # implicit commits on error. Keep databases on update and uninstall.
        with closing(sqlite3.connect(path, timeout=3)) as connection, connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection

    yield transaction
