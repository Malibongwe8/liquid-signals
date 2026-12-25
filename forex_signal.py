"""Intraday signal engine: analyse FX, indices and synthetic volatility
indices, render a candlestick entry/TP/SL chart, push to Telegram.

Timeframes: any of 5m / 15m / 30m / 1h / 4h / 1d (config ``timeframes``). Candles come from
Yahoo Finance OHLC for FX ("EURUSD=X"), cash indices ("^DJI"/"^NDX") and crypto
("BTC-USD"), and from the Deriv WebSocket API for synthetic volatility indices
(R_10/R_25/R_50/R_100).

Signal logic
------------
Direction starts from the SMA regime (fast > slow -> BUY, fast < slow -> SELL),
then - while ``direction_from_sr`` is true - is overridden by price location:
nearer the strongest resistance -> BUY, nearer the strongest support -> SELL.
Levels are ATR-scaled:
    entry = latest close
    SL    = entry -/+ sl_atr * ATR
    TP    = entry +/- tp_atr * ATR   (exit at this target when exit_at_tp is on,
                                      otherwise a chart reference and the exit
                                      is a trailing stop)
where ATR is the true range over ``atr_period`` candles.

A message is sent only when an instrument+timeframe regime *changes*, so the
channel is not spammed with the same bias every loop.

Usage:
    python forex_signal.py            # one pass
    python forex_signal.py --test     # render a chart + send one TEST message
    python forex_signal.py --watch    # loop every poll_seconds
    python forex_signal.py --help     # status/stats/positions/pause/resume
"""
from __future__ import annotations

import fcntl
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

import feeds
import telegram
import tradebook

ROOT = Path(__file__).resolve().parent
CHARTS = ROOT / "charts"
STATE = ROOT / "forex_state.json"
CONTROL = ROOT / "control.json"
OFFSET = ROOT / "telegram_offset.json"
WORKFLOW = "signal-scan"


def load_config():
    return json.loads((ROOT / "config.json").read_text())


def _read_control():
    """The runtime control flags (paused, group) from control.json."""
    if CONTROL.exists():
        try:
            return json.loads(CONTROL.read_text())
        except Exception:
            return {}
    return {}


def _write_control(**fields):
    """Merge flags into control.json (survives across runs via the cache)."""
    data = _read_control()
    data.update(fields)
    data["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    CONTROL.write_text(json.dumps(data, indent=2))


def _paused():
    """True when the operator has paused signal sending (control.json)."""
    return bool(_read_control().get("paused"))


def _item_name(item):
    """Display name of a watchlist entry (name, or BASE/QUOTE for FX)."""
    return item.get("name") or f"{item.get('base', '')}{item.get('quote', '')}"


def _active_group(cfg):
    """The group currently being scanned (control.json override, else config)."""
    g = _read_control().get("group") or cfg.get("groups", {}).get("active") or "A"
    return str(g).upper()


def _is_weekend(cfg):
    """True on the configured weekend weekdays (UTC) -> crypto-only universe."""
    days = set(cfg.get("schedule", {}).get("weekend_days", ["Sat", "Sun"]))
    return datetime.now(timezone.utc).strftime("%a") in days


def _group_match(item, spec):
    """True if a watchlist entry belongs to the group described by ``spec``."""
    if not spec:
        return True  # group A / no rule = every open pair
    names = spec.get("names")
    if names:
        return _item_name(item) in names
    fx_group = spec.get("fx_group")
    if fx_group:
        return item["asset_class"] == "forex" and item.get("group") == fx_group
    groups = spec.get("groups")
    if groups:
        return item.get("group") in groups
    classes = spec.get("asset_classes")
    if classes:
        return item["asset_class"] in classes
    return True


def _universe(cfg):
    """Instruments to scan right now, after the weekend + group filters.

    Weekends (FX/indices closed) use only items flagged ``weekend``. On other
    days the *default* group A also drops items flagged ``weekend_only``; an
    explicitly chosen group (B/C) instead scans exactly its own members.
    """
    items = [w for w in cfg["watchlist"]
             if w["asset_class"] in ("forex", "index", "spot", "synthetic")]
    weekend = _is_weekend(cfg)
    if weekend:
        return [w for w in items if w.get("weekend")]
    g = _active_group(cfg)
    spec = cfg.get("groups", {}).get("definitions", {}).get(g)
    if g == "A" or spec is None:
        return [w for w in items if not w.get("weekend_only")]
    return [w for w in items if _group_match(w, spec)]


def _gh(*cmd):
    """Run the gh CLI; returns (returncode, combined output)."""
    try:
        r = subprocess.run(["gh", *cmd], capture_output=True, text=True, timeout=60)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return 127, "gh CLI not found"
    except Exception as exc:  # pragma: no cover
        return 1, str(exc)


def _repo_slug():
    """owner/name parsed from the git 'origin' remote, or None."""
    try:
        r = subprocess.run(["git", "-C", str(ROOT), "remote", "get-url", "origin"],
                           capture_output=True, text=True, timeout=15)
        m = re.search(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?\s*$", r.stdout.strip())
        return m.group(1) if m else None
    except Exception:
        return None


def set_paused(paused, remote=False):
    """Record the pause flag in control.json.

    ``remote=True`` (used by the CLI on your own machine) also dispatches the
    change to the running GitHub loop, because your local control.json is not
    the one the runner uses. The Telegram handler runs *on the runner*, so it
    calls this with ``remote=False``.
    """
    _write_control(paused=paused)
    print(f"signals -> {'PAUSED' if paused else 'RUNNING'}  (control.json)")
    if remote:
        _dispatch("pause" if paused else "resume")


def set_group(group, remote=False):
    """Select which group is scanned (A/B/C), persisted in control.json.

    ``remote=True`` (CLI on your own machine) also pushes it to the live GitHub
    loop; the Telegram handler runs on the runner so it uses ``remote=False``.
    """
    group = str(group).upper()
    _write_control(group=group)
    print(f"scan group -> {group}  (control.json)")
    if remote:
        _dispatch(f"group:{group}")


def _dispatch(command):
    """Ask the live GitHub loop to apply a command (pause/resume)."""
    repo = _repo_slug()
    if not repo:
        print("  (no GitHub remote detected; only this local copy is affected)")
        return
    rc, out = _gh("workflow", "run", WORKFLOW, "--repo", repo, "--ref", "main",
                  "-f", f"command={command}")
    print(f"  dispatched command={command!r}: {'ok' if rc == 0 else out}")


def params_for(cfg, asset_class):
    """Strategy parameters for an asset class: default overlaid by its block."""
    params = dict(cfg["strategy"]["default"])
    params.update(cfg["strategy"].get(asset_class, {}))
    return params


def sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def atr(candles, n):
    """Average true range over the last n candles."""
    if len(candles) <= n:
        return None
    trs = []
    for i in range(len(candles) - n, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(pc - l)))
    return sum(trs) / len(trs)


def rsi(values, n=14):
    """Simple RSI on closes: 100 - 100 / (1 + avg gain / avg loss) over n bars.

    Used as an exhaustion filter: the engine fades a fresh SMA crossover, but
    fading a move that is already badly oversold/overbought is where the
    direction goes wrong most often (see ``build_signal``).
    """
    if len(values) <= n:
        return None
    gains = sum(max(values[i] - values[i - 1], 0)
                for i in range(len(values) - n, len(values)))
    losses = sum(max(values[i - 1] - values[i], 0)
                 for i in range(len(values) - n, len(values)))
    if gains == 0 and losses == 0:
        return 50.0
    if losses == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + gains / losses)


