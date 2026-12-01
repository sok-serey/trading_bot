"""
FLIP BOT - backtest on real MT5 history.

Replays your broker's real past prices bar by bar through the SAME desk code the live bot uses
(ORB, flip zones, grading, risk gate, 1% sizing, breakeven, TP, close at window end).

  python backtest.py                 all symbols in config.json, as much history as MT5 gives
  python backtest.py --days 30       only the last 30 days
  python backtest.py --symbols XAUUSD NAS100

MT5 must be open and logged in. Nothing is traded - this only reads history.
  python backtest.py --strategy orb_retest     test another strategy (flipzone / orb_trend / orb_retest)

Results: logs/backtest/report_<strategy>.html (opens in your browser) and logs/backtest/trades_<strategy>.csv

Limits (be honest with yourself):
  - The news filter is OFF in the backtest (old news dates are not available).
  - Orders fill on 5-minute candles; if SL and TP are both inside one candle, the SL counts.
  - The spread at the moment of entry is charged once per trade (Exness Standard has no commission).
  - Past results do not guarantee future results.
"""
import argparse
import bisect
import csv
import html
import json
import os
import sys
import time
import webbrowser
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if sys.version_info < (3, 9):
    sys.exit(f"Python 3.9 or newer is needed - this is Python {sys.version.split()[0]}. "
             "Install Python 3.12 from python.org (README Step 1), or run setup.bat.")

from bot.desk import STRATEGIES, Desk  # noqa: E402

OUT = os.path.join(HERE, "logs", "backtest")
TF_SEC = {"M1": 60, "M5": 300, "H1": 3600}


# ---------------------------------------------------------------- replay broker
class ReplayBroker:
    """Looks like the live broker to the desk, but serves stored history up to a moving clock."""
    is_sim = True

    def __init__(self, data, specs):
        self.data = data                    # sym -> tf -> list of bar dicts (sorted)
        self.starts = {s: {tf: [b["t"] for b in bars] for tf, bars in d.items()} for s, d in data.items()}
        self.specs = specs
        self.t = 0

    def now(self):
        return self.t

    def _closed_upto(self, sym, tf):
        # bars whose start <= now - tf_len are finished
        return bisect.bisect_right(self.starts[sym][tf], self.t - TF_SEC[tf])

    def rates(self, sym, tf, n):
        i = self._closed_upto(sym, tf)
        return self.data[sym][tf][max(0, i - n):i]

    def last_m1(self, sym, t=None):
        st = self.starts[sym]["M1"]
        i = bisect.bisect_right(st, (self.t if t is None else t) - 60) - 1
        return self.data[sym]["M1"][i] if i >= 0 else None

    def spread_at(self, sym, t):
        b = self.last_m1(sym, t)
        return (b["sp"] * self.specs[sym]["point"]) if b else 0.0

    def tick(self, sym):
        b = self.last_m1(sym)
        if b is None:
            return None
        sp = b["sp"] * self.specs[sym]["point"]
        return {"bid": b["c"], "ask": b["c"] + sp, "t": self.t}

    def info(self, sym):
        return self.specs[sym]

    def account(self):
        return {"is_demo": True, "currency": "USD", "login": 0, "server": "BACKTEST", "name": "Backtest"}


