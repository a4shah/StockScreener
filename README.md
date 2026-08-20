# New Highs Momentum Screener

A daily stock screener for US and Canadian equities that ranks names by how
persistently they have been making new 52-week highs, and flags whether each one
is still holding its 100-day SMA.

The premise: stocks that make new highs *repeatedly* tend to keep going. One
breakout is noise; 70 new-high days in a year is a trend. The 100-day SMA is
the exit metric — a leader that loses it has changed character.

**This is a research tool, not investment advice.**

---

## The screen

| Step | Rule |
|---|---|
| **Universe** | US common stocks (Nasdaq, NYSE, NYSE American, Cboe, IEX) + Canadian (TSX, TSX Venture). ETFs, warrants, units, rights and preferreds excluded. ~8,300 symbols. |
| **Liquidity** | Price **> $5.00** and 20-day average volume **> 500,000** shares. |
| **Momentum** | **New Highs** = the number of sessions in the last **252 trading days** (~1 year) whose close exceeded *every* close of the preceding **252 sessions** (~52 weeks). |
| **Fundamentals** | Market cap, forward P/E, PEG and the mean 1-year analyst price target, pulled from Yahoo Finance for every name that clears the liquidity screen. |
| **Exit metric** | 100-day simple moving average. |
| **Status** | Whether the latest close is **above** or **below** that SMA. |

Notes on the definitions:

- **Strictly greater.** A close equal to the prior high is not a new high, and a
  price of exactly $5.00 or volume of exactly 500,000 fails the liquidity screen.
- **The current bar is excluded from its own lookback**, so "new high" means
  higher than anything in the preceding 52 weeks.
- **Trading days, not calendar days.** All windows count bars.
- **Split-adjusted, not dividend-adjusted.** The raw close is used rather than
  the adjusted close, deliberately: a new high should mean the price actually
  printed a new high, not that it would have with dividends reinvested.
- Names with fewer than 504 sessions of history (252 + 252) still get scored, but
  over a shorter window; the UI marks them with an asterisk.
- Canadian prices are in CAD. By default the $5 floor is applied in the local
  currency — see `price_filter_currency` below to apply it in USD instead.

## Extra columns the screen also gives you

`Last High` (trading days since the most recent new high), `vs SMA` (% above or
below), `Held` (consecutive sessions on the current side of the SMA), 1M/3M/6M
returns, `% off 52-week high`, 20-day average volume, and a 1-year sparkline.

From Yahoo Finance: `Mkt Cap`, `Fwd P/E`, `PEG`, `Target` (mean 1-year analyst
price target) and `To Target` = `Target / Price - 1`, as a percentage.

Two currency notes on those. `Target` is in the listing's own currency, so a TSX
name is compared against its CAD price and `To Target` is directly checkable
against the `Price` column. `Mkt Cap` is the one column converted to USD, so
that sorting it ranks US and Canadian names against each other rather than
interleaving two currencies; the raw figure is in `market_cap` in the CSV.

---

## Quick start

```bash
pip install -r requirements.txt
```

That is `requests` and nothing else. The screening math, the price cache and the
web app have no third-party dependencies at all — no pandas, no numpy. This is
deliberate: it keeps the whole thing runnable on locked-down machines, and it
means the tests run anywhere.

Preview the interface immediately with synthetic data:

```bash
python tools/make_demo_data.py
```

Run the real screen (first run downloads ~14 months of history for the whole
universe and takes roughly 25–35 minutes; later runs take a few minutes because
only the newest sessions are fetched):

```bash
python -m screener.run
```

Then serve the site locally:

```bash
python -m http.server 8000
```

and open <http://localhost:8000/web/>.

### Useful flags

```bash
python -m screener.run --limit 300 -v      # quick smoke test
python -m screener.run --symbols AAPL,SHOP.TO,NVDA
python -m screener.run --skip-fetch        # recompute from cache, no network
python -m screener.run --full-refresh      # rebuild all history
python -m screener.universe                # print the universe, no price data
```

---

## Daily updates on GitHub Actions

The repo ships with a workflow that runs the screen every weekday at 22:30 UTC
and publishes the site to GitHub Pages.

1. Push this repo to GitHub.
2. **Settings → Pages → Source: GitHub Actions.**
3. **Actions → Daily screen → Run workflow** to seed the price cache. This first
   run is the slow one.

After that it runs itself. The sqlite price cache is stored with
`actions/cache`, so subsequent runs only fetch the last few sessions. Results are
also attached to each run as a downloadable artifact for 90 days.

The schedule is deliberately after both closes. GitHub cron is UTC and does not
follow daylight saving, so `30 22` lands at 18:30 ET in summer and 17:30 ET in
winter.

