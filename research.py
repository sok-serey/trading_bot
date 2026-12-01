"""
Strategy research on ~16 months of real MT5 5-minute history, with an honest train / test split.

  TRAIN  = everything before --split (ideas are chosen ONLY on this part)
  TEST   = from --split to the end    (never used for choosing - the honest check)

Part 1: the live flip-zone desk with different exit / filter settings (same code as the bot).
Part 2: a simple "in and out quick" ORB breakout family.
Part 3: the ORB retest family (strategy "orb_retest").

  python research.py                 (MT5 must be open; history is cached in logs/backtest/cache.pkl)
Results: logs/backtest/research.json and printed tables.
All results are in R (1R = the amount risked on a trade) after spread.
"""
import json
import os
import pickle
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from multiprocessing import Pool
if sys.version_info < (3, 9):
    sys.exit(f"Python 3.9 or newer is needed - this is Python {sys.version.split()[0]}. "
             "Install Python 3.12 from python.org (README Step 1), or run setup.bat.")
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

OUT = os.path.join(HERE, "logs", "backtest")
CACHE = os.path.join(OUT, "cache.pkl")
NY = ZoneInfo("America/New_York")
SPLIT = datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp()


# ------------------------------------------------------------------ data
def load(cfg, refresh=False):
    if os.path.exists(CACHE) and not refresh and time.time() - os.path.getmtime(CACHE) < 3 * 86400:
        with open(CACHE, "rb") as fh:
            return pickle.load(fh)
    from bot.broker_mt5 import MT5Broker, mt5
    br = MT5Broker(cfg, {s["name"]: s.get("broker_name", s["name"]) for s in cfg["symbols"]})
    off = br.offset

    def conv(arr):
        return [{"t": int(x["time"]) - off, "o": float(x["open"]), "h": float(x["high"]), "l": float(x["low"]),
                 "c": float(x["close"]), "v": int(x["tick_volume"]), "sp": int(x["spread"])} for x in arr]
    data, specs = {}, {}
    for name, bs in br.map.items():
        m5 = conv(mt5.copy_rates_from_pos(bs, mt5.TIMEFRAME_M5, 0, 99000))
        h1 = conv(mt5.copy_rates_from_pos(bs, mt5.TIMEFRAME_H1, 0, 12000))
        h1 = [b for b in h1 if b["t"] >= m5[0]["t"] - 40 * 86400]
        # the flow reader needs 1-minute bars; only ~3 months exist, so 5-minute bars stand in for them
        data[name] = {"M1": m5, "M5": m5, "H1": h1}
        specs[name] = dict(br.info(name), point=mt5.symbol_info(bs).point, first=m5[0]["t"] + 7 * 86400)
        print(f"  {name:7s} M5 {len(m5)} bars from {datetime.fromtimestamp(m5[0]['t'], timezone.utc):%Y-%m-%d}")
    br.shutdown()
    os.makedirs(OUT, exist_ok=True)
    with open(CACHE, "wb") as fh:
        pickle.dump((data, specs), fh)
    return data, specs


# ------------------------------------------------------------------ stats
def stats(rs):
    """rs = list of R results (after spread)."""
    n = len(rs)
    if not n:
        return {"n": 0, "R": 0.0, "avg": 0.0, "wr": 0.0, "pf": 0.0, "dd": 0.0}
    wins = sum(x for x in rs if x > 0)
    loss = -sum(x for x in rs if x < 0)
    eq = peak = dd = 0.0
    for x in rs:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"n": n, "R": round(sum(rs), 1), "avg": round(sum(rs) / n, 3), "wr": round(sum(1 for x in rs if x > 0) / n * 100),
            "pf": round(wins / loss, 2) if loss else 99.0, "dd": round(dd, 1)}


def split_stats(trades):
    """trades = list of (t, sym, R). Returns train/test stats overall and by symbol."""
    out = {"train": stats([r for t, s, r in trades if t < SPLIT]), "test": stats([r for t, s, r in trades if t >= SPLIT]), "sym": {}}
    for sym in sorted({s for _, s, _ in trades}):
        out["sym"][sym] = {"train": stats([r for t, s, r in trades if s == sym and t < SPLIT]),
                           "test": stats([r for t, s, r in trades if s == sym and t >= SPLIT])}
    return out


