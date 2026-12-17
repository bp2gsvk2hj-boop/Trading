"""Pair trading on MOEX futures (research only): gold vs silver, ordinary vs preferred shares.

python3 research/pairs_gold_silver.py [days] [perp|quarterly|sber|tatn|sngs|rtkm] [pct]    # default 730 perp; pct: % of leg notional

Spread on hourly closes: x = ln(gold) - beta * ln(silver), beta either 1 (the gold/silver ratio)
or a rolling OLS of log prices over the window. z = (x - mean) / sd over the same rolling window.
  enter when |z| > z_in: spread high -> short gold, long silver; spread low -> the opposite;
  exit when z crosses back to 0, or |z| > z_stop, or after max_hold hours.
Legs are sized to equal rouble notional (silver leg times beta), NOTIONAL per leg; the quarterly
pair trades one GD contract (~315k RUB, more than NOTIONAL) with the silver matched to it.
Decisions at the bar close, fills at the next bar's open of both legs, 1 price step of slippage
and the 0.04% fee on each of the 4 fills. Schedules: "day" = weekdays 10:00-18:50 MSK like the
live robot, "24h" = every bar. Funding of the perpetuals is not modelled; for the quarterly
pair the spread is built from real prices and positions are closed at each roll.
"""
from __future__ import annotations

import math
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from robot.config import load  # noqa: E402
from robot.continuous import build  # noqa: E402
from robot.engine import Engine  # noqa: E402
from robot.market import load_history, resolve  # noqa: E402

MSK = timezone(timedelta(hours=3))
CAPITAL = 100_000.0
NOTIONAL = 50_000.0          # roubles per leg; None: 1 gold contract, silver matched to it
FEE = 0.0004
PCT = False


# quarterly pairs: first leg ("gold" in the code), second leg ("silver"), both rolled 5 days before expiry
QUARTERLY = {
    "quarterly": (("Золото в долларах", "GD"), ("Серебро", "SV")),
    "sber": (("SBER", "SR"), ("SBERP", "SP")),
    "tatn": (("TATN", "TT"), ("TATNP", "TP")),
    "sngs": (("SNGS", "SN"), ("SNGSP", "SG")),
    "rtkm": (("RTKM", "RT"), ("RTKMP", "RQ")),
}


def series(c, mode: str, days: int):
    """-> (times, gold prices, silver prices, roll ids, gold inst, silver inst); real prices."""
    if mode == "perp":
        gi, si = resolve(c, "GLDRUBF"), resolve(c, "SLVRUBF")
        g = {b.t: b for b in load_history(c, "GLDRUBF", "1h", days)}
        s = {b.t: b for b in load_history(c, "SLVRUBF", "1h", days)}
        ts = sorted(t for t in g if t in s and g[t].v > 0 and s[t].v > 0)
        return ts, [(g[t].o, g[t].c) for t in ts], [(s[t].o, s[t].c) for t in ts], [0] * len(ts), gi, si
    (a1, p1), (a2, p2) = QUARTERLY[mode]
    gi, si = resolve(c, f"front:{a1}:{p1}"), resolve(c, f"front:{a2}:{p2}")
    gb, _, gsh = build(c, a1, p1, "1h", days)
    sb, _, ssh = build(c, a2, p2, "1h", days)
    g = {b.t: (b.o - sh, b.c - sh, sh, b.v) for b, sh in zip(gb, gsh)}
    s = {b.t: (b.o - sh, b.c - sh, sh, b.v) for b, sh in zip(sb, ssh)}
    ts = sorted(t for t in g if t in s and g[t][3] > 0 and s[t][3] > 0)
    roll = [(g[t][2], s[t][2]) for t in ts]           # the shift changes at each roll
    ids, k = [], 0
    for i in range(len(ts)):
        if i and roll[i] != roll[i - 1]:
            k += 1
        ids.append(k)
    return ts, [g[t][:2] for t in ts], [s[t][:2] for t in ts], ids, gi, si


def day_ok(t: datetime) -> bool:
    m = t.astimezone(MSK)
    return m.weekday() < 5 and time(10, 0) <= m.time() <= time(18, 50)


