#!/usr/bin/env python3
"""
SMC CHoCH + Entry + Volume  ->  Telegram signal bot (Python port of the Pine v2 indicator)

Usage:
  export TG_TOKEN="123456:ABC..."        # bot token from @BotFather
  export TG_CHAT_ID="-100xxxxxxxxxx"     # group id (starts with minus)
  python smc_bot.py --test               # sends one test message
  python smc_bot.py --history            # prints recent signals, sends nothing
  python smc_bot.py                      # runs forever, sends new signals
  python smc_bot.py --once               # one pass (for cron / schedulers)

Gold-only configuration:
  TIMEFRAMES=5,15   SOURCE=yfinance|oanda
  OANDA_TOKEN=...  OANDA_ENV=practice|live        (only when SOURCE=oanda)

This bot is intentionally locked to XAUUSD only. With SOURCE=yfinance,
XAUUSD is represented by GC=F (COMEX gold futures), not broker spot gold.
"""
import argparse
import json
import os
import sys
import time
import urllib.request

# ---------------- settings (same defaults as the Pine indicator) ----------------
SWING_LEN = 8          # Swing length
VOL_LEN = 20           # Volume average length
VOL_MULT = 2.0         # High volume = X times average
WATCH_BARS = 10        # Bars to watch volume after entry
LINE_LIFE = 60         # Bars the CHoCH line stays valid
NEED_HIGH_VOL = False  # Entry only if break has high volume
SL_MULT = 1.5          # Stop loss = ATR x
RR = 2.0               # Take profit = R x

# Hard lock: this project sends signals for gold only; SYMBOLS env cannot add FX/indices.
SYMBOLS = ["XAUUSD"]
TIMEFRAMES = [int(x) for x in os.getenv("TIMEFRAMES", "5,15").split(",") if x.strip()]
TIMEFRAMES = [tf for tf in TIMEFRAMES if tf in (5, 15)]
if not TIMEFRAMES:
    TIMEFRAMES = [5, 15]
SOURCE = os.getenv("SOURCE", "yfinance").lower()
if SOURCE not in ("yfinance", "oanda"):
    raise ValueError("SOURCE must be yfinance or oanda")
POLL_SECONDS = 30
STATE_FILE = os.getenv("STATE_FILE", "bot_state.json")

TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")

YF_MAP = {"XAUUSD": "GC=F", "XAGUSD": "SI=F", "US30": "YM=F", "NAS100": "NQ=F"}


# ---------------- helpers ----------------
def decimals(sym):
    if "JPY" in sym:
        return 3
    if sym.startswith(("XAU", "XAG")) or sym in YF_MAP:
        return 2
    return 5


def fmt(price, sym):
    return f"{price:.{decimals(sym)}f}"


def atr_series(h, l, c, n=14):
    tr = []
    for i in range(len(c)):
        if i == 0:
            tr.append(h[i] - l[i])
        else:
            tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
    out = [None] * len(c)
    if len(c) >= n:
        v = sum(tr[:n]) / n
        out[n - 1] = v
        for i in range(n, len(c)):
            v = (v * (n - 1) + tr[i]) / n
            out[i] = v
    return out


