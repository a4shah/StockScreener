"""Yahoo Finance provider built on yfinance.

Yahoo is free and covers TSX/TSXV via the .TO and .V suffixes, but it is an
unofficial endpoint: it throttles, occasionally returns empty frames for valid
symbols, and reshapes its output depending on how many tickers you ask for.
Almost everything here exists to absorb that.

This is the only module that imports pandas.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date, timedelta

from ..metrics import Bar

log = logging.getLogger(__name__)

FIELDS = ("Open", "High", "Low", "Close", "Volume")


class YahooProvider:
    name = "yahoo"

    def __init__(
        self,
        batch_size: int = 150,
        max_workers: int = 6,
        pause: float = 1.0,
        max_retries: int = 3,
    ) -> None:
        self.batch_size = batch_size
        self.max_workers = max_workers
        self.pause = pause
        self.max_retries = max_retries

    # ------------------------------------------------------------------ fetch
    def fetch(
        self,
        symbols: list[str],
        start: date,
        end: date,
    ) -> dict[str, list[Bar]]:
        out: dict[str, list[Bar]] = {}
        symbols = list(dict.fromkeys(symbols))
        batches = [
            symbols[i:i + self.batch_size]
            for i in range(0, len(symbols), self.batch_size)
        ]
        for idx, batch in enumerate(batches, 1):
            got = self._fetch_batch(batch, start, end)
            out.update(got)
            log.info("  batch %d/%d: %d/%d symbols returned data",
                     idx, len(batches), len(got), len(batch))
            if idx < len(batches) and self.pause:
                time.sleep(self.pause)
        return out

    def _fetch_batch(
        self,
        batch: list[str],
        start: date,
        end: date,
    ) -> dict[str, list[Bar]]:
        import yfinance as yf

        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                raw = yf.download(
                    tickers=batch,
                    start=start.isoformat(),
                    end=(end + timedelta(days=1)).isoformat(),  # end is exclusive
                    interval="1d",
                    # Yahoo's Close is already split-adjusted. We deliberately do
                    # NOT dividend-adjust: a "new high" should mean the price
                    # actually printed a new high.
                    auto_adjust=False,
                    actions=False,
                    group_by="ticker",
                    threads=self.max_workers,
                    progress=False,
                )
                return self._split(raw, batch)
            except Exception as exc:  # noqa: BLE001 - retried, then reported
                last_exc = exc
                wait = 2.0 * (attempt + 1)
                log.warning("  batch of %d failed (attempt %d/%d): %s -- retry in %.0fs",
                            len(batch), attempt + 1, self.max_retries, exc, wait)
                time.sleep(wait)
        log.error("  batch of %d permanently failed: %s", len(batch), last_exc)
        return {}

    @classmethod
    def _split(cls, raw, batch: list[str]) -> dict[str, list[Bar]]:
        """Unpack yfinance output, which is shaped differently per batch size."""
        import pandas as pd

        out: dict[str, list[Bar]] = {}
        if raw is None or getattr(raw, "empty", True):
            return out

        if isinstance(raw.columns, pd.MultiIndex):
            level0 = set(raw.columns.get_level_values(0))
            # group_by="ticker" puts the symbol on level 0, but some yfinance
            # versions fall back to field-on-level-0.
            ticker_on_level0 = bool(level0 & set(batch))
            for symbol in batch:
                try:
                    sub = (raw[symbol] if ticker_on_level0
                           else raw.xs(symbol, axis=1, level=1))
                except (KeyError, IndexError):
                    continue
                bars = cls._to_bars(sub)
                if bars:
                    out[symbol] = bars
        elif len(batch) == 1:
            bars = cls._to_bars(raw)      # single symbol -> flat columns
            if bars:
                out[batch[0]] = bars
        return out

    @staticmethod
    def _to_bars(frame) -> list[Bar]:
        """Convert one symbol's DataFrame into plain Bars, dropping junk rows."""
        if frame is None or getattr(frame, "empty", True):
            return []
        cols = {str(c).strip().lower(): c for c in frame.columns}
        if "close" not in cols:
            return []

        def val(row, key):
            col = cols.get(key)
            if col is None:
                return None
            v = row[col]
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return None if math.isnan(f) or math.isinf(f) else f

        bars: list[Bar] = []
        seen: set[str] = set()
        for ts, row in frame.iterrows():
            close = val(row, "close")
            if close is None or close <= 0:
                continue                      # unusable bar
            day = str(ts)[:10]
            if day in seen:
                continue
            seen.add(day)
            volume = val(row, "volume") or 0.0
            bars.append(Bar(
                date=day,
                open=val(row, "open") or close,
                high=val(row, "high") or close,
                low=val(row, "low") or close,
                close=close,
                volume=max(volume, 0.0),
            ))
        bars.sort(key=lambda b: b.date)
        return bars

    # ----------------------------------------------------------- fundamentals
    def fetch_fundamentals(
        self,
        symbols: list[str],
        pause: float = 0.5,
        workers: int = 4,
    ) -> dict[str, dict]:
        """Delegate to the direct provider's quoteSummary implementation.

        That path needs only `requests`, and reusing it avoids maintaining a
        second parser against yfinance's differently-shaped `.info` dict.
        """
        from .yahoo_direct import YahooDirectProvider

        return YahooDirectProvider(
            batch_size=self.batch_size,
            max_workers=workers,
            pause=pause,
            max_retries=self.max_retries,
        ).fetch_fundamentals(symbols, pause=pause, workers=workers)

    # --------------------------------------------------------------------- fx
    def fx_rate(self, pair: str) -> float | None:
        import yfinance as yf

        symbol = "%s=X" % pair.upper()
        try:
            hist = yf.Ticker(symbol).history(period="5d", auto_adjust=False)
            if hist is None or hist.empty:
                return None
            return float(hist["Close"].dropna().iloc[-1])
        except Exception as exc:  # noqa: BLE001
            log.warning("FX lookup for %s failed: %s", symbol, exc)
            return None
