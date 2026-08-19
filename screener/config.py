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
    # A "new 6-month high" = today's close exceeds the highest close of the
    # preceding `high_lookback` sessions (today excluded).
    high_lookback: int = 126        # ~6 months of trading days
    count_window: int = 120         # count new highs over the last 120 sessions
    use_intraday_highs: bool = False  # True -> compare High vs prior Highs

    # --- Exit metric --------------------------------------------------------
    sma_window: int = 100

    # --- Data fetching ------------------------------------------------------
    # "yahoo-direct" needs only requests; "yfinance" pulls in pandas + numpy.
    provider: str = "yahoo-direct"
    history_days: int = 420         # calendar days pulled on a cold start
    batch_size: int = 250           # progress-reporting granularity
    max_workers: int = 4
    request_pause: float = 0.5      # minimum seconds between requests, shared
    max_retries: int = 3
    refresh_days: int = 10          # incremental top-up window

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
