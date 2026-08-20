"""Store + end-to-end screening tests.

Exercises the real sqlite cache and the real row-building path with synthetic
price series, so the whole pipeline below the network layer is covered.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from screener.config import Config  # noqa: E402
from screener.metrics import Bar  # noqa: E402
from screener.run import (  # noqa: E402
    attach_fundamentals,
    build_rows,
    fetch_into_store,
    plan_fetch,
)
from screener.store import PriceStore  # noqa: E402
from screener.universe import Security, _looks_like_common_stock, _to_yahoo_ca, _to_yahoo_us  # noqa: E402


def series(closes: list[float], volume: float = 1_000_000.0,
           end: date | None = None) -> list[Bar]:
    """Build bars on consecutive weekdays ending at `end`."""
    end = end or date.today()
    days: list[date] = []
    d = end
    while len(days) < len(closes):
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    return [
        Bar(day.isoformat(), c, c, c, c, volume)
        for day, c in zip(days, closes)
    ]


class TestPriceStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PriceStore(Path(self.tmp.name) / "p.sqlite")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_roundtrip(self):
        bars = series([10.0, 11.0, 12.0])
        self.store.upsert("AAA", bars)
        got = self.store.load("AAA")
        self.assertEqual([b.close for b in got], [10.0, 11.0, 12.0])
        self.assertEqual([b.date for b in got], [b.date for b in bars])

    def test_upsert_is_idempotent_and_updates(self):
        bars = series([10.0, 11.0, 12.0])
        self.store.upsert("AAA", bars)
        self.store.upsert("AAA", bars)
        self.assertEqual(len(self.store.load("AAA")), 3)

        revised = [Bar(bars[-1].date, 1, 1, 1, 99.0, 5.0)]
        self.store.upsert("AAA", revised)
        got = self.store.load("AAA")
        self.assertEqual(len(got), 3, "revision must not duplicate the bar")
        self.assertEqual(got[-1].close, 99.0, "later fetch must win")

    def test_last_dates_and_counts(self):
        self.store.upsert("AAA", series([1.0, 2.0, 3.0]))
        self.store.upsert("BBB", series([1.0]))
        self.assertEqual(self.store.bar_counts(), {"AAA": 3, "BBB": 1})
        self.assertEqual(set(self.store.last_dates()), {"AAA", "BBB"})

    def test_iter_symbols_streams_in_order(self):
        self.store.upsert("BBB", series([1.0, 2.0]))
        self.store.upsert("AAA", series([3.0, 4.0]))
        out = list(self.store.iter_symbols())
        self.assertEqual([s for s, _ in out], ["AAA", "BBB"])
        self.assertEqual([b.close for b in out[0][1]], [3.0, 4.0])

    def test_iter_symbols_filters(self):
        self.store.upsert("AAA", series([1.0]))
        self.store.upsert("BBB", series([1.0]))
        out = list(self.store.iter_symbols({"BBB"}))
        self.assertEqual([s for s, _ in out], ["BBB"])

    def test_prune_and_drop(self):
        bars = series([1.0] * 10)
        self.store.upsert("AAA", bars)
        removed = self.store.prune_before(bars[5].date)
        self.assertEqual(removed, 5)
        self.assertEqual(len(self.store.load("AAA")), 5)
        self.store.drop_symbols({"AAA"})
        self.assertEqual(self.store.load("AAA"), [])

    def test_meta(self):
        self.store.set_meta("last_fetch", "x")
        self.store.set_meta("last_fetch", "y")
        self.assertEqual(self.store.get_meta("last_fetch"), "y")
        self.assertIsNone(self.store.get_meta("nope"))


class TestPlanFetch(unittest.TestCase):
    def test_splits_cold_from_warm(self):
        cfg = Config()
        today = date(2026, 8, 19)
        recent = (today - timedelta(days=1)).isoformat()
        old = (today - timedelta(days=200)).isoformat()
        last = {"WARM": recent, "OLD": old, "THIN": recent}
        counts = {"WARM": 400, "OLD": 400, "THIN": 5}
        cold, warm = plan_fetch(
            ["WARM", "OLD", "THIN", "NEW"], last, counts, cfg, today, False)
        self.assertEqual(warm, ["WARM"])
        self.assertEqual(sorted(cold), ["NEW", "OLD", "THIN"])

    def test_full_refresh_makes_everything_cold(self):
        cfg = Config()
        today = date(2026, 8, 19)
        last = {"A": today.isoformat()}
        cold, warm = plan_fetch(["A"], last, {"A": 400}, cfg, today, True)
        self.assertEqual((cold, warm), (["A"], []))


class FakeProvider:
    """Records the symbols it was asked for, and can fail partway through."""
    name = "fake"

    def __init__(self, fail_after: int | None = None, n_bars: int = 10):
        self.calls: list[list[str]] = []
        self.fail_after = fail_after
        self.n_bars = n_bars
        self._served = 0

    def fetch(self, symbols, start, end):
        if self.fail_after is not None and self._served >= self.fail_after:
            raise RuntimeError("network died")
        self.calls.append(list(symbols))
        self._served += len(symbols)
        closes = [10.0 + i for i in range(self.n_bars)]
        return {s: series(closes) for s in symbols}

    def fx_rate(self, pair):
        return 0.73


class TestFetchIntoStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PriceStore(Path(self.tmp.name) / "p.sqlite")
        self.cfg = Config()
        self.cfg.batch_size = 25          # -> chunks of 50

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_fetches_in_chunks(self):
        syms = ["S%03d" % i for i in range(120)]
        p = FakeProvider()
        fetch_into_store(p, self.store, syms, [], self.cfg, date.today())
        self.assertEqual([len(c) for c in p.calls], [50, 50, 20])
        self.assertEqual(len(self.store.bar_counts()), 120)

    def test_progress_survives_a_mid_run_failure(self):
        syms = ["S%03d" % i for i in range(120)]
        p = FakeProvider(fail_after=50)
        with self.assertRaises(RuntimeError):
            fetch_into_store(p, self.store, syms, [], self.cfg, date.today())
        # The first committed chunk must still be in the cache.
        self.assertEqual(len(self.store.bar_counts()), 50)

    def test_resume_treats_stored_symbols_as_warm(self):
        syms = ["S%03d" % i for i in range(120)]
        p = FakeProvider(fail_after=50)
        with self.assertRaises(RuntimeError):
            fetch_into_store(p, self.store, syms, [], self.cfg, date.today())
        cfg = Config()
        # min_bars() == max(sma, lookback) + 5, so 10 stored bars clear the bar.
        cfg.sma_window, cfg.high_lookback = 2, 2
        cold, warm = plan_fetch(syms, self.store.last_dates(),
                                self.store.bar_counts(), cfg, date.today(), False)
        self.assertEqual(len(warm), 50, "already-fetched symbols resume as warm")
        self.assertEqual(len(cold), 70)


class TestBuildRows(unittest.TestCase):
    """Seed a store with hand-built series and check who survives the screen."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PriceStore(Path(self.tmp.name) / "p.sqlite")
        self.cfg = Config()
        self.end = date.today()

        # Series run 600 bars so they span the full 252 + 252 window.
        # WINNER: strong uptrend, liquid -> many new highs, above SMA
        self.store.upsert("WINNER", series(
            [10.0 + i * 0.5 for i in range(600)], 2_000_000, self.end))
        # FADER: rose then rolled over -> new highs earlier, now below SMA
        fader = [10.0 + i * 0.5 for i in range(450)] + \
                [234.5 - i * 0.8 for i in range(150)]
        self.store.upsert("FADER", series(fader, 2_000_000, self.end))
        # FLAT: no new highs
        self.store.upsert("FLAT", series([50.0] * 600, 2_000_000, self.end))
        # PENNY: uptrend but under $5
        self.store.upsert("PENNY", series(
            [0.5 + i * 0.001 for i in range(600)], 5_000_000, self.end))
        # THIN: uptrend but illiquid
        self.store.upsert("THIN", series(
            [10.0 + i * 0.5 for i in range(600)], 1_000, self.end))
        # SHORT: not enough history
        self.store.upsert("SHORT", series([10.0] * 40, 2_000_000, self.end))
        # DEAD: good series but stopped printing months ago
        self.store.upsert("DEAD", series(
            [10.0 + i * 0.5 for i in range(600)], 2_000_000,
            self.end - timedelta(days=90)))

        self.securities = {
            s: Security(s, s + " Inc", "Nasdaq", "US", "USD")
            for s in ["WINNER", "FADER", "FLAT", "PENNY", "THIN", "SHORT", "DEAD"]
        }

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def rows(self):
        return build_rows(self.store, self.securities, self.cfg, {"USDUSD": 1.0})

    def test_only_liquid_live_names_survive(self):
        rows, stats = self.rows()
        symbols = {r["symbol"] for r in rows}
        self.assertEqual(symbols, {"WINNER", "FADER", "FLAT"})
        self.assertNotIn("PENNY", symbols)   # price <= $5
        self.assertNotIn("THIN", symbols)    # ADV <= 500k
        self.assertNotIn("SHORT", symbols)   # insufficient history
        self.assertNotIn("DEAD", symbols)    # stale
        self.assertEqual(stats["insufficient_history"], 1)
        self.assertEqual(stats["stale"], 1)
        self.assertEqual(stats["rows"], 3)

    def test_sorted_by_new_high_count_desc(self):
        rows, _ = self.rows()
        counts = [r["new_high_count"] for r in rows]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(rows[0]["symbol"], "WINNER")

    def test_winner_shape(self):
        rows, _ = self.rows()
        w = next(r for r in rows if r["symbol"] == "WINNER")
        self.assertEqual(w["new_high_count"], 252)
        self.assertTrue(w["above_sma"])
        self.assertTrue(w["complete"])
        self.assertEqual(w["days_since_new_high"], 0)
        self.assertGreater(w["pct_vs_sma"], 0)
        self.assertIn("spark", w)
        self.assertEqual(len(w["spark"]), self.cfg.sparkline_points)

    def test_fader_is_the_exit_case(self):
        rows, _ = self.rows()
        f = next(r for r in rows if r["symbol"] == "FADER")
        self.assertGreater(f["new_high_count"], 0, "it did make highs recently")
        self.assertFalse(f["above_sma"], "but it has lost its 100-day SMA")
        self.assertLess(f["pct_vs_sma"], 0)

    def test_stats_tally(self):
        _, stats = self.rows()
        self.assertEqual(stats["universe"], 7)
        self.assertEqual(stats["above_sma"] + stats["below_sma"], stats["rows"])

    def test_currency_conversion_gates_on_usd(self):
        # A CAD name at C$6 is under US$5 once converted at 0.72.
        self.store.upsert("CAD.TO", series(
            [6.0 + i * 0.001 for i in range(600)], 2_000_000, self.end))
        secs = dict(self.securities)
        secs["CAD.TO"] = Security("CAD.TO", "Cad Co", "TSX", "CA", "CAD")

        self.cfg.price_filter_currency = "local"
        rows, _ = build_rows(self.store, secs, self.cfg, {"USDUSD": 1.0, "CADUSD": 0.72})
        self.assertIn("CAD.TO", {r["symbol"] for r in rows})

        self.cfg.price_filter_currency = "usd"
        rows, _ = build_rows(self.store, secs, self.cfg, {"USDUSD": 1.0, "CADUSD": 0.72})
        self.assertNotIn("CAD.TO", {r["symbol"] for r in rows})


