"""Daily screener entry point.

    python -m screener.run                 # normal daily update
    python -m screener.run --full-refresh  # rebuild history from scratch
    python -m screener.run --skip-fetch    # recompute from the cache only
    python -m screener.run --limit 300 -v  # quick smoke test

Writes data/latest.json (consumed by the web app) and data/latest.csv.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta, timezone

from .config import CACHE_DIR, DATA_DIR, Config
from .metrics import compute_metrics, downsample, passes_liquidity
from .providers.base import get_provider
from .store import PriceStore
from .universe import Security, build_universe

log = logging.getLogger("screener")

# A symbol whose newest bar is older than this is treated as delisted/halted
# rather than as a live candidate.
STALE_CALENDAR_DAYS = 10


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("yfinance").setLevel(logging.ERROR)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("peewee").setLevel(logging.ERROR)


# --------------------------------------------------------------------- fetch
def plan_fetch(
    symbols: list[str],
    last_dates: dict[str, str],
    bar_counts: dict[str, int],
    cfg: Config,
    today: date,
    full_refresh: bool,
) -> tuple[list[str], list[str]]:
    """Split the universe into cold-start symbols and incremental top-ups.

    Widening the lookback windows is handled by the caller via the cache's
    lookback signature, which forces `full_refresh` exactly once. Checking each
    symbol's earliest bar instead would re-fetch every recent IPO forever, since
    their history legitimately starts after the window wants.
    """
    cold: list[str] = []
    warm: list[str] = []
    cold_cutoff = (today - timedelta(days=cfg.refresh_days * 4)).isoformat()
    for sym in symbols:
        last = last_dates.get(sym)
        have = bar_counts.get(sym, 0)
        if full_refresh or not last or have < cfg.min_bars() or last < cold_cutoff:
            cold.append(sym)
        else:
            warm.append(sym)
    return cold, warm


def _fetch_group(
    provider,
    store: PriceStore,
    symbols: list[str],
    start: date,
    today: date,
    label: str,
    chunk: int,
) -> int:
    """Fetch in chunks, committing each one before starting the next.

    A cold start over the full universe takes the better part of an hour. Buffering
    all of it in memory would mean one network hiccup throws the whole run away, so
    each chunk is persisted as it lands and an interrupted run simply resumes.
    """
    total = 0
    stored_symbols = 0
    for i in range(0, len(symbols), chunk):
        part = symbols[i:i + chunk]
        data = provider.fetch(part, start, today)
        total += store.upsert_many(data)
        stored_symbols += len(data)
        log.info("%s progress: %d/%d symbols, %d with data, %d bars stored",
                 label, min(i + chunk, len(symbols)), len(symbols),
                 stored_symbols, total)
    return total


def fetch_into_store(
    provider,
    store: PriceStore,
    cold: list[str],
    warm: list[str],
    cfg: Config,
    today: date,
) -> int:
    total = 0
    chunk = max(50, cfg.batch_size * 2)
    if cold:
        start = today - timedelta(days=cfg.history_days)
        log.info("Cold start: %d symbols from %s", len(cold), start)
        total += _fetch_group(provider, store, cold, start, today,
                              "Cold start", chunk)
    if warm:
        start = today - timedelta(days=cfg.refresh_days)
        log.info("Incremental: %d symbols from %s", len(warm), start)
        total += _fetch_group(provider, store, warm, start, today,
                              "Incremental", chunk)
    return total


# -------------------------------------------------------------- fundamentals
def attach_fundamentals(
    rows: list[dict],
    cached: dict[str, dict],
    fx: dict[str, float],
    cfg: Config,
    today: date,
) -> dict:
    """Fold cached fundamentals onto the screened rows and derive the target gap.

    Values are quoted in the listing's own currency, so a CAD name's target is
    compared against its CAD price. Market cap is additionally converted to USD
    so a single sort is meaningful across both markets.
    """
    stale_cutoff = (today - timedelta(days=cfg.fundamentals_max_age_days)).isoformat()
    stats = {"with_fundamentals": 0, "with_target": 0, "dropped_stale": 0,
             "currency_mismatch": 0}

    for row in rows:
        f = cached.get(row["symbol"])
        if not f:
            continue
        if (f.get("as_of") or "") < stale_cutoff:
            # Better to show nothing than a price target from weeks ago.
            stats["dropped_stale"] += 1
            continue

        target = f.get("target_mean")
        market_cap = f.get("market_cap")
        got_ccy = (f.get("currency") or "").upper()
        want_ccy = row["currency"]

        if target is not None and got_ccy and got_ccy != want_ccy:
            # Yahoo occasionally quotes a listing's financials in a different
            # currency than its price. Convert when we can, drop when we cannot,
            # because an unconverted target silently corrupts the upside column.
            src = fx.get("%sUSD" % got_ccy)
            dst = fx.get("%sUSD" % want_ccy)
            if src and dst:
                target = target * (src / dst)
                if market_cap is not None:
                    market_cap = market_cap * (src / dst)
            else:
                stats["currency_mismatch"] += 1
                target = None
                market_cap = None

        stats["with_fundamentals"] += 1
        row["forward_pe"] = _round(f.get("forward_pe"), 2)
        row["trailing_pe"] = _round(f.get("trailing_pe"), 2)
        row["peg"] = _round(f.get("peg"), 2)
        row["market_cap"] = _round(market_cap, 0)
        row["market_cap_usd"] = _round(
            market_cap * fx.get("%sUSD" % want_ccy, 1.0) if market_cap else None, 0)
        row["target_mean"] = _round(target, 2)
        row["analysts"] = f.get("analysts")

        # Gain to price target. Derived from the *rounded* target and price --
        # the same numbers the table displays -- so the column reconciles
        # exactly against the Target and Price cells rather than being off by
        # a rounding step on low-priced names.
        shown_target, shown_price = row["target_mean"], row["price"]
        if shown_target and shown_price:
            gain = (shown_target / shown_price - 1.0) * 100.0
            row["gain_to_target"] = round(gain, 2)
            stats["with_target"] += 1

    return stats


def _round(value, digits: int):
    if value is None:
        return None
    try:
        return round(float(value), digits) if digits else round(float(value))
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------- compute
def build_rows(
    store: PriceStore,
    securities: dict[str, Security],
    cfg: Config,
    fx: dict[str, float],
) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    stats = {
        "universe": len(securities),
        "with_data": 0,
        "insufficient_history": 0,
        "stale": 0,
        "passed_liquidity": 0,
    }
    sparklines: dict[str, list[float]] = {}
    market_last = ""

    for symbol, bars in store.iter_symbols(set(securities)):
        if not bars:
            continue
        stats["with_data"] += 1
        if bars[-1].date > market_last:
            market_last = bars[-1].date

        m = compute_metrics(
            bars,
            high_lookback=cfg.high_lookback,
            count_window=cfg.count_window,
            sma_window=cfg.sma_window,
            adv_window=cfg.adv_window,
            use_intraday_highs=cfg.use_intraday_highs,
        )
        if m is None:
            stats["insufficient_history"] += 1
            continue

        sec = securities[symbol]
        rate = fx.get("%sUSD" % sec.currency, 1.0)
        price_usd = m.price * rate

        # Apply the $5 floor in whichever currency the config asks for.
        price_for_filter = price_usd if cfg.price_filter_currency == "usd" else m.price
        if not passes_liquidity(
            m,
            min_price=cfg.min_price,
            min_avg_volume=cfg.min_avg_volume,
            min_avg_dollar_volume=cfg.min_avg_dollar_volume,
            price=price_for_filter,
        ):
            continue
        stats["passed_liquidity"] += 1

        row = {
            "symbol": symbol,
            "name": sec.name,
            "exchange": sec.exchange,
            "country": sec.country,
            "currency": sec.currency,
            "price": round(m.price, 4),
            "price_usd": round(price_usd, 4),
            "avg_volume": round(m.avg_volume or 0),
            "avg_dollar_volume": round(m.avg_dollar_volume or 0),
            "new_high_count": m.new_high_count,
            "complete": m.new_high_count_complete,
            "days_since_new_high": m.days_since_new_high,
            "last_new_high_date": m.last_new_high_date,
            "sma": round(m.sma, 4) if m.sma is not None else None,
            "above_sma": m.above_sma,
            "pct_vs_sma": round(m.pct_vs_sma, 2) if m.pct_vs_sma is not None else None,
            "days_above_sma": m.days_above_sma,
            "high_52w": round(m.high_52w, 4) if m.high_52w is not None else None,
            "pct_off_52w_high": (round(m.pct_off_52w_high, 2)
                                 if m.pct_off_52w_high is not None else None),
            "ret_1m": round(m.ret_1m, 2) if m.ret_1m is not None else None,
            "ret_3m": round(m.ret_3m, 2) if m.ret_3m is not None else None,
            "ret_6m": round(m.ret_6m, 2) if m.ret_6m is not None else None,
            "bars": m.bars,
            "last_date": m.last_date,
        }
        rows.append(row)
        sparklines[symbol] = [b.close for b in bars[-cfg.count_window:]]

    # Drop names that have stopped printing bars (delisted, halted, acquired).
    if market_last:
        cutoff = (date.fromisoformat(market_last)
                  - timedelta(days=STALE_CALENDAR_DAYS)).isoformat()
        fresh = [r for r in rows if r["last_date"] >= cutoff]
        stats["stale"] = len(rows) - len(fresh)
        rows = fresh
    stats["rows"] = len(rows)

    rows.sort(key=lambda r: (-r["new_high_count"], r.get("pct_vs_sma") or -999))

    for row in rows[:cfg.sparkline_top_n]:
        series = sparklines.get(row["symbol"])
        if series:
            row["spark"] = downsample(series, cfg.sparkline_points)

    stats["above_sma"] = sum(1 for r in rows if r["above_sma"])
    stats["below_sma"] = sum(1 for r in rows if r["above_sma"] is False)
    stats["with_new_highs"] = sum(1 for r in rows if r["new_high_count"] > 0)
    stats["market_last_date"] = market_last
    return rows, stats


# -------------------------------------------------------------------- output
def write_outputs(rows: list[dict], stats: dict, cfg: Config,
                  fx: dict, provider_name: str, elapsed: float) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "as_of": stats.get("market_last_date"),
        "provider": provider_name,
        "elapsed_seconds": round(elapsed, 1),
        "config": cfg.to_dict(),
        "fx": fx,
        "stats": stats,
        "rows": rows,
    }
    out_json = DATA_DIR / "latest.json"
    out_json.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    log.info("Wrote %s (%.1f MB, %d rows)",
             out_json.name, out_json.stat().st_size / 1_048_576, len(rows))

    csv_fields = [
        "symbol", "name", "exchange", "country", "currency", "price", "price_usd",
        "avg_volume", "new_high_count", "complete", "days_since_new_high",
        "last_new_high_date", "sma", "above_sma", "pct_vs_sma", "days_above_sma",
        "high_52w", "pct_off_52w_high", "ret_1m", "ret_3m", "ret_6m",
        "market_cap", "market_cap_usd", "forward_pe", "trailing_pe", "peg",
        "target_mean", "gain_to_target", "analysts", "last_date",
    ]
    out_csv = DATA_DIR / "latest.csv"
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    log.info("Wrote %s", out_csv.name)


# ----------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily new-highs momentum screener")
    parser.add_argument("--provider", default="",
                        help="yahoo-direct (default) or yfinance")
    parser.add_argument("--limit", type=int, default=0,
                        help="cap the universe (smoke testing)")
    parser.add_argument("--symbols", default="",
                        help="comma-separated symbols instead of the full universe")
    parser.add_argument("--skip-fetch", action="store_true",
                        help="recompute from the existing cache only")
    parser.add_argument("--full-refresh", action="store_true",
                        help="re-pull full history for every symbol")
    parser.add_argument("--no-prune", action="store_true")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    setup_logging(args.verbose)
    started = time.time()
    cfg = Config.load()
    today = date.today()

    # --- universe --------------------------------------------------------
    if args.symbols:
        wanted = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        securities = {
            s: Security(s, s, "Manual", "CA" if s.endswith((".TO", ".V")) else "US",
                        "CAD" if s.endswith((".TO", ".V")) else "USD")
            for s in wanted
        }
    else:
        universe = build_universe(cfg)
        if args.limit:
            universe = universe[:args.limit]
        securities = {s.symbol: s for s in universe}
    if not securities:
        log.error("Empty universe -- aborting without overwriting outputs.")
        return 2
    log.info("Universe: %d symbols", len(securities))

    store = PriceStore(CACHE_DIR / "prices.sqlite")
    try:
        provider = get_provider(args.provider or cfg.provider, cfg)

        # --- fetch --------------------------------------------------------
        signature = cfg.lookback_signature()
        cached_signature = store.get_meta("lookback_signature")
        full_refresh = args.full_refresh
        # A missing signature means the cache predates this check, so its depth
        # is unknown and must be assumed insufficient. On an empty cache the
        # forced refresh is a no-op, since every symbol is cold anyway.
        if cached_signature != signature:
            log.warning(
                "Cache lookback signature %s != %s: backfilling deeper history",
                cached_signature or "(none)", signature,
            )
            full_refresh = True

        if not args.skip_fetch:
            cold, warm = plan_fetch(
                list(securities), store.last_dates(), store.bar_counts(),
                cfg, today, full_refresh,
            )
            log.info("Fetch plan: %d cold, %d incremental", len(cold), len(warm))
            fetch_into_store(provider, store, cold, warm, cfg, today)
            store.set_meta("last_fetch", datetime.now(timezone.utc).isoformat())
            store.set_meta("lookback_signature", signature)
        else:
            log.info("--skip-fetch: computing from cache only")

        # --- housekeeping -------------------------------------------------
        # --symbols/--limit deliberately screen a subset, so everything else in
        # the cache would look delisted. Pruning there would throw away the
        # whole universe's history to satisfy a smoke test.
        partial = bool(args.symbols or args.limit)
        if partial and not args.no_prune:
            log.info("Partial universe: skipping prune to protect the cache")
        if not args.no_prune and not partial:
            cutoff = (today - timedelta(days=cfg.history_days + 30)).isoformat()
            removed = store.prune_before(cutoff)
            gone = set(store.last_dates()) - set(securities)
            dropped = store.drop_symbols(gone)
            if removed or dropped:
                log.info("Pruned %d stale bars, %d delisted symbols", removed, dropped)

        log.info("Cache: %s", store.stats())

        # --- fx -----------------------------------------------------------
        fx = {"USDUSD": 1.0}
        if any(s.currency == "CAD" for s in securities.values()):
            rate = provider.fx_rate("CADUSD") if not args.skip_fetch else None
            fx["CADUSD"] = rate if rate else 0.73   # fallback keeps the run alive
            if not rate:
                log.warning("Using fallback CAD/USD rate %.4f", fx["CADUSD"])

        # --- compute ------------------------------------------------------
        rows, stats = build_rows(store, securities, cfg, fx)
        log.info("Screen: %s", stats)
        if not rows:
            log.error("No rows passed the screen -- refusing to overwrite outputs.")
            return 3

        # --- fundamentals -------------------------------------------------
        # Deliberately after the screen: only the ~2k names that survived the
        # liquidity filter need a quoteSummary call, not the whole universe.
        if cfg.fetch_fundamentals and not args.skip_fetch:
            fetcher = getattr(provider, "fetch_fundamentals", None)
            if fetcher is None:
                log.warning("Provider %s has no fundamentals support", provider.name)
            else:
                log.info("Fundamentals: fetching for %d screened symbols", len(rows))
                fresh = fetcher(
                    [r["symbol"] for r in rows],
                    pause=cfg.fundamentals_pause,
                    workers=cfg.fundamentals_workers,
                )
                stamp = today.isoformat()
                for f in fresh.values():
                    f["as_of"] = stamp
                store.upsert_fundamentals(fresh)
                log.info("Fundamentals: stored %d symbols", len(fresh))

        if cfg.fetch_fundamentals:
            fstats = attach_fundamentals(
                rows, store.load_fundamentals(), fx, cfg, today)
            stats.update(fstats)
            log.info("Fundamentals: %s", fstats)

        write_outputs(rows, stats, cfg, fx, provider.name, time.time() - started)
    finally:
        store.close()

    log.info("Done in %.1fs", time.time() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
