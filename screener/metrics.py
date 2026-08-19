"""The screening math.

Deliberately pure Python with no third-party imports: this is the part of the
system that decides what you trade, so it must be runnable and testable
anywhere, including on machines where native wheels cannot load.

All window sizes are counted in *trading days* (bars), never calendar days.
"""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass


@dataclass
class Bar:
    """One daily bar. `date` is an ISO yyyy-mm-dd string."""
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float


def sliding_window_max(values: list[float], window: int) -> list[float | None]:
    """out[i] = max(values[i-window+1 .. i]), or None before the window fills.

    Monotonic-deque implementation: O(n) regardless of window size, which
    matters when this runs over ~9,000 symbols.
    """
    if window <= 0:
        raise ValueError("window must be positive")
    out: list[float | None] = [None] * len(values)
    dq: deque[int] = deque()  # indices, values decreasing
    for i, v in enumerate(values):
        while dq and values[dq[-1]] <= v:
            dq.pop()
        dq.append(i)
        if dq[0] <= i - window:
            dq.popleft()
        if i >= window - 1:
            out[i] = values[dq[0]]
    return out


def new_high_flags(values: list[float], lookback: int) -> list[bool]:
    """True on bars whose value strictly exceeds the prior `lookback` bars.

    The current bar is excluded from its own comparison window, so the flag
    means "higher than anything in the preceding six months".
    """
    prior_max = sliding_window_max(values, lookback)
    flags = [False] * len(values)
    for i in range(1, len(values)):
        pm = prior_max[i - 1]          # window ending yesterday
        if pm is not None and values[i] > pm:
            flags[i] = True
    return flags


def mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


@dataclass
class Metrics:
    # Liquidity
    price: float
    avg_volume: float | None
    avg_dollar_volume: float | None
    # Momentum
    new_high_count: int
    new_high_count_complete: bool
    days_since_new_high: int | None
    last_new_high_date: str | None
    # Exit metric
    sma: float | None
    above_sma: bool | None
    pct_vs_sma: float | None
    days_above_sma: int | None
    # Context
    high_52w: float | None
    pct_off_52w_high: float | None
    ret_1m: float | None
    ret_3m: float | None
    ret_6m: float | None
    bars: int
    last_date: str

    def to_dict(self) -> dict:
        return asdict(self)


def _pct_return(closes: list[float], lookback: int) -> float | None:
    if len(closes) <= lookback:
        return None
    past = closes[-1 - lookback]
    if past <= 0:
        return None
    return (closes[-1] / past - 1.0) * 100.0


def compute_metrics(
    bars: list[Bar],
    *,
    high_lookback: int = 126,
    count_window: int = 120,
    sma_window: int = 100,
    adv_window: int = 20,
    use_intraday_highs: bool = False,
) -> Metrics | None:
    """Compute every screening metric for one symbol.

    Returns None when there is not enough history to form the SMA or the
    six-month high window.
    """
    if not bars:
        return None
    bars = sorted(bars, key=lambda b: b.date)
    closes = [b.close for b in bars]
    volumes = [b.volume for b in bars]
    n = len(bars)

    if n < max(sma_window, high_lookback) + 1:
        return None

    # --- momentum -----------------------------------------------------------
    series = [b.high for b in bars] if use_intraday_highs else closes
    flags = new_high_flags(series, high_lookback)
    window_flags = flags[-count_window:] if count_window < n else flags
    new_high_count = sum(window_flags)

    # The count is only fully formed once we have lookback + count_window bars;
    # below that we are counting over a shorter history and say so.
    complete = n >= high_lookback + count_window

    days_since = None
    last_nh_date = None
    for i in range(n - 1, -1, -1):
        if flags[i]:
            days_since = (n - 1) - i
            last_nh_date = bars[i].date
            break

    # --- exit metric --------------------------------------------------------
    sma_val = mean(closes[-sma_window:]) if n >= sma_window else None
    above = None
    pct_vs_sma = None
    days_above = None
    if sma_val is not None and sma_val > 0:
        above = closes[-1] > sma_val
        pct_vs_sma = (closes[-1] / sma_val - 1.0) * 100.0
        # How many consecutive sessions the close has held the same side of its
        # 100-day SMA -- a rough read on how fresh the signal is. Prefix sums
        # keep the walk-back O(1) per bar instead of re-summing the window.
        prefix = [0.0] * (n + 1)
        for i, c in enumerate(closes):
            prefix[i + 1] = prefix[i] + c
        streak = 0
        for i in range(n - 1, sma_window - 2, -1):
            s = (prefix[i + 1] - prefix[i + 1 - sma_window]) / sma_window
            if (closes[i] > s) != above:
                break
            streak += 1
        days_above = streak

    # --- liquidity & context ------------------------------------------------
    adv = mean(volumes[-adv_window:]) if n >= adv_window else mean(volumes)
    adv_dollar = mean([c * v for c, v in
                       zip(closes[-adv_window:], volumes[-adv_window:])])

    hi_252 = max(series[-252:])
    pct_off = ((closes[-1] / hi_252 - 1.0) * 100.0) if hi_252 else None

    return Metrics(
        price=closes[-1],
        avg_volume=adv,
        avg_dollar_volume=adv_dollar,
        new_high_count=new_high_count,
        new_high_count_complete=complete,
        days_since_new_high=days_since,
        last_new_high_date=last_nh_date,
        sma=sma_val,
        above_sma=above,
        pct_vs_sma=pct_vs_sma,
        days_above_sma=days_above,
        high_52w=hi_252,
        pct_off_52w_high=pct_off,
        ret_1m=_pct_return(closes, 21),
        ret_3m=_pct_return(closes, 63),
        ret_6m=_pct_return(closes, 126),
        bars=n,
        last_date=bars[-1].date,
    )


def passes_liquidity(
    m: Metrics,
    *,
    min_price: float,
    min_avg_volume: float,
    min_avg_dollar_volume: float = 0.0,
    price: float | None = None,
) -> bool:
    """Both thresholds are strict: price > min_price, ADV > min_avg_volume.

    `price` overrides the metric's own close, so a CAD listing can be gated on
    its USD-converted price without recomputing anything else.
    """
    px = m.price if price is None else price
    if px is None or px <= min_price:
        return False
    if m.avg_volume is None or m.avg_volume <= min_avg_volume:
        return False
    if min_avg_dollar_volume > 0:
        if m.avg_dollar_volume is None or m.avg_dollar_volume < min_avg_dollar_volume:
            return False
    return True


def downsample(values: list[float], points: int) -> list[float]:
    """Evenly sample a series down to `points` values for sparkline rendering."""
    if points <= 0 or not values:
        return []
    if len(values) <= points:
        return [round(v, 4) for v in values]
    step = (len(values) - 1) / (points - 1)
    return [round(values[int(round(i * step))], 4) for i in range(points)]