class TestUniverseHelpers(unittest.TestCase):
    def test_us_symbol_normalisation(self):
        self.assertEqual(_to_yahoo_us("AAPL"), "AAPL")
        self.assertEqual(_to_yahoo_us("BRK.B"), "BRK-B")
        self.assertIsNone(_to_yahoo_us("ABCD.WS"), )   # warrant
        self.assertIsNone(_to_yahoo_us("ABC$A"))       # preferred

    def test_ca_symbol_normalisation(self):
        self.assertEqual(_to_yahoo_ca("SHOP", ".TO"), "SHOP.TO")
        self.assertEqual(_to_yahoo_ca("CCL.B", ".TO"), "CCL-B.TO")
        self.assertIsNone(_to_yahoo_ca("BCE.PR.A", ".TO"))  # preferred series

    def test_name_exclusions(self):
        cfg = Config()
        self.assertTrue(_looks_like_common_stock("Apple Inc. Common Stock", cfg))
        self.assertFalse(_looks_like_common_stock("Acme Corp Warrant", cfg))
        self.assertFalse(_looks_like_common_stock("iShares Core S&P 500", cfg))
        self.assertFalse(_looks_like_common_stock("Big Bank 6% Notes due 2030", cfg))


class TestAttachFundamentals(unittest.TestCase):
    """Folding Yahoo fundamentals onto screened rows, including currency edges."""

    def setUp(self):
        self.cfg = Config()
        self.today = date(2026, 8, 20)
        self.fresh = self.today.isoformat()
        self.fx = {"USDUSD": 1.0, "CADUSD": 0.72}

    def row(self, symbol="AAA", price=100.0, currency="USD"):
        return {"symbol": symbol, "price": price, "currency": currency}

    def fund(self, **kw):
        base = {"as_of": self.fresh, "forward_pe": 20.0, "trailing_pe": 25.0,
                "peg": 1.5, "market_cap": 1e9, "target_mean": 130.0,
                "analysts": 12, "currency": "USD"}
        base.update(kw)
        return base

    def test_gain_to_target_is_a_percentage(self):
        rows = [self.row(price=100.0)]
        stats = attach_fundamentals(
            rows, {"AAA": self.fund(target_mean=130.0)}, self.fx, self.cfg, self.today)
        self.assertAlmostEqual(rows[0]["gain_to_target"], 30.0)
        self.assertEqual(stats["with_target"], 1)

    def test_downside_target_is_negative(self):
        rows = [self.row(price=100.0)]
        attach_fundamentals(
            rows, {"AAA": self.fund(target_mean=80.0)}, self.fx, self.cfg, self.today)
        self.assertAlmostEqual(rows[0]["gain_to_target"], -20.0)

    def test_fields_are_copied_through(self):
        rows = [self.row()]
        attach_fundamentals(rows, {"AAA": self.fund()}, self.fx, self.cfg, self.today)
        r = rows[0]
        self.assertEqual(r["forward_pe"], 20.0)
        self.assertEqual(r["peg"], 1.5)
        self.assertEqual(r["market_cap"], 1e9)
        self.assertEqual(r["analysts"], 12)

    def test_missing_target_leaves_no_gain(self):
        rows = [self.row()]
        stats = attach_fundamentals(
            rows, {"AAA": self.fund(target_mean=None)}, self.fx, self.cfg, self.today)
        self.assertNotIn("gain_to_target", rows[0])
        self.assertEqual(stats["with_target"], 0)
        self.assertEqual(stats["with_fundamentals"], 1)

    def test_symbol_without_fundamentals_is_untouched(self):
        rows = [self.row()]
        stats = attach_fundamentals(rows, {}, self.fx, self.cfg, self.today)
        self.assertNotIn("forward_pe", rows[0])
        self.assertEqual(stats["with_fundamentals"], 0)

    def test_stale_fundamentals_are_dropped(self):
        old = (self.today - timedelta(days=30)).isoformat()
        rows = [self.row()]
        stats = attach_fundamentals(
            rows, {"AAA": self.fund(as_of=old)}, self.fx, self.cfg, self.today)
        self.assertNotIn("forward_pe", rows[0],
                         "a month-old price target must not be shown as current")
        self.assertEqual(stats["dropped_stale"], 1)

    def test_cad_listing_uses_cad_target_directly(self):
        rows = [self.row(symbol="RY.TO", price=200.0, currency="CAD")]
        attach_fundamentals(
            rows, {"RY.TO": self.fund(target_mean=240.0, market_cap=1e9,
                                      currency="CAD")},
            self.fx, self.cfg, self.today)
        self.assertAlmostEqual(rows[0]["gain_to_target"], 20.0)
        self.assertAlmostEqual(rows[0]["market_cap"], 1e9)
        self.assertAlmostEqual(rows[0]["market_cap_usd"], 7.2e8)

    def test_currency_mismatch_is_converted(self):
        # CAD listing whose financials Yahoo reports in USD.
        rows = [self.row(symbol="XX.TO", price=100.0, currency="CAD")]
        attach_fundamentals(
            rows, {"XX.TO": self.fund(target_mean=72.0, currency="USD")},
            self.fx, self.cfg, self.today)
        # US$72 -> C$100, i.e. flat against a C$100 price.
        self.assertAlmostEqual(rows[0]["target_mean"], 100.0)
        self.assertAlmostEqual(rows[0]["gain_to_target"], 0.0)

    def test_unconvertible_currency_is_dropped_not_guessed(self):
        rows = [self.row(symbol="XX.TO", price=100.0, currency="CAD")]
        stats = attach_fundamentals(
            rows, {"XX.TO": self.fund(target_mean=90.0, currency="GBP")},
            self.fx, self.cfg, self.today)
        self.assertIsNone(rows[0]["target_mean"])
        self.assertNotIn("gain_to_target", rows[0])
        self.assertEqual(stats["currency_mismatch"], 1)


class TestLookbackSignature(unittest.TestCase):
    def test_signature_changes_with_the_window(self):
        a = Config()
        b = Config()
        self.assertEqual(a.lookback_signature(), b.lookback_signature())
        b.count_window = 120
        self.assertNotEqual(a.lookback_signature(), b.lookback_signature())

    def test_default_windows_are_52_week(self):
        cfg = Config()
        self.assertEqual(cfg.high_lookback, 252)
        self.assertEqual(cfg.count_window, 252)
        self.assertEqual(cfg.bars_required(), 504)
        # history_days must cover 504 trading days of calendar time.
        self.assertGreaterEqual(cfg.history_days, 504 * 7 / 5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