def support_resistance(candles, atr_, window=3, tol_atr=0.6, max_zones=2):
    """Strongest horizontal support/resistance levels (pivot clusters).

    A pivot high is a candle whose high is the highest within ``window`` bars
    on each side (mirrored for lows). Pivots within ``tol_atr`` x ATR of each
    other are merged into one zone; the more pivots a zone contains, the
    *stronger* it is. Levels are split by the latest close into support
    (below price) and resistance (above price), each sorted strongest-first.

    Returns ``(supports, resistances)`` as lists of ``(price, touches)``.
    """
    if atr_ is None or len(candles) < window * 2 + 1:
        return [], []
    highs, lows = [], []
    for i in range(window, len(candles) - window):
        seg = candles[i - window:i + window + 1]
        if candles[i]["h"] >= max(c["h"] for c in seg):
            highs.append(candles[i]["h"])
        if candles[i]["l"] <= min(c["l"] for c in seg):
            lows.append(candles[i]["l"])
    tol = tol_atr * atr_
    price = candles[-1]["c"]

    def cluster(values):
        values = sorted(values)
        zones = []  # [mean, count]
        for v in values:
            if zones and v - zones[-1][0] <= tol:
                mean, n = zones[-1]
                zones[-1] = [(mean * n + v) / (n + 1), n + 1]
            else:
                zones.append([v, 1])
        return zones

    res = [z for z in cluster(highs) if z[0] > price]
    sup = [z for z in cluster(lows) if z[0] < price]
    res.sort(key=lambda z: (-z[1], z[0] - price))
    sup.sort(key=lambda z: (-z[1], price - z[0]))
    return sup[:max_zones], res[:max_zones]


def sr_bias(candles, atr_, price, max_zones=1):
    """Signal direction from proximity to support/resistance.

    Rule: price nearer the **resistance** -> BUY, nearer the **support** -> SELL.
    Uses the same strongest zones the chart highlights (``max_zones=1``), so the
    direction always agrees with the red/green lines drawn on the signal.
    Returns ``(direction, near)`` where ``near`` is ``"resistance"`` or
    ``"support"``; ``None`` when no level exists on either side.
    """
    sup, res = support_resistance(candles, atr_, max_zones=max_zones)
    dr = min((lvl - price for lvl, _ in res), default=None)  # gap up to resistance
    ds = min((price - lvl for lvl, _ in sup), default=None)  # gap down to support
    if dr is None and ds is None:
        return None
    if ds is None or (dr is not None and dr < ds):
        return "BUY", "resistance"
    return "SELL", "support"


# Yahoo range needed to get enough candles at each interval.
PERIOD_FOR = {"5m": "5d", "15m": "1mo", "30m": "1mo", "1h": "1mo",
              "4h": "3mo", "1d": "6mo"}


def instrument(item):
    """Resolve a watchlist entry -> (yahoo_symbol, name, decimals, unit, unit_name).

    ``forex`` entries carry base/quote (e.g. EUR/USD -> "EURUSD=X"); ``index``
    and ``spot`` (crypto) entries carry a Yahoo symbol directly (e.g. "^VIX",
    "BTC-USD") plus a display ``name`` and optional ``decimals``. Pips apply to
    FX; indices are quoted in points, crypto in USD.
    """
    if item["asset_class"] == "forex":
        base, quote = item["base"], item["quote"]
        if quote.upper() == "JPY":
            return f"{base}{quote}=X", f"{base}/{quote}", 3, 0.01, "pips"
        return f"{base}{quote}=X", f"{base}/{quote}", 5, 0.0001, "pips"
    if item["asset_class"] == "synthetic":
        sym = item["symbol"]  # Deriv symbol, e.g. "R_10"
        return (sym, item.get("name", sym), item.get("decimals", 2),
                item.get("unit", 1.0), item.get("unit_name", "pts"))
    sym = item["symbol"]
    default_unit = "USD" if item["asset_class"] == "spot" else "pts"
    return (sym, item.get("name", sym), item.get("decimals", 2),
            item.get("unit", 1.0), item.get("unit_name", default_unit))


