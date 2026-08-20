"""Yahoo Finance provider that talks to the chart endpoint directly.

This is the default provider. It uses nothing but `requests` and the standard
library, which means the entire pipeline -- fetch, cache and screen -- runs
without pandas or numpy. That matters on locked-down machines (Windows Smart App
Control blocks unsigned native wheels) and it removes yfinance's shape-shifting
output from the critical path.

The endpoint is public and unauthenticated but rate limited, so requests are
throttled and back off on HTTP 429.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from ..metrics import Bar

log = logging.getLogger(__name__)

HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
CHART = "%s/v8/finance/chart/%s"
QUOTE_SUMMARY = "%s/v10/finance/quoteSummary/%s"
GETCRUMB = "https://query2.finance.yahoo.com/v1/test/getcrumb"
# This host answers 404 but is the one that still hands out the A1/A3 session
# cookie the crumb is bound to; the finance.yahoo.com pages set no cookies.
COOKIE_SEED = "https://fc.yahoo.com/"
SUMMARY_MODULES = "price,summaryDetail,defaultKeyStatistics,financialData"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}


class _Throttle:
    """Global pacing across worker threads, with adaptive backoff on 429.

    `min_interval` is the gap between *consecutive requests overall*, not per
    thread: every worker draws its slot from the same schedule, so the whole
    run is capped at 1/min_interval requests per second.
    """

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self.penalty = 0.0
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            gap = self.min_interval + self.penalty
            start = max(now, self._next)
            self._next = start + gap
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay + random.uniform(0, 0.05))

    def penalise(self) -> None:
        with self._lock:
            self.penalty = min(self.penalty * 2 + 0.25, 5.0)
            log.warning("  rate limited -- pacing slowed to %.2fs/request",
                        self.min_interval + self.penalty)

    def relax(self) -> None:
        with self._lock:
            if self.penalty:
                self.penalty = max(0.0, self.penalty * 0.9 - 0.01)


class YahooDirectProvider:
    name = "yahoo-direct"

    def __init__(
        self,
        batch_size: int = 250,
        max_workers: int = 4,
        pause: float = 0.5,
        max_retries: int = 3,
    ) -> None:
        self.batch_size = batch_size          # progress-reporting granularity
        self.max_workers = max(1, max_workers)
        self.max_retries = max_retries
        # `pause` is the intended gap per worker, so N workers running at that
        # cadence means a global request every pause/N seconds. Throttling on
        # the raw pause instead would silently cap the whole run at 1/pause
        # requests per second no matter how many workers were configured.
        self.throttle = _Throttle(max(0.0, pause) / self.max_workers)
        self._local = threading.local()
        # quoteSummary requires a crumb tied to a session cookie; both are
        # obtained once and shared by every worker thread.
        self._crumb: str | None = None
        self._cookies: dict[str, str] = {}
        self._auth_lock = threading.Lock()

    # ---------------------------------------------------------------- session
    def _session(self):
        s = getattr(self._local, "session", None)
        if s is None:
            import requests
            s = requests.Session()
            s.headers.update(HEADERS)
            self._local.session = s
        if self._cookies:
            s.cookies.update(self._cookies)
        return s

    # ------------------------------------------------------------------- auth
    def _ensure_auth(self, force: bool = False) -> str | None:
        """Obtain (or refresh) Yahoo's crumb plus its paired cookie.

        The crumb is only valid alongside the cookie handed out with it, so both
        are captured in one exchange. Returns None if Yahoo declines, in which
        case fundamentals are simply skipped rather than failing the run.
        """
        with self._auth_lock:
            if self._crumb and not force:
                return self._crumb
            import requests

            try:
                s = requests.Session()
                s.headers.update(HEADERS)
                s.get(COOKIE_SEED, timeout=25)
                resp = s.get(GETCRUMB, timeout=25)
                crumb = (resp.text or "").strip()
                # A valid crumb is a short opaque token; an HTML page or an
                # empty body means Yahoo redirected us to a consent wall.
                if not crumb or len(crumb) > 32 or "<" in crumb:
                    log.warning("Could not obtain a Yahoo crumb (got %r)",
                                crumb[:40])
                    self._crumb = None
                    return None
                self._crumb = crumb
                self._cookies = requests.utils.dict_from_cookiejar(s.cookies)
                log.info("Yahoo fundamentals auth acquired (%d cookies)",
                         len(self._cookies))
                return self._crumb
            except Exception as exc:  # noqa: BLE001 - fundamentals are optional
                log.warning("Yahoo crumb bootstrap failed: %s", exc)
                self._crumb = None
                return None

    # ------------------------------------------------------------------ fetch
    def fetch(
        self,
        symbols: list[str],
        start: date,
        end: date,
    ) -> dict[str, list[Bar]]:
        symbols = list(dict.fromkeys(symbols))
        period1 = int(datetime.combine(start, datetime.min.time(),
                                       tzinfo=timezone.utc).timestamp())
        # +2 days of headroom so the newest session is always inside the range.
        period2 = int(datetime.combine(end + timedelta(days=2), datetime.min.time(),
                                       tzinfo=timezone.utc).timestamp())

        # Yahoo intermittently returns null closes for scattered sessions, and
        # which sessions are null varies between requests. On a cold start those
        # gaps get baked into the cache, so wide ranges are fetched twice and
        # unioned. Daily top-ups do not need this: the cache upserts, so a gap
        # fills itself the next time that session comes back populated.
        wide = (period2 - period1) > 60 * 86400
        passes = 2 if wide else 1

        out: dict[str, list[Bar]] = {}
        done = 0
        step = max(1, self.batch_size)

        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
            for symbol, bars in zip(
                symbols,
                pool.map(lambda s: self._fetch_one(s, period1, period2, passes),
                         symbols),
            ):
                done += 1
                if bars:
                    out[symbol] = bars
                if done % step == 0 or done == len(symbols):
                    log.info("  fetched %d/%d symbols (%d with data)",
                             done, len(symbols), len(out))
        return out

    def _fetch_one(self, symbol: str, period1: int, period2: int,
                   passes: int = 1) -> list[Bar]:
        """Fetch one symbol, optionally unioning several passes to fill gaps."""
        merged: dict[str, Bar] = {}
        for p in range(max(1, passes)):
            bars, gaps = self._request(symbol, period1, period2, p)
            for bar in bars:
                merged.setdefault(bar.date, bar)
            if not gaps or not bars:
                break       # clean response, or nothing to work with
        return sorted(merged.values(), key=lambda b: b.date)

    def _request(self, symbol: str, period1: int, period2: int,
                 host_offset: int = 0) -> tuple[list[Bar], int]:
        params = {
            "period1": period1,
            "period2": period2,
            "interval": "1d",
            "includePrePost": "false",
            "events": "div,split",
        }
        for attempt in range(self.max_retries):
            self.throttle.wait()
            host = HOSTS[(attempt + host_offset) % len(HOSTS)]
            try:
                resp = self._session().get(
                    CHART % (host, symbol), params=params, timeout=30)
            except Exception as exc:  # noqa: BLE001 - network flake, retry
                log.debug("  %s request error: %s", symbol, exc)
                time.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code == 429:
                self.throttle.penalise()
                time.sleep(2.0 * (attempt + 1))
                continue
            if resp.status_code in (404, 400):
                return [], 0       # unknown/delisted symbol; not worth retrying
            if resp.status_code != 200:
                time.sleep(1.0 * (attempt + 1))
                continue

            self.throttle.relax()
            try:
                return self._parse(resp.json())
            except Exception as exc:  # noqa: BLE001
                log.debug("  %s parse error: %s", symbol, exc)
                return [], 0
        log.debug("  %s exhausted retries", symbol)
        return [], 0

    # ------------------------------------------------------------------ parse
    @staticmethod
    def _parse(payload: dict) -> tuple[list[Bar], int]:
        """Return (bars, gap_count) where gaps are sessions with a null close."""
        chart = (payload or {}).get("chart") or {}
        results = chart.get("result")
        if not results:
            return [], 0
        r0 = results[0] or {}
        meta = r0.get("meta") or {}
        stamps = r0.get("timestamp") or []
        quotes = (r0.get("indicators") or {}).get("quote") or [{}]
        q = quotes[0] or {}
        closes = q.get("close") or []
        if not stamps or not closes:
            return [], 0

        # Yahoo timestamps are UTC epochs for the session open; shifting by the
        # exchange's offset yields the local trading date.
        offset = int(meta.get("gmtoffset") or 0)
        opens, highs = q.get("open") or [], q.get("high") or []
        lows, vols = q.get("low") or [], q.get("volume") or []

        def at(seq, i):
            if i < len(seq):
                v = seq[i]
                if v is not None:
                    try:
                        f = float(v)
                    except (TypeError, ValueError):
                        return None
                    if f == f and abs(f) != float("inf"):
                        return f
            return None

        # If the exchange has not reached its regular close, the newest bar is a
        # live partial print: its volume is understated and its "close" is just
        # the last trade. Including it would corrupt the 20-day average volume
        # and could manufacture a new high, so it is dropped.
        drop_date = None
        period = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
        reg_end = period.get("end")
        if reg_end and time.time() < float(reg_end):
            drop_date = datetime.fromtimestamp(
                float(reg_end) + offset, tz=timezone.utc).date().isoformat()

        bars: list[Bar] = []
        seen: set[str] = set()
        gaps = 0
        for i, ts in enumerate(stamps):
            day = datetime.fromtimestamp(
                float(ts) + offset, tz=timezone.utc).date().isoformat()
            close = at(closes, i)
            if close is None or close <= 0:
                # Yahoo serves these inconsistently between requests; count them
                # so the caller can decide to ask again.
                if day != drop_date:
                    gaps += 1
                continue
            if day == drop_date or day in seen:
                continue
            seen.add(day)
            volume = at(vols, i)
            bars.append(Bar(
                date=day,
                open=at(opens, i) or close,
                high=at(highs, i) or close,
                low=at(lows, i) or close,
                close=close,
                volume=max(volume or 0.0, 0.0),
            ))
        bars.sort(key=lambda b: b.date)
        return bars, gaps

    # ----------------------------------------------------------- fundamentals
    def fetch_fundamentals(
        self,
        symbols: list[str],
        pause: float = 0.5,
        workers: int = 4,
    ) -> dict[str, dict]:
        """Forward P/E, market cap, PEG and analyst targets, per symbol.

        quoteSummary has no batch form, so this is one request per symbol. Call
        it only for names that already passed the liquidity screen.
        """
        symbols = list(dict.fromkeys(symbols))
        if not symbols:
            return {}
        if not self._ensure_auth():
            log.warning("Skipping fundamentals: no Yahoo crumb available")
            return {}

        workers = max(1, workers)
        throttle = _Throttle(max(0.0, pause) / workers)
        out: dict[str, dict] = {}
        done = 0
        step = max(1, self.batch_size)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for symbol, data in zip(
                symbols,
                pool.map(lambda s: self._fundamentals_one(s, throttle), symbols),
            ):
                done += 1
                if data:
                    out[symbol] = data
                if done % step == 0 or done == len(symbols):
                    log.info("  fundamentals %d/%d symbols (%d with data)",
                             done, len(symbols), len(out))
        return out

    def _fundamentals_one(self, symbol: str, throttle: "_Throttle") -> dict | None:
        params = {"modules": SUMMARY_MODULES, "crumb": self._crumb}
        refreshed = False
        for attempt in range(self.max_retries):
            throttle.wait()
            host = HOSTS[attempt % len(HOSTS)]
            try:
                resp = self._session().get(
                    QUOTE_SUMMARY % (host, symbol), params=params, timeout=30)
            except Exception as exc:  # noqa: BLE001 - network flake, retry
                log.debug("  %s fundamentals request error: %s", symbol, exc)
                time.sleep(1.0 * (attempt + 1))
                continue

            if resp.status_code == 429:
                throttle.penalise()
                time.sleep(2.0 * (attempt + 1))
                continue
            if resp.status_code in (401, 403) and not refreshed:
                # Crumb expired mid-run; get a new one and try again.
                refreshed = True
                if self._ensure_auth(force=True):
                    params["crumb"] = self._crumb
                    continue
                return None
            if resp.status_code in (404, 400):
                return None        # no fundamentals for this listing
            if resp.status_code != 200:
                time.sleep(1.0 * (attempt + 1))
                continue

            throttle.relax()
            try:
                return self._parse_fundamentals(resp.json())
            except Exception as exc:  # noqa: BLE001
                log.debug("  %s fundamentals parse error: %s", symbol, exc)
                return None
        return None

    @staticmethod
    def _num(node: dict | None, key: str) -> float | None:
        """Pull a numeric out of Yahoo's {"raw": x, "fmt": "..."} wrappers."""
        v = (node or {}).get(key)
        if isinstance(v, dict):
            v = v.get("raw")
        if v is None or isinstance(v, (str, bool)):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if f != f or abs(f) == float("inf"):
            return None
        return f

    @classmethod
    def _parse_fundamentals(cls, payload: dict) -> dict | None:
        result = ((payload or {}).get("quoteSummary") or {}).get("result")
        if not result:
            return None
        r0 = result[0] or {}
        price = r0.get("price") or {}
        detail = r0.get("summaryDetail") or {}
        stats = r0.get("defaultKeyStatistics") or {}
        fin = r0.get("financialData") or {}

        def first(*vals):
            for v in vals:
                if v is not None:
                    return v
            return None

        forward_pe = first(cls._num(detail, "forwardPE"),
                           cls._num(stats, "forwardPE"))
        # Yahoo has been migrating pegRatio -> trailingPegRatio; accept either.
        peg = first(cls._num(stats, "pegRatio"),
                    cls._num(stats, "trailingPegRatio"))
        market_cap = first(cls._num(price, "marketCap"),
                           cls._num(detail, "marketCap"))

        # Absurd values are Yahoo data errors far more often than reality.
        if forward_pe is not None and not (-1000 < forward_pe < 10000):
            forward_pe = None
        if peg is not None and not (-100 < peg < 1000):
            peg = None
        if market_cap is not None and market_cap <= 0:
            market_cap = None

        analysts = cls._num(fin, "numberOfAnalystOpinions")
        return {
            "forward_pe": forward_pe,
            "trailing_pe": first(cls._num(detail, "trailingPE"),
                                 cls._num(price, "trailingPE")),
            "peg": peg,
            "market_cap": market_cap,
            "target_mean": cls._num(fin, "targetMeanPrice"),
            "target_high": cls._num(fin, "targetHighPrice"),
            "target_low": cls._num(fin, "targetLowPrice"),
            "analysts": int(analysts) if analysts else None,
            # Yahoo's own quote for the same symbol. Used to sanity-check that
            # the price target is quoted in the currency we think it is.
            "quote_price": first(cls._num(fin, "currentPrice"),
                                 cls._num(price, "regularMarketPrice")),
            "currency": (price.get("currency") or "") or None,
        }

    # --------------------------------------------------------------------- fx
    def fx_rate(self, pair: str) -> float | None:
        symbol = "%s=X" % pair.upper()
        today = date.today()
        bars = self._fetch_one(
            symbol,
            int(datetime.combine(today - timedelta(days=10), datetime.min.time(),
                                 tzinfo=timezone.utc).timestamp()),
            int(datetime.combine(today + timedelta(days=2), datetime.min.time(),
                                 tzinfo=timezone.utc).timestamp()),
        )
        return bars[-1].close if bars else None