---

## Configuration

Every knob lives in `screener/config.py`. Override without editing code by
creating `screener.json` in the repo root:

```json
{
  "min_price": 10.0,
  "min_avg_volume": 1000000,
  "high_lookback": 126,
  "count_window": 120,
  "sma_window": 200,
  "include_tsxv": false,
  "price_filter_currency": "usd"
}
```

Or with environment variables: `SCREENER_MIN_PRICE=10`, `SCREENER_SMA_WINDOW=200`.

Settings worth knowing:

| Key | Default | Effect |
|---|---|---|
| `provider` | `"yahoo-direct"` | `"yfinance"` switches to the pandas-based adapter. |
| `max_workers` / `request_pause` | `4` / `0.5` | Concurrency, and the pause each worker takes between requests. Together they set the global rate: `max_workers / request_pause`, so the defaults are ~8 requests/sec (measured ~5 symbols/sec end to end). Pushing this up risks HTTP 429; the client detects that and slows itself down automatically. |
| `high_lookback` | `252` | Lookback defining a "new high". Set `126` for 6-month highs. |
| `count_window` | `252` | How far back new-high days are counted. |
| `history_days` | `780` | Calendar days pulled on a cold start. Must cover `high_lookback + count_window` trading days; the screener backfills automatically if you widen either window. |
| `fetch_fundamentals` | `true` | Set `false` to skip the Yahoo fundamentals pass and drop those five columns. |
| `sma_window` | `100` | The exit moving average. |
| `use_intraday_highs` | `false` | Compare intraday highs instead of closes. Noisier. |
| `include_tsxv` | `true` | TSX Venture adds ~1,400 mostly illiquid names. Setting this `false` roughly halves Canadian fetch time. |
| `price_filter_currency` | `"local"` | `"usd"` converts CAD prices before applying the $5 floor. |
| `min_avg_dollar_volume` | `0` | Optional secondary liquidity screen, in dollars/day. |

---

## Layout

```
screener/
  config.py      all tunable parameters
  universe.py    Nasdaq Trader + TSX/TSXV directory scraping
  providers/
    base.py         provider interface (swap in a paid vendor here)
    yahoo_direct.py default: Yahoo chart API over plain requests
    yahoo.py        optional yfinance adapter — the only module importing pandas
  metrics.py     the screening math (pure stdlib)
  store.py       incremental sqlite price cache (pure stdlib)
  run.py         orchestrator -> data/latest.json + latest.csv
web/             static single-page app (no build step)
tools/           demo-data generator
tests/           63 unit tests, no dependencies required
data/cache/      sqlite price cache (gitignored)
```

The screening math and the cache are deliberately dependency-free: the part that
decides what you look at should be runnable and testable anywhere.

```bash
python -m unittest discover -s tests -v
```

---

## Data source

Two providers ship in the box:

| `--provider` | Needs | Notes |
|---|---|---|
| `yahoo-direct` *(default)* | `requests` | Calls Yahoo's chart endpoint directly. No pandas. |
| `yfinance` | `pandas`, `numpy` | `pip install -r requirements-yfinance.txt`. Kept as a fallback if Yahoo changes its chart API. |

Yahoo is free but unofficial: it rate limits, and it will occasionally return a
`null` close for a scattered session — and *which* sessions come back null
varies between requests. Two things absorb that:

- Cold-start fetches request each symbol twice and union the results.
- The sqlite cache upserts and never deletes, so a session that came back empty
  once is filled in the next time it arrives populated.

Residual gaps are on the order of 1% of bars and move a 100-day SMA by well under
0.1%. All windows are counted in *available bars*, so a gap makes a window span
slightly more calendar time.

To use a paid vendor, implement `fetch` and `fx_rate` from
`screener/providers/base.py`, return plain `Bar` objects, and register it in
`get_provider`. Nothing else changes. Coverage of TSX Venture names in particular
varies a lot between vendors — check before you pay.

### Partial bars

Run the screen intraday and Yahoo's newest "bar" is a live, incomplete print: its
volume is understated and its close is just the last trade. That would corrupt
the 20-day average volume and could manufacture a new high, so the provider drops
it whenever the exchange has not yet reached its regular close.

---

## Caveats

- End-of-day data only. There is no intraday or real-time component.
- Yahoo data contains occasional bad prints and gaps. Cross-check anything before
  acting on it.
- The universe is built from exchange directories; recent IPOs may lag by a day
  and names with under ~5 months of history are scored on a shorter window.
- Delisted or halted names stop printing bars and are dropped after 10 calendar
  days of staleness.
- Survivorship: the screen reflects today's listed universe, so this is not a
  backtest and should not be read as one.
