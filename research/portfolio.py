"""Trend 1h portfolio with the live robot's shared limits (research only).

python3 research/portfolio.py [days] [ticker,ticker,...]      # uses the cached history in data/

All instruments are stepped together in time and share what the live robot shares:
  * GO of all open positions <= max_margin_share of capital: an entry gets fewer contracts or is
    skipped when the margin is taken by other positions (sized like the live robot: risk.size);
  * no new entries after max_stopouts_per_day stop exits in a day, across all instruments.
Execution as in research/trend_exec.py with the live "day" schedule (decisions on weekdays
10:00-18:50 MSK), live parameters, fees and 1 step of slippage, fixed capital (no reinvesting).
GO per contract is today's value; roll costs of quarterly contracts are not included.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from research.trend_exec import DAY, MSK, in_window  # noqa: E402
from research.trend_filters import history  # noqa: E402
from robot.config import load  # noqa: E402
from robot.engine import Engine  # noqa: E402
from robot.risk import fee, size  # noqa: E402
from robot.strategies import Position, make  # noqa: E402

LIVE = ["CNYRUBF", "GLDRUBF", "front:GAZP:GZ"]
PARAMS = {"entry_n": 20, "exit_n": 7, "stop_atr": 3.0, "trend_ema": 200}
if os.environ.get("PARAMS"):  # neighbour check, e.g. PARAMS='{"entry_n": 30}'
    PARAMS = {**PARAMS, **json.loads(os.environ["PARAMS"])}


def simulate(data: dict, risk, sessions, now: datetime, days: int) -> dict:
    slots = []
    for tk, (inst, bars) in data.items():
        strat = make("trend", "1h", PARAMS)
        slots.append({"tk": tk, "inst": inst, "bars": bars, "strat": strat, "ind": strat.prepare(bars),
                      "by_t": {b.t: i for i, b in enumerate(bars)}, "pos": Position(), "st": {},
                      "pending": None, "real": 0.0})
    trades, skipped, stops_day = [], 0, {}
    eq_curve, peak, mdd = [], 0.0, 0.0
    slip = {s["tk"]: risk.slippage_ticks * s["inst"].step for s in slots}

    def margin() -> float:
        return sum(abs(s["pos"].qty) * s["inst"].go for s in slots if s["pos"].side)

    def close(s, price, t, reason):
        p, inst = s["pos"], s["inst"]
        pnl = (price - p.entry) * p.side * p.qty * inst.point_value - fee(inst, price, p.qty, risk.fee_rate)
        s["real"] += pnl
        trades.append((s["tk"], p.entry_time, pnl - fee(inst, p.entry, p.qty, risk.fee_rate)))
        if reason == "stop":
            d = t.astimezone(MSK).date()
            stops_day[d] = stops_day.get(d, 0) + 1
        s["pos"] = Position()

    times = sorted(set().union(*(s["by_t"] for s in slots)))
    for t in times:
        for s in slots:
            i = s["by_t"].get(t)
            if i is None:
                continue
            b, inst, pos = s["bars"][i], s["inst"], s["pos"]
            s["last_c"] = b.c
            sl = slip[s["tk"]]
            if s["pending"] is not None:
                kind, side, stop = s["pending"]
                s["pending"] = None
                if kind == "exit" and pos.side:
                    close(s, b.o - sl * pos.side, b.t, "exit")
                elif kind == "enter" and not pos.side:
                    price = b.o + sl * side
                    qty, _ = size(inst, price, stop, risk, margin())
                    if qty:
                        s["pos"] = Position(side, qty, price, stop, b.t, 0)
                        s["real"] -= fee(inst, price, qty, risk.fee_rate)
                    else:
                        skipped += 1
            pos = s["pos"]
            if pos.side == 1 and pos.stop is not None and b.l <= pos.stop:
                close(s, min(b.o, pos.stop) - sl, b.t, "stop")
            elif pos.side == -1 and pos.stop is not None and b.h >= pos.stop:
                close(s, max(b.o, pos.stop) + sl, b.t, "stop")
            pos = s["pos"]
            strat = s["strat"]
            if i >= strat.warmup and i + 1 < len(s["bars"]):
                now_bar = strat.close_time(b)
                if pos.side:
                    pos.bars_held += 1
                if in_window(now_bar, DAY):
                    act = strat.decide(i, s["ind"], pos, s["st"])
                    if act.kind == "exit" and pos.side:
                        s["pending"] = ("exit", 0, None)
                    elif act.kind == "stop" and pos.side and act.stop is not None:
                        pos.stop = inst.round_price(act.stop)
                    elif act.kind == "enter" and not pos.side and sessions.can_enter(now_bar):
                        if stops_day.get(now_bar.astimezone(MSK).date(), 0) >= risk.max_stopouts_per_day:
                            skipped += 1
                        else:
                            s["pending"] = ("enter", act.side, inst.round_price(act.stop))
        # open positions marked at each instrument's last close
        e = sum(s["real"] + ((s["last_c"] - s["pos"].entry) * s["pos"].side * s["pos"].qty * s["inst"].point_value
                             if s["pos"].side else 0.0) for s in slots)
        eq_curve.append((t, e))
        peak, mdd = max(peak, e), max(mdd, peak - e)
    cap = risk.capital_rub
    split, d30 = now - timedelta(days=days // 2), now - timedelta(days=30)
    pnl = sum(x for _, _, x in trades)
    return {
        "annual": 100 * pnl / cap * 365 / days,
        "y1": 100 * sum(x for _, t, x in trades if t < split) / cap,
        "y2": 100 * sum(x for _, t, x in trades if t >= split) / cap,
        "m1": 100 * sum(x for _, t, x in trades if t >= d30) / cap,
        "dd": 100 * mdd / cap,
        "trades": len(trades), "skipped": skipped,
    }


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 730
    cfg = load()
    c = Engine(cfg, read_only=True).c
    now = datetime.now(timezone.utc)
    extra = sys.argv[2].split(",") if len(sys.argv) > 2 else ["USDRUBF", "front:Brent:BR"]
    hist = {tk: history(c, tk, days, refresh=False) for tk in LIVE + extra}
    variants = [("как сейчас", LIVE)] + [(f"+ {tk.split(':')[-1]}", LIVE + [tk]) for tk in extra]
    if len(extra) > 1:
        variants.append(("+ " + " + ".join(tk.split(":")[-1] for tk in extra), LIVE + extra))
    print(f"capital {cfg.risk.capital_rub:.0f} RUB, GO cap {cfg.risk.max_margin_share:.0%}, risk "
          f"{cfg.risk.risk_per_trade:.1%}/trade, {days} days; % of capital")
    print(f"  {'portfolio':26} {'%/yr':>6} {'1st yr':>7} {'2nd yr':>7} {'30 d':>6} {'max DD':>7} {'trades':>6} {'skipped':>7}")
    for name, tks in variants:
        r = simulate({tk: hist[tk] for tk in tks}, cfg.risk, cfg.sessions, now, days)
        print(f"  {name:26} {r['annual']:+6.1f} {r['y1']:+7.1f} {r['y2']:+7.1f} {r['m1']:+6.1f} "
              f"{r['dd']:7.1f} {r['trades']:6d} {r['skipped']:7d}")


if __name__ == "__main__":
    main()
