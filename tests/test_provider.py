"""Tests for the Yahoo chart-response parser.

These cover the failure modes actually observed against the live endpoint:
null closes on scattered sessions, a partial bar while the market is open,
and non-UTC exchange offsets.
"""

from __future__ import annotations

import logging
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from screener.providers.yahoo_direct import YahooDirectProvider  # noqa: E402

TORONTO_OFFSET = -14400   # EDT


def epoch(day: str, hour: int = 13, offset: int = TORONTO_OFFSET) -> int:
    """Epoch for a session opening at `hour` local time on `day`."""
    dt = datetime.fromisoformat(day + "T00:00:00").replace(tzinfo=timezone.utc)
    return int(dt.timestamp()) + hour * 3600 - offset


def payload(days, closes, volumes=None, offset=TORONTO_OFFSET,
            regular_end=None, opens=None, highs=None, lows=None):
    quote = {
        "close": closes,
        "open": opens if opens is not None else list(closes),
        "high": highs if highs is not None else list(closes),
        "low": lows if lows is not None else list(closes),
        "volume": volumes if volumes is not None else [1000] * len(closes),
    }
    meta = {"gmtoffset": offset, "currency": "CAD"}
    if regular_end is not None:
        meta["currentTradingPeriod"] = {"regular": {"end": regular_end}}
    return {"chart": {"result": [{
        "meta": meta,
        "timestamp": [epoch(d, offset=offset) for d in days],
        "indicators": {"quote": [quote]},
    }], "error": None}}


class TestParse(unittest.TestCase):
    def parse(self, *a, **kw):
        return YahooDirectProvider._parse(payload(*a, **kw))

    def test_basic_series(self):
        bars, gaps = self.parse(
            ["2026-08-17", "2026-08-18"], [10.0, 11.0], [100, 200])
        self.assertEqual(gaps, 0)
        self.assertEqual([b.date for b in bars], ["2026-08-17", "2026-08-18"])
        self.assertEqual([b.close for b in bars], [10.0, 11.0])
        self.assertEqual([b.volume for b in bars], [100.0, 200.0])

    def test_dates_use_exchange_offset_not_utc(self):
        # A session opening 09:30 Toronto time is 13:30 UTC; naive UTC handling
        # of a late-evening timestamp would roll the date forward a day.
        bars, _ = self.parse(["2026-08-18"], [10.0], offset=TORONTO_OFFSET)
        self.assertEqual(bars[0].date, "2026-08-18")

    def test_null_closes_are_dropped_and_counted(self):
        bars, gaps = self.parse(
            ["2026-08-14", "2026-08-17", "2026-08-18"], [10.0, None, 12.0])
        self.assertEqual(gaps, 1)
        self.assertEqual([b.date for b in bars], ["2026-08-14", "2026-08-18"])

    def test_partial_bar_dropped_while_market_open(self):
        # Regular session ends an hour from now -> today's bar is still live.
        soon = time.time() + 3600
        today = datetime.fromtimestamp(
            soon + TORONTO_OFFSET, tz=timezone.utc).date().isoformat()
        bars, _ = self.parse(["2026-08-17", today], [10.0, 11.0],
                             regular_end=soon)
        self.assertEqual([b.date for b in bars], ["2026-08-17"],
                         "the live partial bar must not enter the cache")

    def test_completed_bar_kept_after_close(self):
        past = time.time() - 3600
        today = datetime.fromtimestamp(
            past + TORONTO_OFFSET, tz=timezone.utc).date().isoformat()
        bars, _ = self.parse(["2026-08-17", today], [10.0, 11.0],
                             regular_end=past)
        self.assertEqual(len(bars), 2)

    def test_zero_and_negative_closes_rejected(self):
        bars, gaps = self.parse(
            ["2026-08-14", "2026-08-17", "2026-08-18"], [10.0, 0.0, -3.0])
        self.assertEqual([b.date for b in bars], ["2026-08-14"])
        self.assertEqual(gaps, 2)

    def test_missing_ohlc_falls_back_to_close(self):
        bars, _ = self.parse(["2026-08-18"], [10.0],
                             opens=[None], highs=[None], lows=[None])
        b = bars[0]
        self.assertEqual((b.open, b.high, b.low), (10.0, 10.0, 10.0))

    def test_null_volume_becomes_zero(self):
        bars, _ = self.parse(["2026-08-18"], [10.0], volumes=[None])
        self.assertEqual(bars[0].volume, 0.0)

    def test_output_is_sorted(self):
        bars, _ = self.parse(
            ["2026-08-18", "2026-08-14", "2026-08-17"], [12.0, 10.0, 11.0])
        self.assertEqual([b.date for b in bars],
                         ["2026-08-14", "2026-08-17", "2026-08-18"])

    def test_empty_and_malformed_payloads(self):
        for bad in ({}, {"chart": {}}, {"chart": {"result": None}},
                    {"chart": {"result": []}},
                    {"chart": {"result": [{"meta": {}}]}}):
            bars, gaps = YahooDirectProvider._parse(bad)
            self.assertEqual((bars, gaps), ([], 0))

    def test_duplicate_dates_collapse(self):
        bars, _ = self.parse(["2026-08-18", "2026-08-18"], [10.0, 11.0])
        self.assertEqual(len(bars), 1)


class TestThrottle(unittest.TestCase):
    def setUp(self):
        # penalise() logs a warning by design; keep the test output readable.
        logging.disable(logging.WARNING)

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def test_penalty_grows_and_caps(self):
        p = YahooDirectProvider(pause=0.0).throttle
        for _ in range(20):
            p.penalise()
        self.assertLessEqual(p.penalty, 5.0)
        self.assertGreater(p.penalty, 0.0)

    def test_global_rate_scales_with_workers(self):
        # 4 workers each pausing 0.5s should mean a request every 0.125s overall,
        # not every 0.5s.
        p = YahooDirectProvider(max_workers=4, pause=0.5)
        self.assertAlmostEqual(p.throttle.min_interval, 0.125)
        single = YahooDirectProvider(max_workers=1, pause=0.5)
        self.assertAlmostEqual(single.throttle.min_interval, 0.5)

    def test_wait_paces_requests(self):
        p = YahooDirectProvider(max_workers=1, pause=0.05).throttle
        start = time.monotonic()
        for _ in range(5):
            p.wait()
        self.assertGreaterEqual(time.monotonic() - start, 0.05 * 3)

    def test_relax_decays_penalty(self):
        p = YahooDirectProvider(pause=0.0).throttle
        p.penalise()
        before = p.penalty
        p.relax()
        self.assertLess(p.penalty, before)


class TestProviderSelection(unittest.TestCase):
    def test_default_is_pandas_free(self):
        from screener.config import Config
        from screener.providers.base import get_provider
        self.assertEqual(get_provider("", Config()).name, "yahoo-direct")
        self.assertEqual(get_provider("yahoo-direct", Config()).name, "yahoo-direct")

    def test_unknown_provider_rejected(self):
        from screener.config import Config
        from screener.providers.base import get_provider
        with self.assertRaises(ValueError):
            get_provider("bloomberg", Config())


if __name__ == "__main__":
    unittest.main(verbosity=2)