def run(data, window: int, z_in: float, z_stop: float, max_hold: int, beta_mode: str, sched: str):
    ts, G, S, ids, gi, si = data
    lg = [math.log(c) for _, c in G]
    ls = [math.log(c) for _, c in S]
    trades, pos, pending = [], None, None     # pos = (side, qg, qs, pg, ps, i0, t0)
    eq, real, peak, mdd = [], 0.0, 0.0, 0.0
    sg, ss = gi.step, si.step
    pvg, pvs = gi.point_value, si.point_value

    def fee(p, q, pv):
        return abs(p * q * pv) * FEE

    for i in range(len(ts)):
        og, cg = G[i]; os_, cs = S[i]
        # fills at this bar's open
        if pending and ids[i] == ids[i - 1]:
            kind, side, beta = pending
            if kind == "enter" and pos is None:
                leg = NOTIONAL or og * pvg                     # quarterly GD: one contract is ~315k RUB
                qg = max(1, round(leg / (og * pvg)))
                qs = max(1, round(beta * qg * og * pvg / (os_ * pvs)))   # silver matched to the gold actually bought
                pg, ps = og + side * sg, os_ - side * ss          # side +1: long gold, short silver
                real -= fee(pg, qg, pvg) + fee(ps, qs, pvs)
                pos = (side, qg, qs, pg, ps, i, ts[i])
            elif kind == "exit" and pos:
                side, qg, qs, pg, ps, i0, t0 = pos
                xg, xs = og - side * sg, os_ + side * ss
                pnl = side * (xg - pg) * qg * pvg - side * (xs - ps) * qs * pvs
                pnl -= fee(xg, qg, pvg) + fee(xs, qs, pvs)
                real += pnl + 0.0
                trades.append((t0, pnl - fee(pg, qg, pvg) - fee(ps, qs, pvs), qg * pg * pvg))
                pos = None
        pending = None
        # forced close at a roll (quarterly pair): at the last close of the old contracts
        if pos and i + 1 < len(ts) and ids[i + 1] != ids[i]:
            side, qg, qs, pg, ps, i0, t0 = pos
            xg, xs = cg - side * sg, cs + side * ss
            pnl = side * (xg - pg) * qg * pvg - side * (xs - ps) * qs * pvs - fee(xg, qg, pvg) - fee(xs, qs, pvs)
            real += pnl
            trades.append((t0, pnl - fee(pg, qg, pvg) - fee(ps, qs, pvs), qg * pg * pvg))
            pos = None
        # mark to market
        mtm = real
        if pos:
            side, qg, qs, pg, ps, i0, t0 = pos
            mtm += side * (cg - pg) * qg * pvg - side * (cs - ps) * qs * pvs
        eq.append(mtm); peak = max(peak, mtm); mdd = max(mdd, peak - mtm)
        # decision at the close
        j0 = i - window + 1
        if j0 < 0 or ids[j0] != ids[i] or i + 1 >= len(ts) or ids[i + 1] != ids[i]:
            continue
        if sched == "day" and not day_ok(ts[i] + timedelta(hours=1)):
            continue
        xs_ = lg[j0:i + 1]; ys_ = ls[j0:i + 1]
        if beta_mode == "ols":
            my, mx = sum(xs_) / window, sum(ys_) / window
            vx = sum((y - mx) ** 2 for y in ys_)
            beta = sum((y - mx) * (x - my) for x, y in zip(xs_, ys_)) / vx if vx else 1.0
            beta = min(max(beta, 0.2), 2.0)
        else:
            beta = 1.0
        spread = [x - beta * y for x, y in zip(xs_, ys_)]
        mu = sum(spread) / window
        sd = math.sqrt(sum((v - mu) ** 2 for v in spread) / window)
        if sd <= 0:
            continue
        z = (spread[-1] - mu) / sd
        if pos is None:
            if abs(z) > z_in:
                pending = ("enter", -1 if z > 0 else 1, beta)
        else:
            side, *_, i0, _t0 = pos
            if (side == -1 and z <= 0) or (side == 1 and z >= 0) or abs(z) > z_stop or i - i0 >= max_hold:
                pending = ("exit", side, beta)
    return trades, mdd, eq