# ---------------------------------------------------------------- load history from MT5
def load_history(cfg, names, days):
    from bot.broker_mt5 import MT5Broker, MT5Error, mt5
    try:
        br = MT5Broker(cfg, {s["name"]: s.get("broker_name", s["name"]) for s in cfg["symbols"] if s["name"] in names})
    except MT5Error as ex:
        print("ERROR:", ex)
        sys.exit(1)
    for m in br.missing:
        print(f"WARNING: {m} not found in MT5 - skipped.")
    off = br.offset
    data, specs = {}, {}

    def conv(arr):
        return [{"t": int(x["time"]) - off, "o": float(x["open"]), "h": float(x["high"]), "l": float(x["low"]),
                 "c": float(x["close"]), "v": int(x["tick_volume"]), "sp": int(x["spread"])} for x in arr]

    for name, bs in br.map.items():
        m1 = mt5.copy_rates_from_pos(bs, mt5.TIMEFRAME_M1, 0, 99000)
        if m1 is None or len(m1) == 0:
            print(f"WARNING: no 1-minute history for {name} - skipped.")
            continue
        m1 = conv(m1)
        first = m1[0]["t"]
        if days:
            first = max(first, m1[-1]["t"] - days * 86400)
            m1 = [b for b in m1 if b["t"] >= first - 3 * 86400]
        frm = datetime.fromtimestamp(first + off, timezone.utc)
        to = datetime.fromtimestamp(m1[-1]["t"] + off + 3600, timezone.utc)
        m5 = mt5.copy_rates_range(bs, mt5.TIMEFRAME_M5, frm - timedelta(days=9), to)
        h1 = mt5.copy_rates_range(bs, mt5.TIMEFRAME_H1, frm - timedelta(days=20), to)
        if m5 is None or h1 is None or not len(m5):
            print(f"WARNING: no 5-minute history for {name} - skipped.")
            continue
        data[name] = {"M1": m1, "M5": conv(m5), "H1": conv(h1)}
        specs[name] = dict(br.info(name), point=mt5.symbol_info(bs).point)
        specs[name]["first"] = first
        print(f"  {name:7s} {len(m1):>6} M1 bars  from {datetime.fromtimestamp(first, timezone.utc):%Y-%m-%d}")
    br.shutdown()
    return data, specs


# ---------------------------------------------------------------- run
def run(cfg, data, specs):
    cfg = json.loads(json.dumps(cfg))
    cfg["symbols"] = [s for s in cfg["symbols"] if s["name"] in data]
    cfg["mode"] = "paper"
    b = ReplayBroker(data, specs)
    start = max(sp["first"] for sp in specs.values())
    start = start - start % 86400 + 86400                     # next midnight UTC: full first day
    end = max(d["M5"][-1]["t"] for d in data.values()) + 300
    b.t = start

    desk = Desk(cfg, b, sim=True)                             # sim=True: paper book, no news/brain/webhook
    os.makedirs(OUT, exist_ok=True)
    desk.trades_csv = os.path.join(OUT, "_desk_trades.csv")
    desk.log_file = os.path.join(OUT, "backtest.log")
    for f in (desk.trades_csv, desk.log_file):
        if os.path.exists(f):
            os.remove(f)

    # remember when each position opened (market fills have no bar time) and every skip reason
    orig_open = desk.paper._open

    def _open(o, t):
        orig_open(o, t if t is not None else b.t)
    desk.paper._open = _open
    skips = Counter()
    orig_say = desk.say

    def say(kind, sym, text):
        if kind == "SKIP" and not desk.warming:
            skips[text.split(" - ", 1)[-1].split(" (")[0]] += 1
        orig_say(kind, sym, text)
    desk.say = say

    desk.warmup()
    total = (end - start) // 300
    n, t0 = 0, time.time()
    while b.t < end:
        b.t += 300
        desk.tick()
        n += 1
        if n % 2000 == 0:
            print(f"\r  replaying... {n * 100 // total:3d}%  ({datetime.fromtimestamp(b.t, timezone.utc):%Y-%m-%d})", end="", flush=True)
    print(f"\r  replaying... 100%  done in {time.time() - t0:.0f}s" + " " * 20)
    return desk, b, start, end, skips