def analyze(item, interval, params):
    symbol, name, decimals, unit, unit_name = instrument(item)
    period = item.get("period") or PERIOD_FOR.get(interval, "1mo")
    candles, _ = feeds.candles_for(item["asset_class"], symbol, interval, period)
    closes = [c["c"] for c in candles]
    if len(closes) < params["slow"] + 1:
        return None
    fast = sma(closes, params["fast"])
    slow = sma(closes, params["slow"])
    a = atr(candles, params["atr_period"])
    if a is None:
        return None
    trend_n = params.get("trend_sma")
    return {
        "candles": candles,
        "label": f"{name} {interval}",
        "symbol": symbol,
        "feed": item["asset_class"],
        "period": period,
        "decimals": decimals,
        "unit": unit,
        "unit_name": unit_name,
        "price": closes[-1],
        "fast": fast,
        "slow": slow,
        "atr": a,
        "rsi": rsi(closes, params.get("rsi_period", 14)),
        "trend_sma": sma(closes, trend_n) if trend_n else None,
        "regime": "up" if fast > slow else "down",
    }


def build_signal(a, params):
    direction = "BUY" if a["regime"] == "up" else "SELL"
    # Direction override: nearer resistance -> BUY, nearer support -> SELL.
    sr_near = None
    if params.get("direction_from_sr", True):
        bias = sr_bias(a["candles"][-150:], a["atr"], a["price"])
        if bias:
            direction, sr_near = bias
    # Invert: send the opposite of the direction the engine chose (fade it).
    inverted = bool(params.get("invert", False))
    if inverted:
        direction = "SELL" if direction == "BUY" else "BUY"
    # RSI exhaustion filter: do not fade a move that is already at an extreme.
    # Backtested on GBPUSD/USDCAD/GBPJPY/BTCUSD (5m/15m/30m/1h, ~2.6k signals):
    # skipping BUY when RSI <= 30 and SELL when RSI >= 70 lifts expectancy from
    # +0.07R to +0.10R per trade and holds in both halves of the sample.
    r = a.get("rsi")
    if r is not None:
        lo = params.get("skip_buy_rsi_below")
        hi = params.get("skip_sell_rsi_above")
        if lo is not None and direction == "BUY" and r <= lo:
            a["skip_reason"] = f"RSI exhaustion {r:.0f}"
            return None
        if hi is not None and direction == "SELL" and r >= hi:
            a["skip_reason"] = f"RSI exhaustion {r:.0f}"
            return None
    # Long-term trend alignment: fade the short-term swing only WITH the
    # long-term trend (buy dips while price is above the trend SMA, sell
    # rallies while it is below). Backtested over GBPUSD/USDCAD/GBPJPY
    # (5m/15m/30m/1h, ~2.1k signals): win rate 53% -> 69% and expectancy
    # +0.04R -> +0.055R, holding in both halves of the sample.
    ts = a.get("trend_sma")
    if ts is not None:
        if direction == "BUY" and a["price"] <= ts:
            a["skip_reason"] = f"against trend SMA {ts:.{a['decimals']}f}"
            return None
        if direction == "SELL" and a["price"] >= ts:
            a["skip_reason"] = f"against trend SMA {ts:.{a['decimals']}f}"
            return None
    entry, atr_ = a["price"], a["atr"]
    sl_d = params["sl_atr"] * atr_
    tp_d = params["tp_atr"] * atr_
    if params.get("symmetric_levels", False):
        tp_d = sl_d  # TP and SL sit the SAME distance from entry
    if direction == "BUY":
        sl, tp = entry - sl_d, entry + tp_d
    else:
        sl, tp = entry + sl_d, entry - tp_d
    risk = abs(entry - sl)
    rr = abs(tp - entry) / risk if risk else 0.0
    return {"direction": direction, "entry": entry, "tp": tp, "sl": sl, "rr": rr,
            "trail_atr": params.get("trail_atr", 3.0), "sr_near": sr_near,
            "inverted": inverted,
            "exit_at_tp": bool(params.get("exit_at_tp", False))}


