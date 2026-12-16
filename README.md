# HASAN AI — GOLD SMC Telegram Signals

This repository is configured to publish **GOLD-only** strategy alerts.

## Restrictions
- Live bot is hard-locked to `XAUUSD`.
- Signal timeframes are M5 and M15.
- Only BUY/SELL entry alerts with Entry, SL and TP are sent.
- Standalone “HIGH VOLUME after entry” notifications are disabled.
- Backtest is also hard-locked to gold.

## Important market-data note
With `SOURCE=yfinance`, the code maps `XAUUSD` to Yahoo Finance ticker `GC=F`, a COMEX gold-futures proxy, **not the exact XAUUSD spot feed from your broker**. Prices can differ from your MT5 broker.

For OANDA gold candles, set `SOURCE=oanda` and add an `OANDA_TOKEN` repository secret. The OANDA instrument mapping uses `XAU_USD`. Verify this instrument is enabled for your OANDA account.

## GitHub Secrets
In **Settings → Secrets and variables → Actions**, add:
- `TG_TOKEN`: Telegram bot token
- `TG_CHAT_ID`: target group ID (usually starts with `-100`)

For OANDA source only:
- `OANDA_TOKEN`: OANDA API token

## Repository files
Keep these files in the repository:
- `smc_bot.py`
- `backtest.py`
- `requirements.txt`
- `.github/workflows/signals.yml`
- `.github/workflows/backtest.yml`

Run **Actions → GOLD SMC Telegram signals → Run workflow** for a manual test.

The scheduled workflow runs every five minutes Sunday through Friday (UTC), evaluates closed candles, and sends new entry events only.

## Strategy caution
The supplied Python engine is the original SMC CHoCH/trendline-break implementation. It is not a direct implementation of Pine Script V4 EMA50/EMA200 pullback logic. Backtest on gold data and use demo trading before live use.