# ---------------------------------------------------------------- stats
def analyse(desk, b, start_bal):
    rows = []
    bal = start_bal
    for tr in sorted(desk.paper.closed, key=lambda x: x["close_t"] or 0):
        info = b.info(tr["sym"])
        vpu = info["tick_value"] / info["tick_size"] if info["tick_size"] else 0
        cost = b.spread_at(tr["sym"], tr["open_t"] or tr["close_t"]) * vpu * tr["lots"]
        risk_money = abs(tr["entry"] - tr["exit"]) * vpu * tr["lots"] / abs(tr["r"]) if tr["r"] else None
        net = tr["pnl"] - cost
        r_net = net / risk_money if risk_money else (tr["r"] - (cost / (start_bal * 0.01)))
        bal += net
        rows.append(dict(tr, cost=round(cost, 2), net=round(net, 2), r_net=round(r_net, 2), bal=round(bal, 2)))
    return rows


def summary(rows, start_bal):
    if not rows:
        return {"n": 0}
    nets = [r["net"] for r in rows]
    wins = [r["net"] for r in rows if r["why"] != "BE" and r["net"] > 0]
    losses = [r["net"] for r in rows if r["why"] != "BE" and r["net"] < 0]
    bes = [r["net"] for r in rows if r["why"] == "BE"]
    losses_pf = losses + [x for x in bes if x < 0]
    peak, mdd, mdd_pct = start_bal, 0.0, 0.0
    for r in rows:
        peak = max(peak, r["bal"])
        dd = peak - r["bal"]
        if dd > mdd:
            mdd, mdd_pct = dd, dd / peak * 100
    streak = worst = 0
    for x in nets:
        streak = streak + 1 if x < 0 else 0
        worst = max(worst, streak)
    return {"n": len(rows), "wins": len(wins), "losses": len(losses), "be": len(nets) - len(wins) - len(losses),
            "wr": len(wins) / len(rows) * 100, "net": sum(nets), "ret": sum(nets) / start_bal * 100,
            "pf": (sum(wins) / -sum(losses_pf)) if losses_pf else float("inf"), "avg_r": sum(r["r_net"] for r in rows) / len(rows),
            "tot_r": sum(r["r_net"] for r in rows), "mdd": mdd, "mdd_pct": mdd_pct, "streak": worst,
            "cost": sum(r["cost"] for r in rows), "end": rows[-1]["bal"]}


# ---------------------------------------------------------------- report
def fmt_money(v):
    return ("-" if v < 0 else "") + "$" + f"{abs(v):,.2f}"


def svg_equity(rows, start_bal, w=1100, h=280):
    pts = [(0, start_bal)] + [(i + 1, r["bal"]) for i, r in enumerate(rows)]
    vals = [p[1] for p in pts]
    lo, hi = min(vals), max(vals)
    if hi == lo:
        hi, lo = hi + 1, lo - 1
    pad = (hi - lo) * 0.1
    lo, hi = lo - pad, hi + pad
    X = lambda i: 50 + i * (w - 70) / max(1, len(pts) - 1)        # noqa: E731
    Y = lambda v: 15 + (hi - v) / (hi - lo) * (h - 40)            # noqa: E731
    line = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, v in pts)
    area = f"{X(0):.1f},{h - 25} " + line + f" {X(len(pts) - 1):.1f},{h - 25}"
    col = "#2ecc8f" if vals[-1] >= start_bal else "#f2647a"
    grid = ""
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        grid += f'<line x1="50" x2="{w - 20}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#1f2532"/>' \
                f'<text x="44" y="{Y(v) + 4:.1f}" text-anchor="end">${v:,.0f}</text>'
    sb = Y(start_bal)
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" preserveAspectRatio="none" style="display:block">'
            f'<defs><linearGradient id="g" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="{col}" stop-opacity=".35"/>'
            f'<stop offset="1" stop-color="{col}" stop-opacity="0"/></linearGradient></defs>{grid}'
            f'<line x1="50" x2="{w - 20}" y1="{sb:.1f}" y2="{sb:.1f}" stroke="#ffffff40" stroke-dasharray="4 4"/>'
            f'<polygon points="{area}" fill="url(#g)"/><polyline points="{line}" fill="none" stroke="{col}" stroke-width="2"/>'
            f'<text x="{w - 20}" y="{h - 8}" text-anchor="end">trade #{len(rows)}</text><text x="50" y="{h - 8}">start</text></svg>')


