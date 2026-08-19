"""Incremental price cache backed by stdlib sqlite3.

A cold start pulls ~14 months of history for the whole universe, which is slow
and hard on Yahoo. Every run after that only needs the last few sessions, so
the cache is what makes a daily job cheap. sqlite gives us upserts and
streaming reads with no third-party dependency.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path
from typing import Iterator

from .metrics import Bar

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    symbol TEXT NOT NULL,
    date   TEXT NOT NULL,
    open   REAL,
    high   REAL,
    low    REAL,
    close  REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, date)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


class PriceStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.executescript(SCHEMA)
        for pragma in (
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            "PRAGMA temp_store=MEMORY",
            "PRAGMA cache_size=-131072",   # ~128 MB page cache
        ):
            self.conn.execute(pragma)
        self.conn.commit()

    # ------------------------------------------------------------- lifecycle
    def close(self) -> None:
        try:
            self.conn.commit()
            # Fold the WAL back into the main file so the cached artifact that
            # CI restores next run is self-contained.
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:  # noqa: BLE001 - never fail a run on cleanup
            pass
        finally:
            self.conn.close()

    def __enter__(self) -> "PriceStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def _tx(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ------------------------------------------------------------------ write
    def upsert(self, symbol: str, bars: list[Bar]) -> int:
        return self.upsert_many({symbol: bars})

    def upsert_many(self, data: dict[str, list[Bar]]) -> int:
        rows = [
            (symbol, b.date, b.open, b.high, b.low, b.close, b.volume)
            for symbol, bars in data.items()
            for b in bars
        ]
        if not rows:
            return 0
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO bars (symbol, date, open, high, low, close, volume) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(symbol, date) DO UPDATE SET "
                "  open=excluded.open, high=excluded.high, low=excluded.low, "
                "  close=excluded.close, volume=excluded.volume",
                rows,
            )
        return len(rows)

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------- read
    def last_dates(self) -> dict[str, str]:
        """Most recent cached bar date per symbol."""
        return {
            sym: last for sym, last in self.conn.execute(
                "SELECT symbol, MAX(date) FROM bars GROUP BY symbol"
            )
        }

    def bar_counts(self) -> dict[str, int]:
        return {
            sym: n for sym, n in self.conn.execute(
                "SELECT symbol, COUNT(*) FROM bars GROUP BY symbol"
            )
        }

    def load(self, symbol: str) -> list[Bar]:
        cur = self.conn.execute(
            "SELECT date, open, high, low, close, volume FROM bars "
            "WHERE symbol = ? ORDER BY date",
            (symbol,),
        )
        return [Bar(d, o, h, lo, c, v) for d, o, h, lo, c, v in cur]

    def iter_symbols(self, symbols: set[str] | None = None) -> Iterator[tuple[str, list[Bar]]]:
        """Stream (symbol, bars) in symbol order without loading the whole DB.

        The universe is ~9,000 symbols x ~300 bars; materialising all of it at
        once would cost close to a gigabyte, so we group a single sorted scan.
        """
        cur = self.conn.execute(
            "SELECT symbol, date, open, high, low, close, volume FROM bars "
            "ORDER BY symbol, date"
        )
        for symbol, rows in groupby(cur, key=lambda r: r[0]):
            if symbols is not None and symbol not in symbols:
                continue
            yield symbol, [Bar(d, o, h, lo, c, v) for _, d, o, h, lo, c, v in rows]

    # -------------------------------------------------------------- maintain
    def prune_before(self, cutoff_date: str) -> int:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM bars WHERE date < ?", (cutoff_date,))
        return cur.rowcount

    def drop_symbols(self, symbols: set[str]) -> int:
        if not symbols:
            return 0
        total = 0
        with self._tx() as conn:
            batch = list(symbols)
            for i in range(0, len(batch), 500):
                chunk = batch[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                cur = conn.execute(
                    "DELETE FROM bars WHERE symbol IN (%s)" % placeholders, chunk
                )
                total += cur.rowcount
        return total

    def vacuum(self) -> None:
        self.conn.commit()
        self.conn.execute("VACUUM")

    def stats(self) -> dict:
        symbols, bars = self.conn.execute(
            "SELECT COUNT(DISTINCT symbol), COUNT(*) FROM bars"
        ).fetchone()
        newest = self.conn.execute("SELECT MAX(date) FROM bars").fetchone()[0]
        oldest = self.conn.execute("SELECT MIN(date) FROM bars").fetchone()[0]
        size = self.path.stat().st_size if self.path.exists() else 0
        return {
            "symbols": symbols or 0,
            "bars": bars or 0,
            "oldest": oldest,
            "newest": newest,
            "size_mb": round(size / 1_048_576, 1),
        }
