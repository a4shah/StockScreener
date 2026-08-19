"""Build the tradable universe of US and Canadian common stocks.

US listings come from the public Nasdaq Trader symbol directory; Canadian
listings from the TSX/TSXV company directory. Both are cached to disk so a
transient outage at either source degrades to yesterday's universe instead of
an empty screen.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import time
from dataclasses import dataclass

from .config import DATA_DIR, Config

log = logging.getLogger(__name__)

NASDAQ_LISTED = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
OTHER_LISTED = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
TSX_DIRECTORY = "https://www.tsx.com/json/company-directory/search/{market}/{letter}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.tsx.com/en/listings/listing-with-us/listed-company-directory",
}

_session = None


def _get_session():
    """One pooled session: tsx.com resets connections under rapid new-connect."""
    global _session
    if _session is None:
        import requests
        _session = requests.Session()
        _session.headers.update(HEADERS)
    return _session

UNIVERSE_CACHE = DATA_DIR / "universe_cache.json"
UNIVERSE_EXTRA = DATA_DIR / "universe_extra.csv"

# Nasdaq exchange codes as they appear in otherlisted.txt
EXCHANGE_NAMES = {
    "A": "NYSE American",
    "N": "NYSE",
    "P": "NYSE Arca",
    "Z": "Cboe BZX",
    "V": "IEX",
}

# Share-class suffixes we keep; anything longer is a warrant / unit / right.
KEEP_SUFFIXES = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ")

NAME_EXCLUSIONS = (
    "warrant", "warrants", " right ", " rights ", " unit ", " units ",
    "preferred", "debenture", "notes due", "subordinated",
    "capital securities", "trust preferred", "% note", "% deb",
    "convertible note",
)

ETF_NAME_HINTS = (
    " etf", "exchange traded fund", "index fund", "ishares", "spdr",
    "vanguard", "proshares", "direxion", "invesco ", "horizons ",
    "purpose ", "harvest ", "hamilton ", "evolve ", "global x",
    "wisdomtree", "first trust", "vaneck", "index etf", "bmo ",
)


@dataclass(frozen=True)
class Security:
    symbol: str          # Yahoo Finance symbol, e.g. "AAPL" or "SHOP.TO"
    name: str
    exchange: str
    country: str         # "US" | "CA"
    currency: str        # "USD" | "CAD"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "exchange": self.exchange,
            "country": self.country,
            "currency": self.currency,
        }


def _get(url: str, retries: int = 4, timeout: int = 30):
    last: Exception | None = None
    for attempt in range(retries):
        try:
            resp = _get_session().get(url, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001 - re-raised after final retry
            last = exc
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError("GET failed after %d attempts: %s" % (retries, url)) from last


def _looks_like_common_stock(name: str, cfg: Config) -> bool:
    low = " %s " % name.lower()
    if any(bad in low for bad in NAME_EXCLUSIONS):
        return False
    if cfg.exclude_etfs and any(hint in low for hint in ETF_NAME_HINTS):
        return False
    return True


def _to_yahoo_us(symbol: str) -> str | None:
    """Normalise a Nasdaq-directory symbol to Yahoo's convention."""
    symbol = symbol.strip().upper()
    if not symbol or "$" in symbol or " " in symbol:
        return None
    if "." in symbol:
        base, _, suffix = symbol.partition(".")
        if suffix not in KEEP_SUFFIXES:   # .WS / .U / .RT etc.
            return None
        return "%s-%s" % (base, suffix)
    return symbol


def _read_pipe_file(url: str) -> list[dict]:
    text = _get(url).text
    rows = list(csv.DictReader(io.StringIO(text), delimiter="|"))
    # The directory files end with a "File Creation Time" trailer row.
    return [r for r in rows if r.get(list(r.keys())[0]) and
            not str(r[list(r.keys())[0]]).startswith("File Creation Time")]


def fetch_us(cfg: Config) -> list[Security]:
    securities: dict[str, Security] = {}

    for row in _read_pipe_file(NASDAQ_LISTED):
        if row.get("Test Issue") == "Y":
            continue
        if cfg.exclude_etfs and row.get("ETF") == "Y":
            continue
        name = (row.get("Security Name") or "").strip()
        if not _looks_like_common_stock(name, cfg):
            continue
        yahoo = _to_yahoo_us(row.get("Symbol") or "")
        if not yahoo or len(yahoo) > cfg.max_symbol_length:
            continue
        securities[yahoo] = Security(yahoo, name, "Nasdaq", "US", "USD")

    for row in _read_pipe_file(OTHER_LISTED):
        if row.get("Test Issue") == "Y":
            continue
        if cfg.exclude_etfs and row.get("ETF") == "Y":
            continue
        name = (row.get("Security Name") or "").strip()
        if not _looks_like_common_stock(name, cfg):
            continue
        yahoo = _to_yahoo_us(row.get("ACT Symbol") or "")
        if not yahoo or len(yahoo) > cfg.max_symbol_length:
            continue
        exchange = EXCHANGE_NAMES.get((row.get("Exchange") or "").strip(), "US Other")
        securities.setdefault(yahoo, Security(yahoo, name, exchange, "US", "USD"))

    log.info("US universe: %d symbols", len(securities))
    return list(securities.values())