def report(rows, s, start_bal, start, end, skips, specs, cfg):
    tz = cfg.get("timezone", "America/New_York")
    from zoneinfo import ZoneInfo
    ny = ZoneInfo(tz)
    d0 = datetime.fromtimestamp(start, ny).strftime("%d %b %Y")
    d1 = datetime.fromtimestamp(end, ny).strftime("%d %b %Y")
    by = defaultdict(list)
    for r in rows:
        by[r["sym"]].append(r)
    sym_rows = ""
    for name in specs:
        rs = by.get(name, [])
        st = summary(rs, start_bal) if rs else {"n": 0}
        if not rs:
            sym_rows += f"<tr><td><b>{name}</b></td><td>0</td><td>–</td><td>–</td><td>–</td><td>–</td></tr>"
            continue
        net = sum(r["net"] for r in rs)
        pf = "∞" if st["pf"] == float("inf") else f"{st['pf']:.2f}"
        sym_rows += (f"<tr><td><b>{name}</b></td><td>{st['n']}</td><td>{st['wr']:.0f}%</td>"
                     f"<td class='{'up' if st['tot_r'] >= 0 else 'dn'}'>{st['tot_r']:+.1f}R</td>"
                     f"<td>{pf}</td>"
                     f"<td class='{'up' if net >= 0 else 'dn'}'>{fmt_money(net)}</td></tr>")
    months = defaultdict(float)
    for r in rows:
        months[datetime.fromtimestamp(r["close_t"], ny).strftime("%Y-%m")] += r["net"]
    mrows = "".join(f"<tr><td>{m}</td><td class='{'up' if v >= 0 else 'dn'}'>{fmt_money(v)}</td></tr>" for m, v in sorted(months.items()))
    exits = Counter(r["why"] for r in rows)
    ex_rows = "".join(f"<tr><td>{html.escape(k)}</td><td>{v}</td></tr>" for k, v in exits.most_common())
    sk_rows = "".join(f"<tr><td>{html.escape(k)}</td><td>{v}</td></tr>" for k, v in skips.most_common(10)) or "<tr><td>none</td><td></td></tr>"
    tr_rows = ""
    for r in reversed(rows):
        t = datetime.fromtimestamp(r["open_t"] or r["close_t"], ny).strftime("%Y-%m-%d %H:%M")
        tr_rows += (f"<tr><td>{t}</td><td><b>{r['sym']}</b></td><td class='{'up' if r['side'] == 1 else 'dn'}'>{'LONG' if r['side'] == 1 else 'SHORT'}</td>"
                    f"<td>{r['entry']}</td><td>{r['exit']}</td><td>{r['lots']}</td><td>{html.escape(r['why'])}</td>"
                    f"<td class='{'up' if r['r_net'] >= 0 else 'dn'}'>{r['r_net']:+.2f}R</td>"
                    f"<td class='{'up' if r['net'] >= 0 else 'dn'}'>{fmt_money(r['net'])}</td><td>{fmt_money(r['bal'])}</td></tr>")

    def kpi(k, v, sub="", cls=""):
        return f"<div class='kpi'><div class='k'>{k}</div><div class='v {cls}'>{v}</div><div class='s'>{sub}</div></div>"
    if s["n"]:
        kp = (kpi("Net profit", fmt_money(s["net"]), f"{s['ret']:+.2f}% on {fmt_money(start_bal)}", "up" if s["net"] >= 0 else "dn")
              + kpi("Trades", s["n"], f"{s['wins']}W · {s['losses']}L · {s['be']} BE")
              + kpi("Win rate", f"{s['wr']:.0f}%", "breakeven exits count as not won")
              + kpi("Profit factor", "∞" if s["pf"] == float("inf") else f"{s['pf']:.2f}", "gross win ÷ gross loss  (>1.3 is good)")
              + kpi("Total R", f"{s['tot_r']:+.1f}R", f"avg {s['avg_r']:+.2f}R per trade", "up" if s["tot_r"] >= 0 else "dn")
              + kpi("Max drawdown", f"{s['mdd_pct']:.1f}%", f"{fmt_money(s['mdd'])} · worst streak {s['streak']} losses", "dn"))
    else:
        kp = kpi("Trades", 0, "no trades in this period")
    strat = cfg.get("strategy", "flipzone")
    R = dict(cfg.get("entry", {}))
    if strat != "flipzone":                       # the ORB strategies keep their own TP / BE settings
        oc = cfg.get(strat, {})
        R.update(rr=oc.get("rr", 2.0), be_at_r=oc.get("be_at_r", 0))
    rk = cfg.get("risk", {})
    page = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>FlipBot backtest · {strat} · {d0} – {d1}</title><style>