# ------------------------------------------------------------------ part 1: the desk with variants
def run_desk(args):
    name, patch = args
    import backtest
    from bot.desk import Desk
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    data, specs = load(cfg)
    for k, v in patch.items():
        if isinstance(v, dict):
            cfg.setdefault(k, {}).update(v)
        else:
            cfg[k] = v
    if "only" in patch:
        cfg["symbols"] = [s for s in cfg["symbols"] if s["name"] in patch["only"]]
    cfg["mode"] = "paper"
    data = {k: v for k, v in data.items() if k in {s["name"] for s in cfg["symbols"]}}
    b = backtest.ReplayBroker(data, specs)
    start = max(specs[s]["first"] for s in data)
    start = start - start % 86400 + 86400
    end = max(d["M5"][-1]["t"] for d in data.values()) + 300
    b.t = start
    import tempfile
    desk = Desk(cfg, b, sim=True)
    tmp = tempfile.mkdtemp()
    desk.trades_csv, desk.log_file = os.path.join(tmp, "t.csv"), os.path.join(tmp, "l.log")
    orig_open, orig_exit = desk.paper._open, desk.paper._exit
    desk.paper._open = lambda o, t: orig_open(o, t if t is not None else b.t)

    def _exit(sym, price, why, t):
        risk = desk.paper.positions[sym]["risk"]
        ev = orig_exit(sym, price, why, t)
        ev[2]["risk"] = risk
        return ev
    desk.paper._exit = _exit
    desk.warmup()
    while b.t < end:
        b.t += 300
        desk.tick()
        desk.paper.balance = 10000.0            # fixed risk per trade: results in R, no compounding
    trades = []
    for tr in desk.paper.closed:
        risk = tr.get("risk") or 0
        sp = b.spread_at(tr["sym"], tr["open_t"] or tr["close_t"])
        r_net = tr["r"] - (sp / risk if risk else 0)
        trades.append((tr["close_t"], tr["sym"], r_net))
    return name, split_stats(trades)


DESK_VARIANTS = {
    "base (2R, BE 1R)":        {},
    "quick 1R, no BE":         {"entry": {"rr": 1.0, "be_at_r": 0}},
    "1.5R, no BE":             {"entry": {"rr": 1.5, "be_at_r": 0}},
    "2R, no BE":               {"entry": {"rr": 2.0, "be_at_r": 0}},
    "A+ only":                 {"filter": {"min_grade": "A+"}},
    "window to 11:00":         {"trade_window": ["09:45", "11:00"]},
    "no grade filter":         {"filter": {"min_grade": "C"}},
    "wider stop 0.3 ATR":      {"entry": {"sl_buffer_atr": 0.3}},
}