def _to_yahoo_ca(symbol: str, suffix: str) -> str | None:
    symbol = symbol.strip().upper()
    if not symbol or " " in symbol:
        return None
    # TSX preferreds look like BCE.PR.A -- drop anything with 2+ dot segments.
    parts = symbol.split(".")
    if len(parts) > 2:
        return None
    if len(parts) == 2:
        if parts[1] not in KEEP_SUFFIXES:
            return None
        symbol = "%s-%s" % (parts[0], parts[1])
    return "%s%s" % (symbol, suffix)


def _tsx_entries(market: str) -> list[dict]:
    """All directory entries for a TSX market.

    A wildcard query returns the whole directory in one request, which is far
    kinder than 27 per-letter calls (tsx.com resets connections under that
    load). The per-letter sweep stays as a fallback in case the wildcard is
    ever withdrawn.
    """
    try:
        payload = _get(TSX_DIRECTORY.format(market=market, letter="*")).json()
        results = payload.get("results", [])
        if results:
            log.info("  %s wildcard query returned %d entries", market, len(results))
            return results
        log.warning("  %s wildcard query returned nothing; falling back", market)
    except Exception as exc:  # noqa: BLE001
        log.warning("  %s wildcard query failed (%s); falling back to per-letter",
                    market, exc)

    results = []
    for letter in list("abcdefghijklmnopqrstuvwxyz") + ["0"]:
        try:
            payload = _get(TSX_DIRECTORY.format(market=market, letter=letter),
                           retries=3, timeout=25).json()
            results.extend(payload.get("results", []))
        except Exception as exc:  # noqa: BLE001
            log.warning("  TSX directory %s/%s failed: %s", market, letter, exc)
        time.sleep(0.5)
    return results


def fetch_ca(cfg: Config) -> list[Security]:
    markets = [("tsx", ".TO", "TSX")]
    if cfg.include_tsxv:
        markets.append(("tsxv", ".V", "TSX Venture"))

    securities: dict[str, Security] = {}
    for market, suffix, label in markets:
        found = 0
        for entry in _tsx_entries(market):
            sym = (entry.get("symbol") or "").strip()
            name = (entry.get("name") or "").strip()
            if not sym or not name:
                continue
            if not _looks_like_common_stock(name, cfg):
                continue
            yahoo = _to_yahoo_ca(sym, suffix)
            if not yahoo or len(yahoo) > cfg.max_symbol_length + 3:
                continue
            if yahoo not in securities:
                securities[yahoo] = Security(yahoo, name, label, "CA", "CAD")
                found += 1
        log.info("%s universe: %d symbols", label, found)
        time.sleep(1.0)

    return list(securities.values())


def _load_extra() -> list[Security]:
    """Optional user-maintained additions: symbol,name,exchange,country,currency."""
    if not UNIVERSE_EXTRA.exists():
        return []
    out: list[Security] = []
    with UNIVERSE_EXTRA.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            sym = (row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            out.append(Security(
                sym,
                (row.get("name") or sym).strip(),
                (row.get("exchange") or "Custom").strip(),
                (row.get("country") or "US").strip().upper(),
                (row.get("currency") or "USD").strip().upper(),
            ))
    log.info("Loaded %d extra symbols from %s", len(out), UNIVERSE_EXTRA.name)
    return out


def build_universe(cfg: Config, use_cache_on_failure: bool = True) -> list[Security]:
    securities: dict[str, Security] = {}
    failures: list[str] = []

    if cfg.include_us:
        try:
            for sec in fetch_us(cfg):
                securities[sec.symbol] = sec
        except Exception as exc:  # noqa: BLE001
            log.error("US universe fetch failed: %s", exc)
            failures.append("US")

    if cfg.include_ca:
        try:
            ca = fetch_ca(cfg)
            if not ca:
                raise RuntimeError("TSX directory returned no symbols")
            for sec in ca:
                securities[sec.symbol] = sec
        except Exception as exc:  # noqa: BLE001
            log.error("Canadian universe fetch failed: %s", exc)
            failures.append("CA")

    for sec in _load_extra():
        securities.setdefault(sec.symbol, sec)

    if failures and use_cache_on_failure and UNIVERSE_CACHE.exists():
        cached = json.loads(UNIVERSE_CACHE.read_text(encoding="utf-8"))
        restored = 0
        for row in cached.get("securities", []):
            sec = Security(**row)
            if sec.country in failures and sec.symbol not in securities:
                securities[sec.symbol] = sec
                restored += 1
        log.warning("Restored %d symbols from cache for failed markets %s",
                    restored, failures)

    result = sorted(securities.values(), key=lambda s: s.symbol)
    if result and not failures:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        UNIVERSE_CACHE.write_text(
            json.dumps({"securities": [s.to_dict() for s in result]}),
            encoding="utf-8",
        )
    log.info("Total universe: %d symbols", len(result))
    return result


def _summary(securities: list[Security]) -> str:
    by_exchange: dict[str, int] = {}
    for sec in securities:
        by_exchange[sec.exchange] = by_exchange.get(sec.exchange, 0) + 1
    lines = ["Total: %d symbols" % len(securities)]
    for exch, n in sorted(by_exchange.items(), key=lambda kv: -kv[1]):
        lines.append("  %-14s %5d" % (exch, n))
    return "\n".join(lines)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")
    secs = build_universe(Config.load())
    print(_summary(secs))
    print("\nSample:", ", ".join(s.symbol for s in secs[:12]))