def report_pct(name, trades, now, days):
    """Capital-free: each trade's P&L in % of its gold leg's notional (the silver leg is the same size),
    summed; drawdown on that sum at trade exits (moves inside a trade are not seen)."""
    split, d60 = now - timedelta(days=days // 2), now - timedelta(days=60)
    r = [(t, 100 * p / n) for t, p, n in trades]
    tot = sum(x for _, x in r)
    wins = [x for _, x in r if x > 0]; losses = [x for _, x in r if x <= 0]
    pf = sum(wins) / -sum(losses) if losses and sum(losses) < 0 else float("inf")
    cum = peak = dd = 0.0
    for _, x in r:
        cum += x; peak = max(peak, cum); dd = max(dd, peak - cum)
    h1 = sum(x for t, x in r if t < split); h2 = sum(x for t, x in r if t >= split)
    print(f"  {name:34} {tot * 365 / days:+6.1f}%/yr {len(r):4d} {h1:+6.1f} / {h2:+6.1f}  "
          f"{sum(x for t, x in r if t >= d60):+5.1f}  PF {pf:4.2f}  avg {tot / max(1, len(r)):+5.2f}%  DD {dd:5.1f}%")


def report(name, trades, mdd, now, days):
    split, d60 = now - timedelta(days=days // 2), now - timedelta(days=60)
    trades = [(t, p) for t, p, _ in trades]
    pnl = sum(p for _, p in trades)
    wins = [p for _, p in trades if p > 0]; losses = [p for _, p in trades if p <= 0]
    pf = sum(wins) / -sum(losses) if losses and sum(losses) < 0 else float("inf")
    h1 = sum(p for t, p in trades if t < split); h2 = sum(p for t, p in trades if t >= split)
    l60 = sum(p for t, p in trades if t >= d60)
    print(f"  {name:34} {100 * pnl / CAPITAL * 365 / days:+6.1f}%/yr {len(trades):4d} "
          f"{100 * h1 / CAPITAL:+6.1f} / {100 * h2 / CAPITAL:+6.1f}  {100 * l60 / CAPITAL:+5.1f}  "
          f"PF {pf:4.2f}  win {100 * len(wins) / max(1, len(trades)):3.0f}%  "
          f"avg {pnl / max(1, len(trades)):+6.0f}  DD {100 * mdd / CAPITAL:5.1f}%")


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 730
    mode = sys.argv[2] if len(sys.argv) > 2 else "perp"
    global PCT
    PCT = "pct" in sys.argv[3:]        # returns in % of one leg's notional instead of the 100k capital
    cfg = load()
    c = Engine(cfg, read_only=True).c
    global NOTIONAL
    if mode == "quarterly":
        NOTIONAL = None
    elif mode != "perp":
        NOTIONAL = 200_000.0   # share futures are 10-70k RUB a contract: a bigger leg keeps the hedge close
    data = series(c, mode, days)
    ts = data[0]
    now = datetime.now(timezone.utc)
    span = (ts[-1] - ts[0]).days
    print(f"{mode}: {data[4].ticker} / {data[5].ticker}, {len(ts)} common hourly bars, "
          f"{ts[0]:%d.%m.%Y}-{ts[-1]:%d.%m.%Y}; capital {CAPITAL:.0f}, "
          f"{'1 gold contract + matched silver' if NOTIONAL is None else f'{NOTIONAL:.0f} RUB'} per leg")
    print(f"  {'variant':34} {'return':>11} {'n':>4} {'1st / 2nd half %':>15}  {'60d%':>5}")
    for sched in ("day", "24h"):
        for beta_mode in ("ratio", "ols"):
            for window in (120, 240, 480):
                for z_in in (1.5, 2.0, 2.5):
                    tr, mdd, _ = run(data, window, z_in, 4.0, 120, beta_mode, sched)
                    if PCT:
                        report_pct(f"{sched} {beta_mode} w{window} z{z_in}", tr, now, span)
                    else:
                        report(f"{sched} {beta_mode} w{window} z{z_in}", tr, mdd, now, span)


if __name__ == "__main__":
    main()
