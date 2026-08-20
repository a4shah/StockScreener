"""Central configuration for the momentum screener.

Every knob the screening logic depends on lives here so the trading rules can be
tuned in one place and echoed into the published JSON for auditability.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
WEB_DIR = ROOT / "web"


@dataclass
class Config:
    # --- Universe -----------------------------------------------------------
    include_us: bool = True
    include_ca: bool = True
    include_tsxv: bool = True
    exclude_etfs: bool = True
    # Yahoo chokes on very long symbols and on most non-common share classes.
    max_symbol_length: int = 8

    # --- Liquidity filter ---------------------------------------------------
    min_price: float = 5.00
    adv_window: int = 20
    min_avg_dollar_volume: float = 0.0  # optional secondary screen; 0 disables
    min_avg_volume: float = 500_000

    # Price filter currency. "local" applies $5 to CAD prices for TSX names,
    # "usd" converts CAD -> USD first so the threshold means the same thing
    # on both sides of the border.
    price_filter_currency: str = "local"

    # --- Momentum metric ----------------------------------------------------
    # A "new 52-week high" = today's close exceeds the highest close of the
    # preceding `high_lookback` sessions (today excluded). We then count how
    # many such days occurred over the last `count_window` sessions.
    high_lookback: int = 252        # ~52 weeks of trading days
    count_window: int = 252         # count new highs over the past year
    use_intraday_highs: bool = False  # True -> compare High vs prior Highs

    # --- Exit metric --------------------------------------------------------
    sma_window: int = 100

    # --- Data fetching ------------------------------------------------------
    # "yahoo-direct" needs only requests; "yfinance" pulls in pandas + numpy.
    provider: str = "yahoo-direct"
    # Must cover high_lookback + count_window = 504 trading days, which is
    # ~706 calendar days before holidays. The buffer absorbs those.
    history_days: int = 780
    batch_size: int = 250           # progress-reporting granularity
    max_workers: int = 4
    request_pause: float = 0.5      # minimum seconds between requests, shared
    max_retries: int = 3
    refresh_days: int = 10          # incremental top-up window

    # --- Fundamentals -------------------------------------------------------
    # Forward P/E, market cap, PEG and analyst price targets come from Yahoo's
    # quoteSummary endpoint, which is per-symbol and needs crumb auth. They are
    # fetched only for symbols that already passed the liquidity screen.
    fetch_fundamentals: bool = True
    # ~8 requests/sec overall, the same pacing the chart endpoint tolerated
    # across the full universe.
    fundamentals_workers: int = 4
    fundamentals_pause: float = 0.5
    # If a symbol's fundamentals fetch fails, reuse the cached copy until it is
    # this many days old, then show it as unavailable rather than misleading.
    fundamentals_max_age_days: int = 7

    # --- Output -------------------------------------------------------------
    # Rows written to latest.json. Anything passing liquidity is included so the
    # web app can filter client-side without a round trip.
    sparkline_points: int = 60
    sparkline_top_n: int = 750

    def bars_required(self) -> int:
        """Minimum sessions needed for a fully-formed new-high count."""
        return self.high_lookback + self.count_window

    def min_bars(self) -> int:
        """Minimum sessions before we will report on a symbol at all."""
        return max(self.sma_window, self.high_lookback) + 5

    def lookback_signature(self) -> str:
        """Identifies the history depth this config needs.

        Stored alongside the price cache. When it changes -- because the
        lookback or counting window was widened -- the next run knows it must
        backfill deeper history instead of trusting a cache that no longer
        reaches far enough back.
        """
        return "%d:%d:%d" % (self.history_days, self.high_lookback,
                             self.count_window)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def load(cls, path: Path | None = None) -> "Config":
        """Load config, letting screener.json and then env vars override defaults."""
        cfg = cls()
        path = path or ROOT / "screener.json"
        if path.exists():
            overrides = json.loads(path.read_text(encoding="utf-8"))
            for key, value in overrides.items():
                if hasattr(cfg, key):
                    setattr(cfg, key, value)
        for key in cfg.to_dict():
            env_val = os.environ.get(f"SCREENER_{key.upper()}")
            if env_val is None:
                continue
            current = getattr(cfg, key)
            if isinstance(current, bool):
                setattr(cfg, key, env_val.strip().lower() in ("1", "true", "yes", "on"))
            elif isinstance(current, int):
                setattr(cfg, key, int(env_val))
            elif isinstance(current, float):
                setattr(cfg, key, float(env_val))
            else:
                setattr(cfg, key, env_val)
        return cfg