# ------------------------------------------------------------------ part 2: quick ORB breakout family
def orb_trades(data, specs, sl_mode, rr, trend, last_entry="11:00", exit_at="12:00"):
    """Enter at the open of the bar after the first 5m close outside the 09:30-09:45 range.
    SL = other side of the range ('far') or the middle ('mid'). TP = rr x risk (0 = no TP, exit on time).
    trend: only trade in the direction of the H1 EMA50. One trade per symbol per day."""
    from bot.indicators import ema
    le = tuple(map(int, last_entry.split(":")))
    ex = tuple(map(int, exit_at.split(":")))
    out = []
    for sym, d in data.items():
        m5, h1 = d["M5"], d["H1"]
        pt = specs[sym]["point"]
        h1c, hi = [], 0
        days = defaultdict(list)
        for b in m5:
            days[datetime.fromtimestamp(b["t"], NY).date()].append(b)
        for day, bars in days.items():
            if bars[0]["t"] < specs[sym]["first"]:
                continue
            orb = [b for b in bars if (lambda x: (x.hour, x.minute))(datetime.fromtimestamp(b["t"], NY)) in ((9, 30), (9, 35), (9, 40))]
            if len(orb) < 3:
                continue
            oh, ol = max(b["h"] for b in orb), min(b["l"] for b in orb)
            after = [b for b in bars if b["t"] > orb[-1]["t"]]
            pos = None
            for i, b in enumerate(after):
                lt = datetime.fromtimestamp(b["t"], NY)
                hm = (lt.hour, lt.minute)
                if pos is None:
                    if hm >= le or i + 1 >= len(after):
                        break
                    side = 1 if b["c"] > oh else -1 if b["c"] < ol else 0
                    if not side:
                        continue
                    if trend:
                        while hi < len(h1) and h1[hi]["t"] + 3600 <= b["t"] + 300:
                            h1c.append(h1[hi]["c"])
                            hi += 1
                        e50 = ema(h1c[-120:], 50) if len(h1c) >= 50 else None
                        if e50 is None or (b["c"] > e50) != (side == 1):
                            break                      # first break is against the trend -> no trade today
                    nb = after[i + 1]
                    entry = nb["o"]
                    sl = (ol if side == 1 else oh) if sl_mode == "far" else (oh + ol) / 2
                    risk = (entry - sl) * side
                    if risk <= 0:
                        break
                    tp = entry + side * rr * risk if rr else None
                    pos = {"side": side, "entry": entry, "sl": sl, "tp": tp, "risk": risk, "sp": nb["sp"] * pt, "t": nb["t"], "j": i + 1}
                    continue
                if i < pos["j"]:
                    continue
                s = pos["side"]
                res = None
                if (b["l"] <= pos["sl"]) if s == 1 else (b["h"] >= pos["sl"]):
                    res = -1.0
                elif pos["tp"] is not None and ((b["h"] >= pos["tp"]) if s == 1 else (b["l"] <= pos["tp"])):
                    res = rr
                elif hm >= ex or i == len(after) - 1:
                    res = (b["c"] - pos["entry"]) * s / pos["risk"]
                if res is not None:
                    out.append((b["t"], sym, res - pos["sp"] / pos["risk"]))
                    break
    return out


def retest_trades(data, specs, sl_mode, rr, pull=0.1, trend=True, last_entry="11:00", exit_at="12:00"):
    """orb_retest: same trigger as the ORB family (first 5m close outside 09:30-09:45, with the H1 EMA50),
    then a LIMIT order back at the range edge (pull x range inside). SL = other side ('far') or middle ('mid').
    The order expires at last_entry; flat at exit_at. If the fill candle also reaches the SL, the SL counts."""
    from bot.indicators import ema
    le = tuple(map(int, last_entry.split(":")))
    ex = tuple(map(int, exit_at.split(":")))
    out = []
    for sym, d in data.items():
        m5, h1 = d["M5"], d["H1"]
        pt = specs[sym]["point"]
        h1c, hi = [], 0
        days = defaultdict(list)
        for b in m5:
            days[datetime.fromtimestamp(b["t"], NY).date()].append(b)
        for day, bars in days.items():
            if bars[0]["t"] < specs[sym]["first"]:
                continue
            orb = [b for b in bars if (lambda x: (x.hour, x.minute))(datetime.fromtimestamp(b["t"], NY)) in ((9, 30), (9, 35), (9, 40))]
            if len(orb) < 3:
                continue
            oh, ol = max(b["h"] for b in orb), min(b["l"] for b in orb)
            if oh <= ol:
                continue
            after = [b for b in bars if b["t"] > orb[-1]["t"]]
            order = pos = None
            for i, b in enumerate(after):
                lt = datetime.fromtimestamp(b["t"], NY)
                hm = (lt.hour, lt.minute)
                if order is None and pos is None:
                    if hm >= le:
                        break
                    side = 1 if b["c"] > oh else -1 if b["c"] < ol else 0
                    if not side:
                        continue
                    if trend:
                        while hi < len(h1) and h1[hi]["t"] + 3600 <= b["t"] + 300:
                            h1c.append(h1[hi]["c"])
                            hi += 1
                        e50 = ema(h1c[-120:], 50) if len(h1c) >= 50 else None
                        if e50 is None or (b["c"] > e50) != (side == 1):
                            break                      # first break is against the trend -> no trade today
                    entry = (oh if side == 1 else ol) - side * pull * (oh - ol)
                    sl = (ol if side == 1 else oh) if sl_mode == "far" else (oh + ol) / 2
                    risk = (entry - sl) * side
                    order = {"side": side, "entry": entry, "sl": sl, "risk": risk, "tp": entry + side * rr * risk}
                    continue
                if order is not None:
                    s = order["side"]
                    if hm >= le:
                        break                          # not filled in time -> cancelled
                    if (b["l"] <= order["entry"]) if s == 1 else (b["h"] >= order["entry"]):
                        pos, order = dict(order, sp=b["sp"] * pt), None
                        if (b["l"] <= pos["sl"]) if s == 1 else (b["h"] >= pos["sl"]):
                            out.append((b["t"], sym, -1.0 - pos["sp"] / pos["risk"]))
                            break
                    continue
                s = pos["side"]
                res = None
                if (b["l"] <= pos["sl"]) if s == 1 else (b["h"] >= pos["sl"]):
                    res = -1.0
                elif (b["h"] >= pos["tp"]) if s == 1 else (b["l"] <= pos["tp"]):
                    res = rr
                elif hm >= ex or i == len(after) - 1:
                    res = (b["c"] - pos["entry"]) * s / pos["risk"]
                if res is not None:
                    out.append((b["t"], sym, res - pos["sp"] / pos["risk"]))
                    break
    return out


