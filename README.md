# Flip Bot — Trading Desk

Your own version of the "Grok bot" from the video, for **XAUUSD and forex**, using **your rules**
(15m ORB break + Flipzone v2 "Clean").

```
 SCANNER ─┐                          ┌─ SIZER      (1% risk lots)
 FILTER  ─┤                          ├─ EXECUTOR   (MT5 limit order)
 FLOW    ─┼──►  BRAIN (explains) ◄───┼─ TP / SL    (breakeven 1R, TP 2R)
 RISK    ─┘                          └─ LOGGER     (every reason -> logs/)
```

| Agent | What it does |
|---|---|
| **Scanner** | NY 09:30–09:45 builds the ORB. 09:45–12:00: after the ORB breaks, finds the best flip zone in the break direction (same logic as Flipzone v2 Clean). |
| **Signal Filter** | Scores the setup: H1 trend, VWAP side, delta, day CVD, 1st retest, 3+ touches → grade **A+ / B / C**. Trades B or better (you can change it). |
| **Flow Reader** | Estimates order flow from 1-minute candles (delta + CVD). |
| **Risk Gate** | Blocks the trade if: high-impact news within 30 min, spread too wide, 2 losses today, 3% daily loss, too many open trades, or a **real account while mode = demo**. |
| **Sizer** | Lot size so each trade risks exactly **1%** of the balance. |
| **Executor** | Limit order at the zone edge (market order if price is already in the zone). One trade per symbol per day. |
| **TP / SL** | Stop beyond the zone, target 2R, stop to breakeven at 1R, close at 12:00 NY. |
| **Logger** | `logs/flipbot.log` (everything) and `logs/trades.csv` (every closed trade). |
| **Brain** | Claude writes a short reason for each trade. **It never decides.** Optional. |

---

## Step 1 — Install (one time, Windows)

1. Install **Python 3.11 or newer** from python.org. Tick **"Add Python to PATH"** during install.
2. Unzip this folder, e.g. to `C:\flipbot`.
3. Open **Command Prompt** in that folder and run:
   ```
   pip install -r requirements.txt
   ```

## Step 2 — Test it with the simulation (no MT5, no money)

```
python run.py --sim --speed 5
```
Open **http://127.0.0.1:8765** in your browser. You will see the dashboard moving.
⚠ The simulation uses **random prices**. Wins and losses there mean nothing — it only shows that everything works.
Press **Ctrl + C** to stop.

## Step 3 — Connect MT5 (paper mode first)

1. Open MT5 and log in (use a **DEMO account**).
2. In MT5: **Tools → Options → Expert Advisors → tick "Allow algorithmic trading"**, and press the **Algo Trading** button on the toolbar.
3. In MT5 Market Watch, check your broker's symbol names. If gold is called `XAUUSD.m` or `GOLD`, change `"broker_name"` in `config.json`.
4. Run:
   ```
   python run.py
   ```
   `config.json` starts with `"mode": "paper"`: the bot uses **real MT5 prices** but only **pretends** to trade. No orders are sent.

## Step 4 — Demo trading

When paper results look good for a few weeks, change `config.json`:
```
"mode": "demo"
```
Now it sends real orders **to your demo account**. If it ever sees a **real-money account** in demo mode, it switches trading **OFF** by itself (red banner on the dashboard).

> Real money: `"mode": "live"` **and** `"allow_live": true`. Only after a long demo test. Not financial advice.

## Optional — the Brain (Claude)

Set your key as an environment variable (never put it in a file):
```
setx ANTHROPIC_API_KEY "your-key-here"
```
Close and reopen Command Prompt, then start the bot. Without a key, the bot writes a simple reason itself.

---

## Strategy choice (`"strategy"` in `config.json`)

| Value | What it does | Backtest (Exness, Jul 2025 – Nov 2026) |
|---|---|---|
| `"orb_trend"` (current) | First 5m close outside the 09:30–09:45 range → market entry that way, **only with the H1 EMA50 trend**. Stop = other side of the range, TP 2R, no breakeven, flat at 12:00, no new entry after 11:00. Trades only `orb_trend.symbols` (XAUUSD, US500); the rest are watch-only. | +18R train / +16R test, ~+0.06–0.12R per trade, max drawdown ~15R |
| `"flipzone"` | The original ORB + flip-zone retest strategy. | Lost in every variant tested (about −0.17R per trade) |

The edge is small and not proven. Paper / demo first. Re-check with `backtest.bat` or `python research.py`.

## Settings you will most likely change (`config.json`)

| Setting | Default | Meaning |
|---|---|---|
| `mode` | `paper` | `paper` = pretend, `demo` = real orders on demo, `live` = real money |
| `symbols` | XAUUSD, EURUSD, GBPUSD | Add or remove pairs. `ccy` = which news currencies to watch |
| `entry.rr` | 2.0 | Take profit in R |
| `entry.be_at_r` | 1.0 | Move stop to breakeven at 1R (0 = off) |
| `entry.max_trades_per_day` | 1 | Per symbol |
| `filter.min_grade` | B | `A+`, `B` or `C` (C = take everything) |
| `risk.risk_pct` | 1.0 | % of balance risked per trade |
| `risk.max_losses_per_day` | 2 | Stop for the day after this many losses |
| `risk.news_block_minutes` | 30 | No new trades this close to high-impact news |
| `symbols[].max_spread_frac` | 0.15 | Skip if spread > 15% of the stop distance |
| `flipzone.*` | same as Pine | Same inputs as Flipzone v2 Clean |

**About forex pairs:** on 5-minute flip zones the stop is small, so the spread is often a big part of it.
The Risk Gate will skip many EURUSD/GBPUSD setups because of this — that is on purpose. Gold usually passes.

## Files

```
run.py              start here
config.json         all settings
bot/flipzone.py     flip zone engine (Python copy of Flipzone v2 Clean)
bot/session.py      NY session + ORB
bot/desk.py         the agent pipeline
bot/broker_mt5.py   MT5 connection + orders (magic number 15015)
bot/broker_sim.py   simulated market for testing
bot/paper.py        paper trading
bot/news.py         high-impact news filter (Forex Factory weekly calendar)
bot/brain.py        Claude reasons (optional)
web/dashboard.html  the dashboard
logs/               flipbot.log + trades.csv
```

The bot only touches orders and positions with its own magic number (15015), so your manual trades are safe.