body{{margin:0;background:#090b10;color:#e7eaf0;font:13px/1.5 "Segoe UI",system-ui,sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:24px}} h1{{font-size:20px;margin:0}} h1 span{{color:#ff5cc8}}
.sub{{color:#7d869a;margin:4px 0 18px}} .note{{background:#f5b9421a;border:1px solid #f5b94255;color:#f4dcaa;padding:10px 14px;border-radius:10px;margin-bottom:16px}}
.kpis{{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:14px}}
.kpi,.panel{{background:linear-gradient(180deg,#151a24,#11151d);border:1px solid #1f2532;border-radius:12px}}
.kpi{{padding:12px 14px}} .kpi .k{{color:#7d869a;font-size:11px}} .kpi .v{{font:650 21px Consolas,monospace;margin-top:3px}} .kpi .s{{color:#7d869a;font-size:11px}}
.panel{{margin-bottom:14px;overflow:hidden}} .panel h2{{margin:0;padding:11px 14px;font-size:12px;letter-spacing:.05em;text-transform:uppercase;color:#b5bccb;border-bottom:1px solid #1f2532}}
svg text{{fill:#5d667a;font:11px Consolas,monospace}} .grid3{{display:grid;grid-template-columns:1.7fr .8fr .6fr 1.4fr;gap:14px}} .grid3 .panel{{min-width:0}}
table{{width:100%;border-collapse:collapse}} td,th{{padding:7px 14px;border-bottom:1px solid #1a2030;text-align:left;white-space:nowrap}}
th{{color:#7d869a;font-weight:600;font-size:11px}} td{{font-family:Consolas,monospace;font-size:12px}}
.up{{color:#2ecc8f}} .dn{{color:#f2647a}} .scroll{{max-height:520px;overflow:auto}}
@media(max-width:900px){{.kpis{{grid-template-columns:repeat(2,1fr)}}.grid3{{grid-template-columns:1fr}}}}
</style></head><body><div class="wrap">
<h1>FlipBot <span>Backtest</span></h1>
<div class="sub">{d0} – {d1} (New York) · real MT5 history · {len(specs)} symbols · start {fmt_money(start_bal)} ·
strategy <b>{strat}</b> · risk {rk.get('risk_pct', 1)}% · TP {R.get('rr', 2)}R · BE {('at ' + str(R.get('be_at_r')) + 'R') if R.get('be_at_r') else 'off'}{(' · min grade ' + cfg.get('filter', {}).get('min_grade', 'B')) if strat == 'flipzone' else ''} ·
spread charged {fmt_money(s.get('cost', 0))}</div>
<div class="note">News filter is OFF in backtests, fills use 5-minute candles, and only ~3 months of data is available.
Treat this as a rough check, not a promise. Confirm on the demo account before risking money.</div>
<div class="kpis">{kp}</div>
<div class="panel"><h2>Equity after each trade</h2><div style="padding:10px 6px">{svg_equity(rows, start_bal)}</div></div>
<div class="grid3">
<div class="panel"><h2>By symbol</h2><table><tr><th>Symbol</th><th>Trades</th><th>Win</th><th>R</th><th>PF</th><th>Net</th></tr>{sym_rows}</table></div>
<div class="panel"><h2>By month</h2><table>{mrows or '<tr><td>–</td></tr>'}</table></div>
<div class="panel"><h2>Exits</h2><table>{ex_rows or '<tr><td>–</td></tr>'}</table></div>
<div class="panel"><h2>Top skip reasons</h2><table>{sk_rows}</table></div>
</div>
<div class="panel"><h2>All trades (newest first)</h2><div class="scroll"><table>
<tr><th>Opened (NY)</th><th>Symbol</th><th>Side</th><th>Entry</th><th>Exit</th><th>Lots</th><th>Exit</th><th>R (net)</th><th>P&amp;L (net)</th><th>Balance</th></tr>
{tr_rows}</table></div></div>
</div></body></html>"""
    path = os.path.join(OUT, f"report_{strat}.html")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return path


def write_csv(rows, cfg):
    from zoneinfo import ZoneInfo
    ny = ZoneInfo(cfg.get("timezone", "America/New_York"))
    path = os.path.join(OUT, f"trades_{cfg.get('strategy', 'flipzone')}.csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["open_NY", "close_NY", "symbol", "side", "entry", "exit", "lots", "exit_reason", "pnl_before_spread", "spread_cost", "pnl_net", "R_net", "balance"])
        for r in rows:
            w.writerow([datetime.fromtimestamp(r["open_t"] or r["close_t"], ny).strftime("%Y-%m-%d %H:%M"),
                        datetime.fromtimestamp(r["close_t"], ny).strftime("%Y-%m-%d %H:%M"), r["sym"],
                        "LONG" if r["side"] == 1 else "SHORT", r["entry"], r["exit"], r["lots"], r["why"],
                        r["pnl"], r["cost"], r["net"], r["r_net"], r["bal"]])
    return path


def main():
    ap = argparse.ArgumentParser(description="Backtest the FlipBot strategy on real MT5 history")
    ap.add_argument("--days", type=int, default=0, help="only the last N days (default: all available)")
    ap.add_argument("--symbols", nargs="*", help="only these symbols (names from config.json)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--no-open", action="store_true", help="do not open the report in the browser")
    ap.add_argument("--strategy", choices=STRATEGIES, help="test this strategy instead of the one in config.json")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if a.strategy:
        cfg["strategy"] = a.strategy
    print(f"Strategy: {cfg.get('strategy', 'flipzone')}")
    names = a.symbols or [s["name"] for s in cfg["symbols"]]
    print("Loading history from MT5 ...")
    data, specs = load_history(cfg, names, a.days)
    if not data:
        print("No data - is MT5 open and logged in?")
        sys.exit(1)
    desk, b, start, end, skips = run(cfg, data, specs)
    start_bal = cfg.get("paper_start_balance", 10000.0)
    rows = analyse(desk, b, start_bal)
    s = summary(rows, start_bal)
    print()
    print("=" * 60)
    if s["n"]:
        print(f"  Trades {s['n']}  ({s['wins']}W / {s['losses']}L / {s['be']} BE)   win rate {s['wr']:.0f}%")
        print(f"  Net {fmt_money(s['net'])}  ({s['ret']:+.2f}%)   total {s['tot_r']:+.1f}R   PF {s['pf']:.2f}")
        print(f"  Max drawdown {s['mdd_pct']:.1f}%   worst losing streak {s['streak']}   spread paid {fmt_money(s['cost'])}")
    else:
        print("  No trades in this period.")
    print("=" * 60)
    p = report(rows, s, start_bal, start, end, skips, specs, cfg)
    c = write_csv(rows, cfg)
    print(f"Report: {p}\nTrades: {c}")
    if not a.no_open:
        webbrowser.open("file:///" + p.replace("\\", "/"))


if __name__ == "__main__":
    main()