def sma_series(x, n):
    out = [None] * len(x)
    s = 0.0
    for i, v in enumerate(x):
        s += v
        if i >= n:
            s -= x[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


# ---------------- engine: port of the Pine logic ----------------
def run_engine(candles):
    """candles: list of (ts, open, high, low, close, volume), oldest first, closed bars only.
    Returns a list of event dicts."""
    n = len(candles)
    t = [x[0] for x in candles]
    h = [x[2] for x in candles]
    l = [x[3] for x in candles]
    c = [x[4] for x in candles]
    v = [x[5] for x in candles]
    atr = atr_series(h, l, c, 14)
    avg_vol = sma_series(v, VOL_LEN)
    has_volume = any(x > 0 for x in v)

    swH = swL = None
    swHBar = swLBar = None
    hBroken = lBroken = True
    trend = 0
    p1x = p1y = p2x = p2y = None
    lineStart = None
    lineBroken = False
    watchUntil = None
    breakDir = 0
    events = []
    L = SWING_LEN

    for i in range(n):
        # swings (pivot confirmed L bars later)
        if i >= 2 * L:
            ci = i - L
            left = h[i - 2 * L:ci]
            right = h[ci + 1:i + 1]
            if h[ci] > max(right) and h[ci] >= max(left):
                swH, swHBar, hBroken = h[ci], ci, False
            left = l[i - 2 * L:ci]
            right = l[ci + 1:i + 1]
            if l[ci] < min(right) and l[ci] <= min(left):
                swL, swLBar, lBroken = l[ci], ci, False

        # CHoCH detection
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

        # trendline through the last two CHoCH levels
        slope = None
        if p1x is not None and p2x != p1x:
            slope = (p2y - p1y) / (p2x - p1x)
        lineActive = (slope is not None and not lineBroken and lineStart is not None
                      and i > lineStart and i <= lineStart + LINE_LIFE)
        lineY = lineYPrev = None
        if lineActive:
            lineY = p2y + slope * (i - p2x)
            lineYPrev = p2y + slope * (i - 1 - p2x)

        highVol = bool(has_volume and avg_vol[i] is not None and v[i] > avg_vol[i] * VOL_MULT)
        brokeUp = lineActive and c[i] > lineY and c[i - 1] <= lineYPrev
        brokeDn = lineActive and c[i] < lineY and c[i - 1] >= lineYPrev

        if brokeUp or brokeDn:
            isLong = brokeUp
            if (not NEED_HIGH_VOL or highVol) and atr[i] is not None:
                lineBroken = True
                breakDir = 1 if isLong else -1
                watchUntil = i + WATCH_BARS
                entry = c[i]
                risk = atr[i] * SL_MULT
                events.append({
                    "i": i, "t": t[i], "kind": "entry",
                    "side": "BUY" if isLong else "SELL",
                    "entry": entry,
                    "sl": entry - risk if isLong else entry + risk,
                    "tp": entry + risk * RR if isLong else entry - risk * RR,
                    "vol": v[i], "high_vol": highVol, "has_volume": has_volume,
                })
    return events


# ---------------- messages ----------------
def vol_text(vol, has_volume):
    return f"{vol:,.0f}" if has_volume else "n/a"


def message(ev, sym, tf):
    # Only confirmed strategy entry events are sent to the group.
    icon = "🟢" if ev["side"] == "BUY" else "🔴"
    source_note = "GC=F gold-futures proxy" if SOURCE == "yfinance" else "OANDA XAU_USD"
    txt = (f"{icon} GOLD [{tf}m] {ev['side']}\\n"
           f"Entry: {fmt(ev['entry'], sym)}\\n"
           f"SL: {fmt(ev['sl'], sym)} | TP: {fmt(ev['tp'], sym)}\\n"
           f"Data: {source_note}")
    if ev["has_volume"]:
        txt += f"\\nVolume: {vol_text(ev['vol'], True)}" + (" 🔥 HIGH" if ev["high_vol"] else "")
    return txt


# ---------------- telegram ----------------
def tg_send(text):
    if not TG_TOKEN or not TG_CHAT_ID:
        print("Set TG_TOKEN and TG_CHAT_ID first.")
        return False
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    body = json.dumps({"chat_id": TG_CHAT_ID, "text": text}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except Exception as e:  # noqa
        print("Telegram error:", e)
        return False


# ---------------- data sources ----------------
def fetch_yfinance(sym, tf):
    import yfinance as yf
    ticker = YF_MAP.get(sym, sym + "=X")
    period = "5d" if tf <= 5 else "10d"
    df = yf.Ticker(ticker).history(period=period, interval=f"{tf}m")
    now = time.time()
    out = []
    for idx, row in df.iterrows():
        ts = int(idx.timestamp())
        if ts + tf * 60 <= now:  # keep closed bars only
            out.append((ts, float(row["Open"]), float(row["High"]), float(row["Low"]),
                        float(row["Close"]), float(row.get("Volume", 0) or 0)))
    return out[-600:]


def fetch_oanda(sym, tf):
    token = os.getenv("OANDA_TOKEN", "")
    host = "api-fxtrade.oanda.com" if os.getenv("OANDA_ENV", "practice") == "live" else "api-fxpractice.oanda.com"
    inst = sym[:3] + "_" + sym[3:]
    url = f"https://{host}/v3/instruments/{inst}/candles?granularity=M{tf}&count=600&price=M"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read())
    out = []
    for cd in data["candles"]:
        if not cd.get("complete"):
            continue
        m = cd["mid"]
        ts = int(time.mktime(time.strptime(cd["time"][:19], "%Y-%m-%dT%H:%M:%S"))) - time.timezone
        out.append((ts, float(m["o"]), float(m["h"]), float(m["l"]), float(m["c"]), float(cd["volume"])))
    return out


def fetch(sym, tf):
    return fetch_oanda(sym, tf) if SOURCE == "oanda" else fetch_yfinance(sym, tf)


# ---------------- state ----------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, "w") as f:
        json.dump(st, f)


# ---------------- main ----------------
def cycle(state, send=True):
    for sym in SYMBOLS:
        for tf in TIMEFRAMES:
            key = f"{sym}|{tf}"
            try:
                candles = fetch(sym, tf)
            except Exception as e:  # noqa
                print(f"[{key}] fetch error: {e}")
                continue
            if len(candles) < 3 * SWING_LEN:
                print(f"[{key}] not enough data ({len(candles)} bars)")
                continue
            events = run_engine(candles)
            last_ts = candles[-1][0]
            if key not in state:           # first run: remember position, don't flood the group
                state[key] = last_ts
                continue
            for ev in events:
                if ev.get("kind") != "entry":
                    continue
                if ev["t"] > state[key]:
                    txt = message(ev, sym, tf)
                    print(txt.replace("\n", " | "))
                    if send:
                        tg_send(txt)
            state[key] = last_ts
    save_state(state)


def history():
    for sym in SYMBOLS:
        for tf in TIMEFRAMES:
            try:
                candles = fetch(sym, tf)
            except Exception as e:  # noqa
                print(f"[{sym}|{tf}] fetch error: {e}")
                continue
            evs = run_engine(candles)
            print(f"== {sym} {tf}m: {len(candles)} bars, {len(evs)} events ==")
            for ev in [x for x in evs if x.get("kind") == "entry"][-5:]:
                when = time.strftime("%Y-%m-%d %H:%M", time.gmtime(ev["t"]))
                print(when, "UTC |", message(ev, sym, tf).replace("\n", " | "))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="send a test message")
    ap.add_argument("--history", action="store_true", help="print recent signals, send nothing")
    ap.add_argument("--once", action="store_true", help="single pass then exit")
    a = ap.parse_args()

    if a.test:
        ok = tg_send("✅ SMC bot connected. Test message.")
        print("sent" if ok else "failed")
        return
    if a.history:
        history()
        return

    state = load_state()
    if a.once:
        cycle(state)
        return
    print(f"Running GOLD only (XAUUSD), timeframes={TIMEFRAMES}, source={SOURCE}. Ctrl+C to stop.")
    while True:
        cycle(state)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
