"""Backtest the signal engine on Yahoo Finance history.

Replays exactly what ``_scan`` does on each bar: the SMA regime (fast/slow),
the optional invert (fade), the RSI exhaustion filter, ATR-scaled levels and the
chandelier trailing stop, plus the loss-reversal trade when ``reentry.enabled``.
It reports win rate and expectancy in R (1R = the initial stop distance) per
instrument+timeframe and in total.

    python backtest.py                      # watchlist pairs, config timeframes
    python backtest.py --split 2025-10-01   # train/test split at a UTC date
    python backtest.py --pairs GBPUSD,BTCUSD --timeframes 5m,1h

Yahoo only serves short intraday ranges (5m/15m/30m: ~60 days), so 1h is fetched
for two years and the lower timeframes cover the last ~60 days.

This is a research tool: it does not predict the future, and the sample is
small on the lower timeframes - treat differences of a few hundredths of R as
noise.
"""
from __future__ import annotations

import argparse
import calendar
import json
import time
from pathlib import Path

import feeds
from forex_signal import atr, params_for, rsi, sma

ROOT = Path(__file__).resolve().parent

# Longer history than the live scan uses, where Yahoo allows it.
PERIOD_FOR_BACKTEST = {"5m": "60d", "15m": "60d", "30m": "60d",
                       "1h": "730d", "4h": "730d", "1d": "5y"}


def fetch(item):
    """Watchlist item -> feed symbol (Yahoo ticker, or the Deriv symbol for synthetics)."""
    if item["asset_class"] == "forex":
        return f"{item['base']}{item['quote']}=X"
    return item["symbol"]


def run_series(candles, params):
    """Replay the scanner over one candle series -> list of closed trades.

    A trade is opened on the close of the bar where the SMA regime flips (the
    same moment the live scan first sees the change) and managed on the bars
    after it: the trailing stop is checked before the bar's extremes update it
    (conservative, same as ``tradebook.settle``).
    """
    fast_n, slow_n = params.get("fast", 10), params.get("slow", 30)
    atr_n = params.get("atr_period", 14)
    sl_atr = params.get("sl_atr", 2.5)
    tp_atr = params.get("tp_atr", 3.0)
    trail_atr = params.get("trail_atr", 3.0)
    invert = bool(params.get("invert", False))
    sym_levels = bool(params.get("symmetric_levels", False))
    at_tp = bool(params.get("exit_at_tp", False))
    lo = params.get("skip_buy_rsi_below")
    hi = params.get("skip_sell_rsi_above")
    rsi_n = params.get("rsi_period", 14)
    trend_n = params.get("trend_sma")
    cool_bars = int(params.get("cooldown_bars", 0) or 0)
    re_cfg = params.get("reentry") or {}
    re_on = bool(re_cfg.get("enabled", False))
    re_max = int(re_cfg.get("max", 1))
    re_mult = float(re_cfg.get("sl_mult", 1.0))

    closes = [c["c"] for c in candles]
    trades = []
    open_pos = []
    prev_regime = None
    last_close_i = -10**9

    def close_trade(tr, i, exit_p):
        sign = 1 if tr["direction"] == "BUY" else -1
        risk = abs(tr["entry"] - tr["sl"])
        r = ((exit_p - tr["entry"]) * sign / risk) if risk else 0.0
        tr.update(exit=exit_p, r=r,
                  status="win" if r > 0 else "loss",
                  close_i=i, t_open=candles[tr["opened_i"]]["t"])
        trades.append(tr)
        return tr["status"]

    for i in range(slow_n + atr_n + 1, len(candles)):
        # 1) settle trades opened on earlier bars using this bar
        if open_pos:
            c = candles[i]
            still = []
            for tr in open_pos:
                dist, trail, best = tr["trail_dist"], tr["trail"], tr["best"]
                exit_p = None
                if tr["direction"] == "BUY":
                    if c["l"] <= trail:
                        exit_p = trail
                    elif at_tp and c["h"] >= tr["tp"]:
                        exit_p = tr["tp"]
                else:
                    if c["h"] >= trail:
                        exit_p = trail
                    elif at_tp and c["l"] <= tr["tp"]:
                        exit_p = tr["tp"]
                if exit_p is not None:
                    status = close_trade(tr, i, exit_p)
                    last_close_i = i
                    if status == "loss" and re_on and tr["re_count"] < re_max:
                        risk = abs(tr["entry"] - tr["sl"])
                        target = abs(tr["tp"] - tr["entry"])
                        if risk and target and not still:
                            d2 = "SELL" if tr["direction"] == "BUY" else "BUY"
                            e2 = exit_p
                            sl2 = e2 - re_mult * risk if d2 == "BUY" else e2 + re_mult * risk
                            tp2 = e2 + target if d2 == "BUY" else e2 - target
                            still.append(dict(direction=d2, entry=e2, sl=sl2, tp=tp2,
                                              trail=sl2, best=e2, trail_dist=dist,
                                              re_count=tr["re_count"] + 1, opened_i=i))
                else:
                    if not at_tp:
                        if tr["direction"] == "BUY":
                            best = max(best, c["h"])
                            trail = max(trail, best - dist)
                        else:
                            best = min(best, c["l"])
                            trail = min(trail, best + dist)
                        tr["best"], tr["trail"] = best, trail
                    still.append(tr)
            open_pos = still

        # 2) regime at this bar's close; a flip is a signal (if not filtered)
        cl = closes[: i + 1]
        f, s = sma(cl, fast_n), sma(cl, slow_n)
        if f is None or s is None:
            continue
        regime = "up" if f > s else "down"
        if prev_regime is None:
            prev_regime = regime
            continue
        if regime == prev_regime:
            continue
        prev_regime = regime

        a = atr(candles[: i + 1], atr_n)
        if a is None:
            continue
        direction = "BUY" if regime == "up" else "SELL"
        if invert:
            direction = "SELL" if direction == "BUY" else "BUY"
        r = rsi(cl, rsi_n)
        if r is not None:
            if lo is not None and direction == "BUY" and r <= lo:
                continue
            if hi is not None and direction == "SELL" and r >= hi:
                continue
        if trend_n:
            ts = sma(cl, trend_n)
            if ts is not None:
                if direction == "BUY" and closes[i] <= ts:
                    continue
                if direction == "SELL" and closes[i] >= ts:
                    continue
        if cool_bars and i - last_close_i < cool_bars:
            continue
        if open_pos:
            continue  # one position per key
        entry = closes[i]
        sl_d = sl_atr * a
        tp_d = sl_d if sym_levels else tp_atr * a
        sl = entry - sl_d if direction == "BUY" else entry + sl_d
        tp = entry + tp_d if direction == "BUY" else entry - tp_d
        open_pos.append(dict(direction=direction, entry=entry, sl=sl, tp=tp,
                             trail=sl, best=entry, trail_dist=trail_atr * a,
                             re_count=0, opened_i=i))
    return trades