def render_chart(a, s, path, reentry=False, inverted=False):
    candles = a["candles"][-150:]
    n = len(candles)
    d = a["decimals"]

    fig, ax = plt.subplots(figsize=(10, 5.5), dpi=130)
    for i, c in enumerate(candles):
        up = c["c"] >= c["o"]
        color = "#1a9850" if up else "#d73027"
        ax.vlines(i, c["l"], c["h"], color=color, lw=0.8)
        lo, hi = sorted((c["o"], c["c"]))
        ax.add_patch(Rectangle((i - 0.3, lo), 0.6, max(hi - lo, 1e-9),
                               facecolor=color, edgecolor=color, lw=0.4))

    # Strong resistance (red) and support (green): the strongest pivot cluster
    # above / below price, drawn as a shaded zone + labelled line.
    sup, res = support_resistance(candles, a.get("atr"), max_zones=1)
    band = 0.3 * a["atr"] if a.get("atr") else 0.0
    for lvl, touches in res:
        ax.axhspan(lvl - band, lvl + band, facecolor="#d73027", alpha=0.10, zorder=0)
        ax.axhline(lvl, color="#d73027", lw=2.0, alpha=0.85,
                   label=f"resistance {lvl:.{d}f} ({int(touches)}x)")
    for lvl, touches in sup:
        ax.axhspan(lvl - band, lvl + band, facecolor="#1a9850", alpha=0.10, zorder=0)
        ax.axhline(lvl, color="#1a9850", lw=2.0, alpha=0.85,
                   label=f"support {lvl:.{d}f} ({int(touches)}x)")

    ax.axhline(s["entry"], color="#555555", ls="--", lw=1.1,
               label=f"entry {s['entry']:.{d}f}")
    ax.axhline(s["tp"], color="#1a9850", ls="--", lw=1.3,
               label=f"target {s['tp']:.{d}f} ({'tp' if s.get('exit_at_tp') else 'trail'})")
    ax.axhline(s["sl"], color="#d73027", lw=1.5, label=f"SL {s['sl']:.{d}f}")

    step = max(1, n // 8)
    ticks = list(range(0, n, step))
    ax.set_xticks(ticks)
    ax.set_xticklabels(
        [datetime.fromtimestamp(candles[i]["t"], timezone.utc).strftime("%m-%d %H:%M")
         for i in ticks], rotation=30, ha="right", fontsize=7)

    if reentry:
        # A reversal after a stop-out: mark it in purple so it is unmistakable.
        ax.set_title(f"REVERSAL (previous SL hit)   {a['label']}  {s['direction']}",
                     color="#8a2be2", fontweight="bold")
        ax.text(0.5, 1.01, "REVERSAL — opposite side, same range",
                transform=ax.transAxes, ha="center", va="bottom",
                fontsize=10, fontweight="bold", color="white",
                bbox=dict(facecolor="#8a2be2", edgecolor="none",
                          boxstyle="round,pad=0.35"))
    elif inverted:
        # An inverted (faded) signal: also purple, to match the 💜 push style.
        ax.set_title(f"INVERTED   {a['label']}  {s['direction']}",
                     color="#8a2be2", fontweight="bold")
        ax.text(0.5, 1.01, "INVERTED — opposite of the trend signal, equal TP/SL gap",
                transform=ax.transAxes, ha="center", va="bottom",
                fontsize=10, fontweight="bold", color="white",
                bbox=dict(facecolor="#8a2be2", edgecolor="none",
                          boxstyle="round,pad=0.35"))
    else:
        ax.set_title(f"{a['label']}  {s['direction']} signal  (candles)",
                     color="#1a9850" if s["direction"] == "BUY" else "#d73027",
                     fontweight="bold")
    ax.set_ylabel("price")
    ax.grid(alpha=0.2)
    ax.legend(loc="best", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def _exit_line(s, params):
    """Caption exit line: take-profit at the target, or the trailing stop."""
    if s.get("exit_at_tp"):
        return "Exit:  take-profit at target (closes when target is touched)"
    trail = params.get("trail_atr", 3.0)
    return f"Exit:  trailing stop ({trail:g}xATR behind price)"


def caption_for(a, s, params, now):
    d, unit, un = a["decimals"], a["unit"], a["unit_name"]
    tp_u = abs(s["tp"] - s["entry"]) / unit
    sl_u = abs(s["entry"] - s["sl"]) / unit
    trail = params.get("trail_atr", 3.0)
    if s.get("sr_near"):
        basis = (f"Basis: S/R \u2014 price nearer {s['sr_near']} "
                 f"(regime {a['regime']}), ATR{params['atr_period']} {a['atr']:.{d}f}")
    else:
        basis = (f"Basis: trend {a['regime']} "
                 f"(SMA{params['fast']}/{params['slow']}), "
                 f"ATR{params['atr_period']} {a['atr']:.{d}f}")
    return (
        f"{a['label']}  {s['direction']}\n"
        f"Entry: {s['entry']:.{d}f}\n"
        f"SL:    {s['sl']:.{d}f}  (-{tradebook.fmt_units(sl_u, d)} {un})\n"
        f"Target:{s['tp']:.{d}f}  (+{tradebook.fmt_units(tp_u, d)} {un})\n"
        f"{_exit_line(s, params)}\n"
        f"{basis}\n"
        f"Time:  {now}"
    )


def _inverted_caption(a, s, params, now):
    """💜 caption for an inverted (faded) signal.

    The engine chose one side; we send the OPPOSITE, with TP and SL the same
    distance from entry. Telegram cannot colour text, so the purple is carried
    by the 💜 marker and the purple chart title.
    """
    d, unit, un = a["decimals"], a["unit"], a["unit_name"]
    tp_u = abs(s["tp"] - s["entry"]) / unit
    sl_u = abs(s["entry"] - s["sl"]) / unit
    trail = params.get("trail_atr", 3.0)
    return (
        "\U0001f49c "
        f"{a['label']}  {s['direction']}\n"
        f"Entry: {s['entry']:.{d}f}\n"
        f"SL:    {s['sl']:.{d}f}  (-{tradebook.fmt_units(sl_u, d)} {un})\n"
        f"Target:{s['tp']:.{d}f}  (+{tradebook.fmt_units(tp_u, d)} {un}){'   (same range)' if not s.get('exit_at_tp') else ''}\n"
        f"{_exit_line(s, params)}\n"
        f"Inverse of trend {a['regime']} "
        f"(SMA{params['fast']}/{params['slow']}), ATR{params['atr_period']} {a['atr']:.{d}f}\n"
        f"Time:  {now}  \U0001f49c"
    )


def _reversal_caption(t, s, now):
    """💜 caption for a reversal (fired after a stop-out).

    Telegram bot messages cannot carry font colours, so the purple is carried by
    the 💜 marker here and by the purple chart title.
    """
    d = t["decimals"]
    return (
        "\U0001f49c "
        f"{t['key']}  {s['direction']}  \u2014 REVERSAL "
        f"(previous {t['direction']} hit SL)\n"
        f"Entry: {s['entry']:.{d}f}   (where it stopped out)\n"
        f"SL:    {s['sl']:.{d}f}   (same range)\n"
        f"Target:{s['tp']:.{d}f}   (same range)\n"
        f"Time:  {now}  \U0001f49c"
    )


def _maybe_reentry(db, t, cfg, now, send=True):
    """Reverse a stopped-out trade: issue the OPPOSITE direction.

    The reversal is entered where the loss closed and keeps the lost trade's
    range - its stop and target sit the same distance away, just mirrored.
    Returns the new trade, or None if disabled / already reversed once.
    """
    r = cfg.get("reentry", {})
    if not r.get("enabled", True) or t["status"] != "loss":
        return None
    if t.get("reentry_count", 0) >= int(r.get("max", 1)):
        return None
    risk = abs(t["entry"] - t["sl"])          # original loss range
    target = abs(t["tp"] - t["entry"])        # original win range
    if not risk or not target or t.get("exit") is None:
        return None
    mult = float(r.get("sl_mult", 1.0))
    direction = "SELL" if t["direction"] == "BUY" else "BUY"
    entry = t["exit"]
    if direction == "BUY":
        sl, tp = entry - mult * risk, entry + target
    else:
        sl, tp = entry + mult * risk, entry - target
    sig = {"direction": direction, "entry": entry, "tp": tp, "sl": sl,
           "rr": 0.0, "trail_atr": t.get("trail_atr", 3.0)}
    a = {"feed": t.get("feed", "index"), "unit": t["unit"],
         "unit_name": t["unit_name"], "decimals": t["decimals"],
         "atr": t.get("atr")}
    new = tradebook.open_trade(db, t["key"], t["item"], t["tf"], t["symbol"],
                               t["period"], sig, a, now,
                               reentry_of=t["id"],
                               reentry_count=t.get("reentry_count", 0) + 1)
    if new and send:
        try:
            candles, _ = feeds.candles_for(t.get("feed", "index"), t["symbol"],
                                           t["tf"], t["period"])
            ra = {"candles": candles, "decimals": t["decimals"], "label": t["key"],
                  "atr": t.get("atr")}
            png = CHARTS / f"reversal_{t['id']}.png"
            render_chart(ra, sig, png, reentry=True)
            n = telegram.broadcast_photo(png, _reversal_caption(t, sig, now),
                                         parse_mode="HTML",
                                         pair=_item_name(t.get("item", {})),
                                         tf=t.get("tf"))
            print(f"  [reversal] chart -> {n} subscriber(s)")
        except Exception as exc:
            print(f"  [reversal] chart/send failed: {exc}")
    return new


def scan(cfg, send=True):
    """Serialize scans across processes so trades are never settled twice."""
    if send and _paused():
        print("  [paused] sending is paused (run: python forex_signal.py --resume)")
        return []
    lock = open(ROOT / "scan.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("  [skip] another scan is already running")
        lock.close()
        return []
    try:
        return _scan(cfg, send)
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


TF_MINUTES = {"5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}


def _in_cooldown(db, key, tf, bars):
    """True while fewer than ``bars`` of this timeframe have passed since a
    position on this key last closed."""
    mins = TF_MINUTES.get(tf)
    if not mins or not bars:
        return False
    last = max((t.get("closed_at") or 0 for t in db["trades"]
                if t.get("key") == key and t.get("status") != "open"), default=0)
    return bool(last) and (time.time() - last) < bars * mins * 60


def _scan(cfg, send=True):
    tfs = cfg.get("timeframes", ["1h"])

    CHARTS.mkdir(exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    db = tradebook.load()
    closed = tradebook.settle(db)
    if send:
        for t in closed:
            try:
                n = telegram.broadcast(tradebook.result_message(t),
                                       pair=_item_name(t.get("item", {})),
                                       tf=t.get("tf"))
                print(f"  [closed] {t['key']} {t['status']} "
                      f"{t['result_units']:+.0f} {t['unit_name']} ({t['r']:+.2f}R)"
                      f"  -> {n} subscriber(s)")
            except Exception as exc:
                print(f"  [closed] {t['key']} !! send failed: {exc}")
        # Losers are reversed: the OPPOSITE signal, same range (purple).
        for t in closed:
            new = _maybe_reentry(db, t, cfg, now, send=True)
            if new:
                d = new["decimals"]
                print(f"  [reversal] {new['key']} {new['direction']} "
                      f"entry {new['entry']:.{d}f}  TP {new['tp']:.{d}f}  "
                      f"SL {new['sl']:.{d}f}")
    tradebook.save(db)

    state = json.loads(STATE.read_text()) if STATE.exists() else {}

    items = _universe(cfg)
    sent = []
    for item in items:
        name = item.get("name") or f"{item.get('base', '')}/{item.get('quote', '')}"
        params = params_for(cfg, item["asset_class"])
        # Per-instrument timeframe cut: a watchlist item may list
        # "exclude_timeframes" (e.g. ["30m"]) to skip timeframes that
        # backtested negative for that pair.
        skip_tfs = set(item.get("exclude_timeframes") or [])
        for tf in tfs:
            if tf in skip_tfs:
                continue
            key = f"{name} {tf}"
            try:
                a = analyze(item, tf, params)
            except Exception as exc:
                print(f"  [skip] {key}: {exc}")
                continue
            if a is None:
                print(f"  [skip] {key}: not enough data")
                continue

            d = a["decimals"]
            prev = state.get(key)
            bias_line = f"  {key:<18} px={a['price']:.{d}f}  regime={a['regime']}"
            if prev is None:
                # First sighting of this instrument+timeframe (e.g. a newly
                # added timeframe): record the baseline silently, because alerts
                # fire only on a *change* of regime, not on first observation.
                state[key] = a["regime"]
                print(bias_line + "   [baselined]")
                continue
            if prev == a["regime"]:
                print(bias_line + "   (no change)")
                continue

            cool = int(params.get("cooldown_bars", 0) or 0)
            if cool and _in_cooldown(db, key, tf, cool):
                # Let the setup reset: skip crossovers soon after a closed trade.
                state[key] = a["regime"]
                print(bias_line + f"   [skipped: cooldown {cool} bars]")
                continue
            s = build_signal(a, params)
            if s is None:
                # Filter skipped this crossover: remember the new regime so
                # the same move does not re-fire later.
                state[key] = a["regime"]
                print(bias_line + f"   [skipped: {a.get('skip_reason', 'filter')}]")
                continue
            if send:
                png = CHARTS / f"{key.replace('/', '-').replace(' ', '_')}.png"
                try:
                    if s.get("inverted"):
                        render_chart(a, s, png, inverted=True)
                        telegram.broadcast_photo(png, _inverted_caption(a, s, params, now),
                                                 pair=_item_name(item), tf=tf)
                    else:
                        render_chart(a, s, png)
                        telegram.broadcast_photo(png, caption_for(a, s, params, now),
                                                 pair=_item_name(item), tf=tf)
                except Exception as exc:
                    print(bias_line + f"   !! failed: {exc}")
                    continue
                tradebook.open_trade(db, key, item, tf, a["symbol"], a["period"],
                                     s, a, now)
            state[key] = a["regime"]
            sent.append((key, s["direction"]))
            if send:
                print(bias_line + f"   -> sent {s['direction']} "
                                  f"(entry {s['entry']:.{d}f}, "
                                  f"TP {s['tp']:.{d}f}, SL {s['sl']:.{d}f})")
            else:
                print(bias_line + f"   [seeded {s['direction']}]")

    STATE.write_text(json.dumps(state, indent=2))
    tradebook.save(db)
    return sent


def send_test(cfg):
    CHARTS.mkdir(exist_ok=True)
    item = [w for w in cfg["watchlist"]
            if w["asset_class"] in ("forex", "index", "spot", "synthetic")][0]
    params = params_for(cfg, item["asset_class"])
    a = analyze(item, cfg.get("timeframes", ["1h"])[0], params)
    s = build_signal(a, params)
    png = CHARTS / "test.png"
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    if s.get("inverted"):
        render_chart(a, s, png, inverted=True)
        cap = _inverted_caption(a, s, params, now)
    else:
        render_chart(a, s, png)
        cap = caption_for(a, s, params, now)
    n = telegram.broadcast_photo(png, "TEST\n" + cap)
    print(f"sent test to {n} subscriber(s)")
    return n


def send_report(cfg):
    db = tradebook.load()
    tradebook.settle(db)
    tradebook.save(db)
    n = telegram.broadcast(tradebook.report_text(db))
    print(f"sent report to {n} subscriber(s)")
    return n


HELP_TG = """\
liquid-signals bot commands

/start   - join and start receiving signals
/menu    - show this list
/status  - run state + active group + win-rates
/group   - show or switch the scan group (/group a|b|c) (operator)

My signal filter (personal):
/filter  - show what I receive (pairs, timeframes, USD-only)
/pairs   - my pairs: /pairs EURUSD XAUUSD | /pairs add BTCUSD | /pairs all
/tf      - my timeframes: /tf 1h 4h 1d | /tf add 30m | /tf all
/usd     - toggle USD-pairs-only

/daily   - today's closed-trade stats
/weekly  - last 7 days stats
/monthly - last 30 days stats
/positions - list open paper positions
/pause   - stop sending signals (operator)
/resume  - resume sending signals (operator)"""

_TF_ORDER = ["5m", "15m", "30m", "1h", "4h", "1d"]


def _tf_key(tf):
    return _TF_ORDER.index(tf) if tf in _TF_ORDER else len(_TF_ORDER)


def _filter_text(cid):
    """Show a subscriber's personal signal filter."""
    p = telegram.get_prefs(cid)
    pairs = p.get("pairs", [])
    tfs = p.get("timeframes", [])
    return (
        "MY SIGNAL FILTER\n"
        f"Pairs:      {', '.join(pairs) if pairs else 'all'}\n"
        f"Timeframes: {', '.join(sorted(tfs, key=_tf_key)) if tfs else 'all'}\n"
        f"USD only:   {'on' if p.get('usd_only') else 'off'}\n"
        "Commands: /pairs, /tf, /usd  (use 'all' to reset)"
    )


def _groups_text(cfg):
    """Human-readable list of the configured groups, marking the active one."""
    defs = cfg.get("groups", {}).get("definitions", {})
    cur = _active_group(cfg)
    lines = [f"Active group: {cur}"]
    for k, v in defs.items():
        mark = "  <- active" if k == cur else ""
        lines.append(f"  {k} - {v.get('label', '')}{mark}")
    lines.append("Switch with /group a|b|c (operator).")
    return "\n".join(lines)


def setup_bot():
    """Register the '/' command menu with Telegram."""
    cmds = [
        {"command": "start", "description": "Join and receive signals"},
        {"command": "filter", "description": "Show my signal filter"},
        {"command": "pairs", "description": "Choose pairs I receive"},
        {"command": "tf", "description": "Choose timeframes I receive"},
        {"command": "usd", "description": "USD pairs only on/off"},
        {"command": "group", "description": "Show or switch the scan group"},
        {"command": "status", "description": "Run state + win-rates"},
        {"command": "daily", "description": "Today's stats"},
        {"command": "weekly", "description": "Last 7 days stats"},
        {"command": "monthly", "description": "Last 30 days stats"},
        {"command": "positions", "description": "Open paper positions"},
        {"command": "pause", "description": "Stop sending signals"},
        {"command": "resume", "description": "Resume sending signals"},
        {"command": "menu", "description": "List commands"},
    ]
    res = telegram.set_commands(cmds)
    print("setMyCommands ok=", res.get("ok"))


def run_command(text, cfg, from_chat=None):
    """Map an incoming '/command' to its reply text (and any side effect).

    Anyone may join with /start and then read stats; only the configured
    operator chat may pause/resume.
    """
    cmd = text.split()[0].split("@")[0].lower()
    owner = telegram.chat_id()
    is_owner = (owner is not None and from_chat is not None
                and int(from_chat) == int(owner))
    db = tradebook.load()

    if cmd in ("/start", "/menu", "/help"):
        if from_chat is not None and not is_owner and telegram.add_subscriber(from_chat):
            return "Connected - you'll receive live signals here.\n\n" + HELP_TG
        return HELP_TG

    if from_chat is None or int(from_chat) not in telegram.subscribers():
        return "Send /start to join the signal list."

    if cmd == "/pause":
        if not is_owner:
            return "Only the operator can pause the system."
        set_paused(True)
        return "PAUSED - signals muted. Send /resume to restart."
    if cmd == "/resume":
        if not is_owner:
            return "Only the operator can resume the system."
        set_paused(False)
        return "RUNNING - signals resume on the next scan."
    if cmd in ("/status", "/stats"):
        return tradebook.status_text(db, _paused(), _active_group(cfg))
    if cmd == "/group":
        parts = text.split()
        defs = cfg.get("groups", {}).get("definitions", {})
        if len(parts) < 2:
            return _groups_text(cfg)
        g = parts[1].upper()
        if g not in defs:
            return f"Unknown group {g}. Options: {', '.join(defs)}."
        if not is_owner:
            return "Only the operator can change the scan group."
        set_group(g)
        return (f"Scan group set to {g} - {defs[g].get('label', '')}.\n"
                "Signals now follow this group.")

    # --- personal signal filter (per subscriber) ---
    if cmd in ("/filter", "/filters", "/settings"):
        return _filter_text(from_chat)
    if cmd in ("/pairs", "/pair"):
        args = text.split()[1:]
        cur = list(telegram.get_prefs(from_chat).get("pairs", []))
        if not args:
            return ("MY PAIRS  " + (", ".join(cur) if cur else "all (no filter)") +
                    "\nUse: /pairs EURUSD XAUUSD   |   /pairs add BTCUSD   |   /pairs all")
        sub = args[0].lower()
        if sub in ("all", "reset", "clear", "none"):
            telegram.set_prefs(from_chat, pairs=[])
            return "Pairs: all - you'll receive every pair."
        if sub in ("add", "+"):
            new = sorted({telegram.norm_pair(x) for x in cur} |
                         {telegram.norm_pair(x) for x in args[1:]})
            telegram.set_prefs(from_chat, pairs=new)
            return "Pairs: " + ", ".join(new)
        if sub in ("remove", "rm", "del", "delete", "-"):
            new = sorted({telegram.norm_pair(x) for x in cur} -
                         {telegram.norm_pair(x) for x in args[1:]})
            telegram.set_prefs(from_chat, pairs=new)
            return "Pairs: " + (", ".join(new) if new else "all")
        new = sorted({telegram.norm_pair(x) for x in args})
        telegram.set_prefs(from_chat, pairs=new)
        return f"Pairs set to: {', '.join(new)}\n({len(new)} pair(s). /pairs all resets.)"
    if cmd in ("/tf", "/timeframes", "/timeframe"):
        args = text.split()[1:]
        cur = list(telegram.get_prefs(from_chat).get("timeframes", []))
        if not args:
            return ("MY TIMEFRAMES  " + (", ".join(sorted(cur, key=_tf_key)) if cur
                    else "all") + "\nOptions: 5m 15m 30m 1h 4h 1d"
                    "\nUse: /tf 1h 4h 1d   |   /tf add 30m   |   /tf all")
        sub = args[0].lower()
        if sub in ("all", "reset", "clear", "none"):
            telegram.set_prefs(from_chat, timeframes=[])
            return "Timeframes: all - you'll receive every timeframe."
        if sub in ("add", "+"):
            new = sorted({telegram.norm_tf(x) for x in cur} |
                         {telegram.norm_tf(x) for x in args[1:]}, key=_tf_key)
            telegram.set_prefs(from_chat, timeframes=new)
            return "Timeframes: " + ", ".join(new)
        if sub in ("remove", "rm", "del", "delete", "-"):
            new = sorted({telegram.norm_tf(x) for x in cur} -
                         {telegram.norm_tf(x) for x in args[1:]}, key=_tf_key)
            telegram.set_prefs(from_chat, timeframes=new)
            return "Timeframes: " + (", ".join(new) if new else "all")
        new = sorted({telegram.norm_tf(x) for x in args}, key=_tf_key)
        telegram.set_prefs(from_chat, timeframes=new)
        return ("Timeframes set to: " + ", ".join(new) + "\nUse /tf all to reset.")
    if cmd == "/usd":
        args = text.split()[1:]
        cur = telegram.get_prefs(from_chat).get("usd_only", False)
        if args and args[0].lower() in ("on", "true", "1", "yes"):
            on = True
        elif args and args[0].lower() in ("off", "false", "0", "no"):
            on = False
        else:
            on = not cur
        telegram.set_prefs(from_chat, usd_only=on)
        return ("USD pairs only: ON - only pairs containing USD will reach you."
                if on else "USD pairs only: OFF.")

    if cmd == "/daily":
        return (f"DAILY  {tradebook.today()}\n"
                + tradebook.stats_line("Today", tradebook.stats(db, tradebook.today())))
    if cmd == "/weekly":
        return ("WEEKLY  (last 7 days)\n"
                + tradebook.stats_line("Last 7d", tradebook.stats_since(db, 7)))
    if cmd == "/monthly":
        return ("MONTHLY  (last 30 days)\n"
                + tradebook.stats_line("Last 30d", tradebook.stats_since(db, 30)))
    if cmd == "/positions":
        return tradebook.positions_text(db)
    return "Unknown command.\n\n" + HELP_TG


def handle_commands(cfg):
    """Poll Telegram for operator commands and act on them.

    Anyone may '/start' to join (added to subscribers.json). The update offset
    is persisted in telegram_offset.json (carried in the runner cache) so a
    command is never handled twice across chained runs.
    """
    try:
        offset = json.loads(OFFSET.read_text())["offset"] if OFFSET.exists() else None
    except Exception:
        offset = None
    try:
        res = telegram.get_updates(offset=offset, timeout=0)
    except Exception as exc:
        print(f"  [tg] poll failed: {exc}")
        return
    if not res.get("ok"):
        print(f"  [tg] poll error: {res.get('description')}")
        return

    last = offset
    for u in res.get("result", []):
        last = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        from_chat = (msg.get("chat") or {}).get("id")
        if not from_chat or not text.startswith("/"):
            continue
        reply = run_command(text, cfg, from_chat)
        try:
            telegram.send_message(from_chat, reply)
        except Exception as exc:
            print(f"  [tg] reply failed: {exc}")
        print(f"  [tg] {text.split()[0]} from {from_chat} -> {reply.splitlines()[0]}")

    if last is not None:
        OFFSET.write_text(json.dumps({"offset": last}))


HELP = """\
liquid-signals - intraday signal engine

  python forex_signal.py              one scan now (sends any new signals)
  python forex_signal.py --watch      loop a scan every poll_seconds
  python forex_signal.py --seed       record baselines without sending
  python forex_signal.py --test       send one TEST chart to Telegram
  python forex_signal.py --report     send the daily report to Telegram

  python forex_signal.py --status     run state + active group + win-rates
  python forex_signal.py --daily      today's closed-trade stats
  python forex_signal.py --weekly     last 7 days stats
  python forex_signal.py --monthly    last 30 days stats
  python forex_signal.py --positions  list the open paper positions

  python forex_signal.py --pause      stop sending signals (mutes the loop)
  python forex_signal.py --resume     resume sending signals
  python forex_signal.py --groups     list the scan groups
  python forex_signal.py --group B    scan only group A/B/C (A=all, B=majors, C=metals+crypto)
  python forex_signal.py --setup-bot  register the Telegram '/' command menu

The same controls are available from Telegram: send /status, /group, /daily,
/weekly, /monthly, /positions, /pause, /resume or /menu to the bot.
"""


def main():
    cfg = load_config()
    args = sys.argv[1:]

    if not args:
        handle_commands(cfg)
        if _paused():
            print("PAUSED - not scanning. Send /resume or run: "
                  "python forex_signal.py --resume")
            return
        scan(cfg)
        return

    if args[0] in ("-h", "--help", "help"):
        print(HELP)
    elif "--pause" in args:
        set_paused(True, remote=True)
    elif "--resume" in args:
        set_paused(False, remote=True)
    elif "--poll-commands" in args:
        handle_commands(cfg)
    elif "--command" in args:
        cmd = args[args.index("--command") + 1].strip().lower() if len(args) > 1 else ""
        if cmd in ("pause", "resume"):
            set_paused(cmd == "pause")
        elif cmd.startswith("group:"):
            set_group(cmd.split(":", 1)[1])
        else:
            print(f"ignored unknown command: {cmd!r}")
    elif "--groups" in args:
        print(_groups_text(cfg))
    elif "--group" in args:
        i = args.index("--group")
        if len(args) > i + 1:
            set_group(args[i + 1], remote=True)
        else:
            print(_groups_text(cfg))
    elif "--setup-bot" in args:
        setup_bot()
    elif "--positions" in args:
        print(tradebook.positions_text(tradebook.load()))
    elif "--daily" in args:
        db = tradebook.load()
        print(f"DAILY STATS  {tradebook.today()}")
        print(tradebook.stats_line("Today", tradebook.stats(db, tradebook.today())))
    elif "--weekly" in args:
        print("WEEKLY STATS  (last 7 days)")
        print(tradebook.stats_line("Last 7d", tradebook.stats_since(tradebook.load(), 7)))
    elif "--monthly" in args:
        print("MONTHLY STATS  (last 30 days)")
        print(tradebook.stats_line("Last 30d", tradebook.stats_since(tradebook.load(), 30)))
    elif "--status" in args or "--stats" in args:
        print(tradebook.status_text(tradebook.load(), _paused(), _active_group(cfg)))
    elif "--test" in args:
        send_test(cfg)
    elif "--report" in args:
        send_report(cfg)
    elif "--seed" in args:
        scan(cfg, send=False)
    elif "--watch" in args:
        interval = cfg.get("poll_seconds", 300)
        print(f"watching instruments every {interval}s (Ctrl-C to stop)")
        while True:
            handle_commands(cfg)
            if _paused():
                print("  paused - not scanning")
            else:
                scan(cfg)
            time.sleep(interval)
    else:
        print(HELP)


if __name__ == "__main__":
    main()
