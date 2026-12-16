#!/usr/bin/env python3
"""
Backtest for the SMC CHoCH trendline-break strategy.
Compares ENTRY modes x STOP-LOSS modes x TAKE-PROFIT (R multiples) on real candles
and prints/saves a ranked table (also written to the GitHub Actions run summary).

Entry modes
  break   : enter at the close of the breakout candle (current bot)
  retest  : limit order at the broken trendline (pullback / correction to the line)
  pull05  : limit order 0.5 ATR back from the breakout close (shallow pullback)
SL modes
  atr15   : 1.5 ATR from entry (current bot)
  atr25   : 2.5 ATR from entry
  struct  : beyond the extreme of the swing leg before the break (+0.1 ATR buffer)
TP modes : 1R, 1.5R, 2R, 3R

Assumptions (conservative): if SL and TP are both hit in the same bar, SL wins;
a spread/slippage cost of SPREAD_ATR x ATR is charged on every trade.
"""
import os
import sys
import time

# ---------------- settings ----------------
SWING_LEN = 8
LINE_LIFE = 60
WAIT_BARS = 10        # how long a pullback limit order stays valid
MAX_HOLD = 100        # max bars a trade is held before closing at market
SPREAD_ATR = float(os.getenv("SPREAD_ATR", "0.05"))
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", "EURUSD,GBPUSD,XAUUSD").split(",") if s.strip()]
TIMEFRAMES = [int(x) for x in os.getenv("TIMEFRAMES", "5,15,60").split(",") if x.strip()]
MIN_TRADES = int(os.getenv("MIN_TRADES", "30"))

YF_MAP = {"XAUUSD": "GC=F", "XAGUSD": "SI=F", "US30": "YM=F", "NAS100": "NQ=F"}
YF_PERIOD = {5: "60d", 15: "60d", 60: "730d"}

ENTRY_MODES = ["break", "retest", "pull05"]
SL_MODES = ["atr15", "atr25", "struct"]
RRS = [1.0, 1.5, 2.0, 3.0]


# ---------------- data ----------------
def fetch(sym, tf):
    import yfinance as yf
    ticker = YF_MAP.get(sym, sym + "=X")
    df = yf.Ticker(ticker).history(period=YF_PERIOD.get(tf, "60d"), interval=f"{tf}m")
    now = time.time()
    out = []
    for idx, row in df.iterrows():
        ts = int(idx.timestamp())
        if ts + tf * 60 <= now:
            out.append((ts, float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])))
    return out


# ---------------- indicators ----------------
def atr_series(h, l, c, n=14):
    tr = []
    for i in range(len(c)):
        tr.append(h[i] - l[i] if i == 0 else max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out = [None] * len(c)
    if len(c) >= n:
        v = sum(tr[:n]) / n
        out[n - 1] = v
        for i in range(n, len(c)):
            v = (v * (n - 1) + tr[i]) / n
            out[i] = v
    return out


def breakouts(cd, atr):
    """Same CHoCH / trendline logic as the live bot. Returns breakout events with line info."""
    h, l, c = cd["h"], cd["l"], cd["c"]
    n = len(c)
    L = SWING_LEN
    swH = swL = None
    swHBar = swLBar = None
    hBroken = lBroken = True
    trend = 0
    p1x = p1y = p2x = p2y = None
    lineStart = None
    lineBroken = False
    evs = []
    for i in range(n):
        if i >= 2 * L:
            ci = i - L
            if h[ci] > max(h[ci + 1:i + 1]) and h[ci] >= max(h[i - 2 * L:ci]):
                swH, swHBar, hBroken = h[ci], ci, False
            if l[ci] < min(l[ci + 1:i + 1]) and l[ci] <= min(l[i - 2 * L:ci]):
                swL, swLBar, lBroken = l[ci], ci, False
        newChoch = False
        chX = chY = None
        if (not hBroken) and swH is not None and c[i] > swH:
            hBroken = True
            if trend != 1:
                newChoch, chX, chY = True, swHBar, swH
            trend = 1
        elif (not lBroken) and swL is not None and c[i] < swL:
            lBroken = True
            if trend != -1:
                newChoch, chX, chY = True, swLBar, swL
            trend = -1
        if newChoch:
            p1x, p1y = p2x, p2y
            p2x, p2y = chX, chY
            lineStart = i
            lineBroken = False
        slope = None
        if p1x is not None and p2x != p1x:
            slope = (p2y - p1y) / (p2x - p1x)
        active = (slope is not None and not lineBroken and lineStart is not None
                  and i > lineStart and i <= lineStart + LINE_LIFE)
        if not active:
            continue
        lineY = p2y + slope * (i - p2x)
        lineYPrev = p2y + slope * (i - 1 - p2x)
        up = c[i] > lineY and c[i - 1] <= lineYPrev
        dn = c[i] < lineY and c[i - 1] >= lineYPrev
        if (up or dn) and atr[i] is not None:
            lineBroken = True
            evs.append({"i": i, "t": cd["t"][i], "side": "BUY" if up else "SELL",
                        "slope": slope, "p2x": p2x, "p2y": p2y})
    return evs


# ---------------- trade simulation ----------------
def simulate(ev, cd, atr, entry_mode, sl_mode, rr):
    """Returns the result of one trade in R units (net of cost), or None if no trade."""
    o, h, l, c = cd["o"], cd["h"], cd["l"], cd["c"]
    n = len(c)
    b = ev["i"]
    is_long = ev["side"] == "BUY"
    A = atr[b]

    if entry_mode == "break":
        entry, start = c[b], b + 1
    else:
        fill = None
        for j in range(b + 1, min(n, b + 1 + WAIT_BARS)):
            if entry_mode == "retest":
                lvl = ev["p2y"] + ev["slope"] * (j - ev["p2x"])
                if is_long and o[j] < lvl - 0.5 * A:
                    return None          # already collapsed back through the line
                if (not is_long) and o[j] > lvl + 0.5 * A:
                    return None
            else:
                lvl = c[b] - 0.5 * A if is_long else c[b] + 0.5 * A
            if is_long and l[j] <= lvl:
                fill = (j, min(lvl, o[j]))
                break
            if (not is_long) and h[j] >= lvl:
                fill = (j, max(lvl, o[j]))
                break
        if fill is None:
            return None
        start, entry = fill
    if start >= n:
        return None

    lo = max(0, b - 2 * SWING_LEN)
    if sl_mode == "atr15":
        risk = 1.5 * A
    elif sl_mode == "atr25":
        risk = 2.5 * A
    else:
        risk = (entry - (min(l[lo:b + 1]) - 0.1 * A)) if is_long else ((max(h[lo:b + 1]) + 0.1 * A) - entry)
        if risk < 0.3 * A or risk > 4 * A:
            return None
    sl = entry - risk if is_long else entry + risk
    tp = entry + rr * risk if is_long else entry - rr * risk
    cost = SPREAD_ATR * A / risk

    end = min(n, start + MAX_HOLD)
    for k in range(start, end):
        tp_ok = (k > start) or entry_mode == "break"   # on the fill bar the order of events is unknown
        if is_long:
            if l[k] <= sl:
                return -1.0 - cost
            if tp_ok and h[k] >= tp:
                return rr - cost
        else:
            if h[k] >= sl:
                return -1.0 - cost
            if tp_ok and l[k] <= tp:
                return rr - cost
    k = end - 1
    r = ((c[k] - entry) if is_long else (entry - c[k])) / risk
    return r - cost


# ---------------- stats ----------------
def stats(rs):
    n = len(rs)
    if n == 0:
        return None
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) != 0 else float("inf")
    eq = peak = dd = 0.0
    for r in rs:
        eq += r
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"n": n, "win": 100 * len(wins) / n, "avg": sum(rs) / n, "pf": pf, "dd": dd}