def summarize(trades):
    if not trades:
        return dict(n=0, winrate=0.0, exp_r=0.0, sum_r=0.0)
    wins = sum(1 for t in trades if t["status"] == "win")
    n = len(trades)
    sr = sum(t["r"] for t in trades)
    return dict(n=n, winrate=100.0 * wins / n, exp_r=sr / n, sum_r=sr)


def fmt(label, s):
    return (f"{label:<26} n={s['n']:4}  winrate {s['winrate']:5.1f}%  "
            f"expectancy {s['exp_r']:+.3f}R  total {s['sum_r']:+.1f}R")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pairs", help="comma list, e.g. GBPUSD,USDCAD (default: config watchlist)")
    ap.add_argument("--timeframes", help="comma list (default: config timeframes)")
    ap.add_argument("--split", help="UTC date YYYY-MM-DD for a train/test split")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    reentry = cfg.get("reentry", {})

    watch = cfg.get("watchlist", [])
    if args.pairs:
        wanted = {p.strip().upper() for p in args.pairs.split(",")}
        watch = [it for it in watch
                 if (it.get("name") or f"{it.get('base','')}{it.get('quote','')}").upper() in wanted]
    tfs = args.timeframes.split(",") if args.timeframes else cfg.get("timeframes", ["1h"])
    split = calendar.timegm(time.strptime(args.split, "%Y-%m-%d")) if args.split else None

    all_trades = []
    for item in watch:
        name = item.get("name") or f"{item.get('base','')}{item.get('quote','')}"
        sym = fetch(item)
        # same per-asset-class override the live scanner uses (forex / spot / ...)
        params = params_for(cfg, item.get("asset_class", "forex"))
        params["reentry"] = reentry
        # same per-instrument timeframe cut the live scanner uses
        skip_tfs = set(item.get("exclude_timeframes") or [])
        for tf in tfs:
            if tf in skip_tfs:
                continue
            period = PERIOD_FOR_BACKTEST.get(tf, "60d")
            try:
                candles, _ = feeds.candles_for(item.get("asset_class", "forex"), sym, tf, period)
            except Exception as exc:
                print(f"  skip {name} {tf}: {exc}")
                continue
            candles = candles[:-1]  # drop the still-forming bar
            if len(candles) < 100:
                continue
            trades = run_series(candles, params)
            for t in trades:
                t["key"] = f"{name} {tf}"
            s = summarize(trades)
            print(fmt(f"{name} {tf}", s))
            all_trades += trades

    print("-" * 72)
    print(fmt("TOTAL", summarize(all_trades)))
    for tf in tfs:
        print(fmt(f"  {tf}", summarize([t for t in all_trades if t["key"].endswith(" " + tf)])))
    if split:
        tr = [t for t in all_trades if t["t_open"] < split]
        te = [t for t in all_trades if t["t_open"] >= split]
        print("-" * 72)
        print("split at", args.split, "UTC")
        print(fmt("  train", summarize(tr)))
        print(fmt("  test", summarize(te)))


if __name__ == "__main__":
    main()
