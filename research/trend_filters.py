"""Trend 1h in a sideways market: entry filters and instruments (research only).

python3 research/trend_filters.py [days]          # default 730; refreshes the cached history

Same execution as the live robot (research/trend_exec.py, "day" schedule: decisions on weekdays
10:00-18:50 MSK), live slot parameters, fees and 1 step of slippage. Each variant only adds a
condition for NEW entries; exits and stops are unchanged:
  adx>N     ADX(14) on the hourly bars at least N (a trend is there, not a range)
  er>X      Kaufman efficiency ratio over 20 bars at least X (net move / path length)
  entry N   a longer entry channel (fewer, bigger breakouts)
  cool N    no new entry for N bars after any exit on the same instrument
Reported: whole period, its two halves, the last 60 and 30 days, max drawdown of the sum.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research.trend_exec import DAY, run  # noqa: E402
from robot import indicators as ta  # noqa: E402
from robot.config import load  # noqa: E402
from robot.continuous import build  # noqa: E402
from robot.engine import Engine  # noqa: E402
from robot.market import load_history, resolve  # noqa: E402
from robot.strategies import HOLD, DonchianTrend  # noqa: E402


class Filtered(DonchianTrend):
    name = "trend+"
    defaults = {**DonchianTrend.defaults, "adx_min": 0.0, "er_n": 20, "er_min": 0.0, "cool": 0}

    def prepare(self, bars):
        ind = super().prepare(bars)
        h = [b.h for b in bars]; l = [b.l for b in bars]; c = ind["c"]
        ind["adx"] = ta.adx(h, l, c, 14) if self.p["adx_min"] else None
        n = self.p["er_n"]
        er = [None] * len(c)
        if self.p["er_min"]:
            path = 0.0
            d = [abs(c[i] - c[i - 1]) if i else 0.0 for i in range(len(c))]
            for i in range(len(c)):
                path += d[i] - (d[i - n] if i >= n else 0.0)
                if i >= n and path > 0:
                    er[i] = abs(c[i] - c[i - n]) / path
        ind["er"] = er
        return ind

    def decide(self, i, ind, pos, st):
        if pos.side:
            st["in"] = True
            return super().decide(i, ind, pos, st)
        if st.pop("in", False):
            st["exit_i"] = i
        act = super().decide(i, ind, pos, st)
        if act.kind != "enter":
            return act
        if self.p["cool"] and i - st.get("exit_i", -10**9) < self.p["cool"]:
            return HOLD
        if self.p["adx_min"] and (ind["adx"][i] is None or ind["adx"][i] < self.p["adx_min"]):
            return HOLD
        if self.p["er_min"] and (ind["er"][i] is None or ind["er"][i] < self.p["er_min"]):
            return HOLD
        return act


def history(c, ticker: str, days: int, refresh: bool):
    inst = resolve(c, ticker)
    if ticker.startswith("front:"):
        parts = ticker.split(":")
        return inst, build(c, parts[1], parts[2] if len(parts) > 2 else parts[1], "1h", days, refresh=refresh)[0]
    return inst, load_history(c, ticker, "1h", days, refresh=refresh)


def report(name, data, params_extra, cfg, now, days):
    split = now - timedelta(days=days // 2)
    d60, d30 = now - timedelta(days=60), now - timedelta(days=30)
    tot = h1 = h2 = l60 = l30 = 0.0
    n = 0
    curves = []
    for tk, (params, inst, bars) in data.items():
        strat = Filtered("1h", **{**params, **params_extra})
        r = run(strat, inst, bars, cfg.risk, cfg.sessions, [DAY], DAY[1], False)
        for t in r.trades:
            tot += t.pnl; n += 1
            h1 += t.pnl if t.entry_time < split else 0.0
            h2 += t.pnl if t.entry_time >= split else 0.0
            l60 += t.pnl if t.entry_time >= d60 else 0.0
            l30 += t.pnl if t.entry_time >= d30 else 0.0
        curves.append(dict(r.equity))
    last = [0.0] * len(curves)
    peak = mdd = 0.0
    for t in sorted(set().union(*curves)):
        for j, cv in enumerate(curves):
            if t in cv:
                last[j] = cv[t]
        e = sum(last)
        peak = max(peak, e)
        mdd = max(mdd, peak - e)
    print(f"  {name:22} {tot:+8.0f} {n:5d}  {h1:+8.0f} / {h2:+8.0f}  {l60:+7.0f}  {l30:+7.0f}  DD {mdd:6.0f}  P/DD {tot / mdd if mdd else 0:4.1f}")


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 730
    tickers = sys.argv[2].split(",") if len(sys.argv) > 2 else None
    cfg = load()
    c = Engine(cfg, read_only=True).c
    now = datetime.now(timezone.utc)
    base = {"entry_n": 20, "exit_n": 7, "stop_atr": 3.0, "trend_ema": 200}
    slots = tickers or [s.ticker for s in cfg.slots if s.enabled]
    data = {}
    for tk in slots:
        inst, bars = history(c, tk, days, refresh=True)
        data[tk] = (base, inst, bars)
    print(f"{', '.join(slots)}; capital {cfg.risk.capital_rub:.0f} RUB, {days} days, live day schedule")
    print(f"  {'variant':22} {'P&L':>8} {'trades':>5}  {'1st half':>8} / {'2nd half':>8}  {'60 d':>7}  {'30 d':>7}")
    variants = [("base (live)", {})]
    variants += [(f"adx>{a}", {"adx_min": a}) for a in (15, 20, 25)]
    variants += [(f"er>{e}", {"er_min": e}) for e in (0.2, 0.3, 0.4)]
    variants += [(f"entry {n}", {"entry_n": n}) for n in (30, 40)]
    variants += [(f"cool {n}", {"cool": n}) for n in (5, 10, 20)]
    for name, extra in variants:
        report(name, data, extra, cfg, now, days)


if __name__ == "__main__":
    main()
