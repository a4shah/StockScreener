"""Provider interface.

A provider turns a list of symbols and a date range into per-symbol lists of
plain ``Bar`` objects. Converting to plain Python right at the boundary keeps
pandas/numpy confined to the fetch step, so the screening logic and the cache
stay dependency-free.

Swapping Yahoo for a paid vendor later means one new module plus a line in
``get_provider``.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

from ..metrics import Bar


class PriceProvider(Protocol):
    name: str

    def fetch(
        self,
        symbols: list[str],
        start: date,
        end: date,
    ) -> dict[str, list[Bar]]:
        """Return {symbol: [Bar, ...]} sorted ascending by date.

        Symbols with no data are simply absent from the mapping. Providers must
        not raise because of individual bad or delisted symbols.
        """
        ...

    def fx_rate(self, pair: str) -> float | None:
        """Latest rate for a pair such as ``CADUSD``. None if unavailable."""
        ...

    def fetch_fundamentals(
        self,
        symbols: list[str],
        pause: float = 0.5,
        workers: int = 4,
    ) -> dict[str, dict]:
        """Return {symbol: {forward_pe, peg, market_cap, target_mean, ...}}.

        Optional: callers must tolerate a provider that does not implement it,
        since the price screen itself does not depend on fundamentals.
        """
        ...


def get_provider(name: str, cfg) -> PriceProvider:
    """Resolve a provider by name.

    "yahoo-direct" (the default) needs only `requests`; "yfinance" pulls in
    pandas and numpy.
    """
    key = (name or "yahoo-direct").strip().lower()
    kwargs = dict(
        batch_size=cfg.batch_size,
        max_workers=cfg.max_workers,
        pause=cfg.request_pause,
        max_retries=cfg.max_retries,
    )
    if key in ("yahoo-direct", "yahoo_direct", "direct", "yahoo"):
        from .yahoo_direct import YahooDirectProvider
        return YahooDirectProvider(**kwargs)
    if key in ("yfinance", "yf"):
        from .yahoo import YahooProvider
        return YahooProvider(**kwargs)
    raise ValueError("Unknown price provider: %r" % name)
