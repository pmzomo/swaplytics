"""A small cache for public data: finalized transactions, prices, token names and the trades CoinGecko lists.

It never holds anything about the people who use the site, such as their IP address.
"""
import json
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any


class Cache:
    def __init__(self, path: str = ':memory:', clock: Callable[[], float] = time.time):
        if path != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute('CREATE TABLE IF NOT EXISTS saved (key TEXT PRIMARY KEY, data BLOB NOT NULL, '
                         'until REAL NOT NULL)')
        self._db.commit()

    def get(self, key: str) -> Any | None:
        with self._lock:
            row = self._db.execute('SELECT data, until FROM saved WHERE key = ?', (key,)).fetchone()
        if row is None or row[1] <= self.clock():
            return None
        return json.loads(zlib.decompress(row[0]))

    def put(self, key: str, value: Any, seconds: float) -> None:
        data = zlib.compress(json.dumps(value, separators=(',', ':')).encode(), 6)
        with self._lock:
            self._db.execute('INSERT OR REPLACE INTO saved VALUES (?, ?, ?)', (key, data, self.clock() + seconds))
            self._db.commit()

    def prune(self) -> int:
        with self._lock:
            count = self._db.execute('DELETE FROM saved WHERE until <= ?', (self.clock(),)).rowcount
            self._db.commit()
        return count
