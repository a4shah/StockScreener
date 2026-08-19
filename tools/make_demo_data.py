"""Generate a synthetic data/latest.json so the web app can be previewed
without waiting for a real market-data run.

    python tools/make_demo_data.py

The output is flagged with "demo": true and the UI shows a warning banner.
A real `python -m screener.run` overwrites it.
"""

from __future__ import annotations

import json
import random
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from screener.config import DATA_DIR, Config  # noqa: E402
from screener.metrics import Bar  # noqa: E402
from screener.run import build_rows, write_outputs  # noqa: E402
from screener.store import PriceStore  # noqa: E402
from screener.universe import Security  # noqa: E402

WORDS_A = ["Northern", "Summit", "Atlas", "Vertex", "Cascade", "Quantum", "Ironwood",
           "Bluepeak", "Redstone", "Silverline", "Granite", "Beacon", "Cobalt",
           "Harbour", "Meridian", "Pioneer", "Aurora", "Kestrel", "Lakeshore", "Vanta"]
WORDS_B = ["Energy", "Systems", "Therapeutics", "Mining", "Logistics", "Capital",
           "Semiconductor", "Robotics", "Software", "Materials", "Bancorp",
           "Resources", "Networks", "Dynamics", "Biosciences", "Industries"]


def trading_days(n: int, end: date) -> list[date]:
    days: list[date] = []
    d = end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    days.reverse()
    return days


def walk(rng: random.Random, n: int, start: float, drift: float, vol: float,
         breakdown_at: float | None = None) -> list[float]:
    """Geometric random walk, optionally rolling over partway through."""
    px = start
    out = []
    for i in range(n):
        d = drift
        if breakdown_at is not None and i > n * breakdown_at:
            d = -abs(drift) * 1.4
        px *= (1.0 + rng.gauss(d, vol))
        px = max(px, 0.25)
        out.append(round(px, 2))
    return out


def main() -> int:
    rng = random.Random(20260819)
    cfg = Config.load()
    end = date.today()
    n_bars = 320
    days = trading_days(n_bars, end)

    securities: dict[str, Security] = {}
    tmp = tempfile.TemporaryDirectory()
    store = PriceStore(Path(tmp.name) / "demo.sqlite")

    used: set[str] = set()
    for i in range(420):
        while True:
            sym = "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
                          for _ in range(rng.randint(2, 4)))
            if sym not in used:
                used.add(sym)
                break
        canadian = rng.random() < 0.28
        if canadian:
            sym_full = sym + (".V" if rng.random() < 0.3 else ".TO")
            exch = "TSX Venture" if sym_full.endswith(".V") else "TSX"
            country, ccy = "CA", "CAD"
        else:
            sym_full = sym
            exch = rng.choice(["Nasdaq", "NYSE", "NYSE American"])
            country, ccy = "US", "USD"

        # A realistic mix: a few strong trends, many chops, some downtrends.
        roll = rng.random()
        if roll < 0.18:            # sustained leader
            drift, vol, brk = rng.uniform(0.0018, 0.0045), rng.uniform(0.012, 0.022), None
        elif roll < 0.32:          # led, then broke down
            drift, vol, brk = rng.uniform(0.0020, 0.0040), rng.uniform(0.015, 0.028), 0.65
        elif roll < 0.70:          # chop
            drift, vol, brk = rng.uniform(-0.0004, 0.0008), rng.uniform(0.012, 0.025), None
        else:                      # downtrend
            drift, vol, brk = rng.uniform(-0.0035, -0.0008), rng.uniform(0.015, 0.030), None

        closes = walk(rng, n_bars, rng.uniform(6.0, 180.0), drift, vol, brk)
        base_vol = rng.choice([3e5, 6e5, 1.2e6, 3e6, 9e6])

        bars = []
        for day, close in zip(days, closes):
            wiggle = close * rng.uniform(0.002, 0.02)
            bars.append(Bar(
                date=day.isoformat(),
                open=round(close - rng.uniform(-wiggle, wiggle), 2),
                high=round(close + abs(rng.gauss(0, wiggle)), 2),
                low=round(close - abs(rng.gauss(0, wiggle)), 2),
                close=close,
                volume=round(base_vol * rng.uniform(0.5, 1.8)),
            ))
        store.upsert(sym_full, bars)
        securities[sym_full] = Security(
            sym_full,
            "%s %s" % (rng.choice(WORDS_A), rng.choice(WORDS_B)),
            exch, country, ccy,
        )

    fx = {"USDUSD": 1.0, "CADUSD": 0.73}
    rows, stats = build_rows(store, securities, cfg, fx)
    write_outputs(rows, stats, cfg, fx, "demo", 0.0)
    store.close()
    tmp.cleanup()

    # Mark the payload so the UI can warn that this is not real market data.
    path = DATA_DIR / "latest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["demo"] = True
    payload["provider"] = "demo (synthetic random walks)"
    path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")

    print("Demo data written: %d rows from %d synthetic symbols"
          % (len(rows), len(securities)))
    print("Preview with:  python -m http.server 8000   ->  "
          "http://localhost:8000/web/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
