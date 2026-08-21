"""Unit tests for the screening math.

Pure stdlib so they run anywhere, including where native wheels are blocked.
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from screener.metrics import (  # noqa: E402
    Bar,
    compute_metrics,
    downsample,
    new_high_flags,
    passes_liquidity,
    sliding_window_max,
)


def make_bars(closes: list[float], volume: float = 1_000_000.0) -> list[Bar]:
    """Build a bar series with sequential dates (weekends ignored; we count bars)."""
    bars = []
    for i, c in enumerate(closes):
        bars.append(Bar(
            date="2024-01-%02d" % ((i % 28) + 1) if i < 28 else "d%04d" % i,
            open=c, high=c, low=c, close=c, volume=volume,
        ))
    # Dates only need to sort consistently for these tests.
    for i, b in enumerate(bars):
        b.date = "%06d" % i
    return bars


class TestSlidingWindowMax(unittest.TestCase):
    def test_basic(self):
        vals = [1, 3, 2, 5, 4]
        self.assertEqual(sliding_window_max(vals, 3), [None, None, 3, 5, 5])

    def test_window_of_one_is_identity(self):
        vals = [4.0, 1.0, 9.0]
        self.assertEqual(sliding_window_max(vals, 1), vals)

    def test_decreasing_series(self):
        self.assertEqual(sliding_window_max([5, 4, 3, 2], 2), [None, 5, 4, 3])

    def test_matches_bruteforce(self):
        import random
        random.seed(7)
        vals = [random.random() for _ in range(500)]
        w = 37
        expected = [None] * len(vals)
        for i in range(len(vals)):
            if i >= w - 1:
                expected[i] = max(vals[i - w + 1:i + 1])
        self.assertEqual(sliding_window_max(vals, w), expected)

    def test_rejects_bad_window(self):
        with self.assertRaises(ValueError):
            sliding_window_max([1, 2], 0)


class TestNewHighFlags(unittest.TestCase):
    def test_strictly_rising_series(self):
        vals = [100.0 + i for i in range(300)]
        flags = new_high_flags(vals, 126)
        # Needs 126 prior bars, so the first flag lands on index 126.
        self.assertFalse(flags[125])
        self.assertTrue(flags[126])
        self.assertTrue(all(flags[126:]))

    def test_flat_series_makes_no_new_highs(self):
        flags = new_high_flags([50.0] * 300, 126)
        self.assertEqual(sum(flags), 0, "equal-to-prior-high must not count")

    def test_single_breakout(self):
        # Flat, then one bar pokes above, then flat again at the lower level.
        vals = [50.0] * 200 + [60.0] + [50.0] * 50
        flags = new_high_flags(vals, 126)
        self.assertEqual(sum(flags), 1)
        self.assertTrue(flags[200])

    def test_high_is_excluded_from_its_own_window(self):
        vals = [10.0, 11.0, 12.0, 13.0]
        # lookback 2: index 2 compares 12 vs max(10,11)=11 -> True
        self.assertEqual(new_high_flags(vals, 2), [False, False, True, True])

    def test_matches_bruteforce_on_realistic_walk(self):
        """The published count must equal the obvious O(n*w) definition.

        sliding_window_max is optimised; this pins the *metric* built on it
        against a naive re-implementation over a random walk, at the same
        252/252 windows the screener actually ships.
        """
        import random
        random.seed(11)
        price = 50.0
        vals = []
        for _ in range(600):
            price = max(1.0, price * (1.0 + random.gauss(0.0008, 0.02)))
            vals.append(price)

        lookback = 252
        expected = [False] * len(vals)
        for i in range(lookback, len(vals)):
            expected[i] = vals[i] > max(vals[i - lookback:i])

        actual = new_high_flags(vals, lookback)
        self.assertEqual(actual, expected)
        self.assertEqual(sum(actual[-252:]), sum(expected[-252:]))


class TestComputeMetrics(unittest.TestCase):
    def test_rising_series_full_house(self):
        closes = [100.0 + i for i in range(600)]   # > 252 + 252, so complete
        m = compute_metrics(make_bars(closes))
        self.assertIsNotNone(m)
        self.assertEqual(m.new_high_count, 252)      # every bar in the window
        self.assertTrue(m.new_high_count_complete)
        self.assertEqual(m.days_since_new_high, 0)
        self.assertAlmostEqual(m.sma, 649.5)         # mean of closes[500:600]
        self.assertTrue(m.above_sma)
        self.assertAlmostEqual(m.price, 699.0)
        self.assertEqual(m.bars, 600)

    def test_flat_series_is_not_momentum(self):
        m = compute_metrics(make_bars([50.0] * 300))
        self.assertEqual(m.new_high_count, 0)
        self.assertIsNone(m.days_since_new_high)
        self.assertAlmostEqual(m.sma, 50.0)
        self.assertFalse(m.above_sma, "close equal to SMA is not 'above'")

    def test_downtrend_is_below_sma(self):
        closes = [400.0 - i for i in range(300)]
        m = compute_metrics(make_bars(closes))
        self.assertEqual(m.new_high_count, 0)
        self.assertFalse(m.above_sma)
        self.assertLess(m.pct_vs_sma, 0)

    def test_insufficient_history_returns_none(self):
        self.assertIsNone(compute_metrics(make_bars([10.0] * 50)))
        self.assertIsNone(compute_metrics([]))

    def test_count_window_is_respected(self):
        # 126 flat bars to seed the lookback, then 400 rising bars.
        closes = [50.0] * 126 + [50.0 + i for i in range(1, 401)]
        m = compute_metrics(make_bars(closes), count_window=120)
        self.assertEqual(m.new_high_count, 120)
        m30 = compute_metrics(make_bars(closes), count_window=30)
        self.assertEqual(m30.new_high_count, 30)

    def test_incomplete_flag_when_history_is_short(self):
        closes = [100.0 + i for i in range(300)]   # < 252 + 252
        m = compute_metrics(make_bars(closes))
        self.assertFalse(m.new_high_count_complete)

    def test_days_since_new_high_counts_back(self):
        closes = [50.0] * 300 + [60.0] + [55.0] * 10
        m = compute_metrics(make_bars(closes))
        self.assertEqual(m.days_since_new_high, 10)

    def test_intraday_high_mode_uses_highs(self):
        bars = make_bars([50.0] * 300)
        bars[280].high = 99.0          # intraday spike, close unchanged
        by_close = compute_metrics(bars, use_intraday_highs=False)
        by_high = compute_metrics(bars, use_intraday_highs=True)
        self.assertEqual(by_close.new_high_count, 0)
        self.assertEqual(by_high.new_high_count, 1)

    def test_average_volume_uses_last_20_bars(self):
        bars = make_bars([50.0] * 300, volume=100.0)
        for b in bars[-20:]:
            b.volume = 1_000.0
        m = compute_metrics(bars)
        self.assertAlmostEqual(m.avg_volume, 1_000.0)
        self.assertAlmostEqual(m.avg_dollar_volume, 50_000.0)

    def test_returns_are_percentages(self):
        closes = [100.0] * 300 + [110.0] * 21
        m = compute_metrics(make_bars(closes))
        self.assertAlmostEqual(m.ret_1m, 10.0, places=6)


class TestLiquidityFilter(unittest.TestCase):
    def base(self, price=10.0, vol=1_000_000.0):
        bars = make_bars([price] * 300, volume=vol)
        return compute_metrics(bars)

    def test_thresholds_are_strict(self):
        exactly_five = self.base(price=5.00)
        self.assertFalse(
            passes_liquidity(exactly_five, min_price=5.0, min_avg_volume=500_000),
            "price of exactly $5.00 must fail a 'price > $5.00' rule",
        )
        exactly_vol = self.base(vol=500_000.0)
        self.assertFalse(
            passes_liquidity(exactly_vol, min_price=5.0, min_avg_volume=500_000),
            "ADV of exactly 500,000 must fail a '> 500,000' rule",
        )

    def test_passing_case(self):
        m = self.base(price=5.01, vol=500_001.0)
        self.assertTrue(passes_liquidity(m, min_price=5.0, min_avg_volume=500_000))

    def test_dollar_volume_screen(self):
        m = self.base(price=10.0, vol=1_000_000.0)   # $10m/day
        self.assertTrue(passes_liquidity(
            m, min_price=5.0, min_avg_volume=500_000,
            min_avg_dollar_volume=5_000_000))
        self.assertFalse(passes_liquidity(
            m, min_price=5.0, min_avg_volume=500_000,
            min_avg_dollar_volume=50_000_000))


class TestDownsample(unittest.TestCase):
    def test_shorter_than_target_passes_through(self):
        self.assertEqual(downsample([1.0, 2.0], 60), [1.0, 2.0])

    def test_endpoints_are_preserved(self):
        vals = [float(i) for i in range(500)]
        out = downsample(vals, 60)
        self.assertEqual(len(out), 60)
        self.assertEqual(out[0], 0.0)
        self.assertEqual(out[-1], 499.0)

    def test_empty(self):
        self.assertEqual(downsample([], 60), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