def main():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    print("Loading history ...")
    data, specs = load(cfg, refresh="--refresh" in sys.argv)
    res = {"split": datetime.fromtimestamp(SPLIT, timezone.utc).strftime("%Y-%m-%d"), "desk": {}, "orb": {}}

    print("\nPart 2: ORB breakout family ...")
    for sl_mode in ("far", "mid"):
        for rr in (1.0, 1.5, 2.0, 0):
            for trend in (False, True):
                k = f"ORB sl={sl_mode} tp={'time' if not rr else str(rr) + 'R'}{' +trend' if trend else ''}"
                res["orb"][k] = split_stats(orb_trades(data, specs, sl_mode, rr, trend))
                tr = res["orb"][k]["train"]
                print(f"  {k:34s} TRAIN n={tr['n']:4d} R={tr['R']:+7.1f} avg={tr['avg']:+.3f} PF={tr['pf']:.2f}")

    print("\nPart 3: ORB retest family (limit back at the range edge, +H1 trend) ...")
    res["retest"] = {}
    for sl_mode in ("far", "mid"):
        for rr in (1.5, 2.0, 3.0):
            for pull in (0.0, 0.1):
                k = f"retest sl={sl_mode} tp={rr}R pull={pull}"
                st = res["retest"][k] = split_stats(retest_trades(data, specs, sl_mode, rr, pull))
                tr = st["train"]
                print(f"  {k:34s} TRAIN n={tr['n']:4d} R={tr['R']:+7.1f} avg={tr['avg']:+.3f} PF={tr['pf']:.2f}   "
                      + " ".join(f"{sy}:{v['train']['R']:+.0f}" for sy, v in st["sym"].items()))

    print("\nPart 1: flip-zone desk variants (a few minutes) ...")
    t0 = time.time()
    with Pool(min(len(DESK_VARIANTS), max(1, os.cpu_count() - 2))) as p:
        for name, st in p.imap_unordered(run_desk, list(DESK_VARIANTS.items())):
            res["desk"][name] = st
            tr = st["train"]
            print(f"  {name:22s} TRAIN n={tr['n']:4d} R={tr['R']:+7.1f} avg={tr['avg']:+.3f} PF={tr['pf']:.2f}   ({time.time() - t0:.0f}s)")
    with open(os.path.join(OUT, "research.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, indent=1)
    print("\nSaved logs/backtest/research.json")


if __name__ == "__main__":
    main()