def avg(x):
    return sum(x) / len(x) if x else float("nan")


# ---------------- main ----------------
def evaluate(datasets):
    """datasets: {(sym, tf): candles-dict}. Returns {combo: [(ts, R, sym, tf), ...]}"""
    res = {}
    for (sym, tf), cd in datasets.items():
        atr = atr_series(cd["h"], cd["l"], cd["c"])
        evs = breakouts(cd, atr)
        print(f"{sym} {tf}m: {len(cd['c'])} bars, {len(evs)} breakouts")
        for em in ENTRY_MODES:
            for sm in SL_MODES:
                for rr in RRS:
                    for ev in evs:
                        r = simulate(ev, cd, atr, em, sm, rr)
                        if r is not None:
                            res.setdefault((em, sm, rr), []).append((ev["t"], r, sym, tf))
    return res


def report(res):
    rows = []
    for combo, trades in res.items():
        trades.sort()
        rs = [x[1] for x in trades]
        st = stats(rs)
        if st is None or st["n"] < MIN_TRADES:
            continue
        half = len(rs) // 2
        st.update({"combo": combo, "h1": avg(rs[:half]), "h2": avg(rs[half:])})
        rows.append(st)
    rows.sort(key=lambda s: s["avg"], reverse=True)

    def line(s):
        e, sl, rr = s["combo"]
        return (f"| {e} | {sl} | {rr:g}R | {s['n']} | {s['win']:.0f}% | {s['avg']:+.2f} | "
                f"{s['pf']:.2f} | {s['dd']:.1f} | {s['h1']:+.2f} | {s['h2']:+.2f} |")

    head = ("| Entry | SL | TP | Trades | Win | Avg R | PF | MaxDD (R) | Avg R 1st half | Avg R 2nd half |\n"
            "|---|---|---|---|---|---|---|---|---|---|")
    out = [f"## Backtest (cost = {SPREAD_ATR:g} ATR per trade, min {MIN_TRADES} trades)", "",
           "### Top 12 by average R per trade", head]
    out += [line(s) for s in rows[:12]]
    base = [s for s in rows if s["combo"] == ("break", "atr15", 2.0)]
    out += ["", "### Current bot (break / atr15 / 2R)", head] + [line(s) for s in base]
    if rows:
        best = rows[0]["combo"]
        out += ["", f"### Best combo {best} by symbol and timeframe",
                "| Symbol | TF | Trades | Win | Avg R |", "|---|---|---|---|---|"]
        by = {}
        for ts, r, sym, tf in res[best]:
            by.setdefault((sym, tf), []).append(r)
        for (sym, tf), rs in sorted(by.items()):
            st = stats(rs)
            out.append(f"| {sym} | {tf}m | {st['n']} | {st['win']:.0f}% | {st['avg']:+.2f} |")
    else:
        out += ["", f"No combination reached {MIN_TRADES} trades."]
    out += ["", "Note: a good result must be positive in BOTH halves; one strong half is usually luck."]
    return "\n".join(out)


def main():
    datasets = {}
    for sym in SYMBOLS:
        for tf in TIMEFRAMES:
            try:
                cs = fetch(sym, tf)
            except Exception as e:  # noqa
                print(f"[{sym} {tf}m] fetch error: {e}")
                continue
            if len(cs) < 100:
                print(f"[{sym} {tf}m] not enough data ({len(cs)} bars)")
                continue
            datasets[(sym, tf)] = {k: [x[i] for x in cs] for i, k in enumerate(["t", "o", "h", "l", "c"])}
    if not datasets:
        print("No data downloaded.")
        sys.exit(1)
    text = report(evaluate(datasets))
    print(text)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
