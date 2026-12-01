"""
The trading desk: runs every symbol through the agent pipeline.

  SCANNER -> FILTER (+ FLOW READER) -> RISK GATE -> SIZER -> EXECUTOR -> TP/SL -> LOGGER
                                 BRAIN (Claude) explains, never decides.

Each agent gets a status for the dashboard:  ok | wait | block | active | off
"""
import csv
import json
import math
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .brain import Brain
from .flipzone import FlipZoneEngine
from .indicators import day_vwap, ema, flow
from .news import News
from .paper import PaperBook
from .session import Session

STRATEGIES = ("flipzone", "orb_trend", "orb_retest")
AGENTS = ["scanner", "filter", "flow", "risk", "sizer", "executor", "tpsl", "logger"]
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


def _ag(st, txt):
    return {"st": st, "txt": txt}


class Sym:
    def __init__(self, scfg, cfg):
        self.name = scfg["name"]
        self.ccy = scfg.get("ccy", ["USD"])
        self.max_spread_frac = scfg.get("max_spread_frac", 0.15)
        self.max_lot = scfg.get("max_lot")          # per-symbol lot cap (overrides risk.max_lot)
        self.engine = FlipZoneEngine(cfg.get("flipzone"), bar_sec=300)
        self.session = Session(cfg.get("timezone", "America/New_York"),
                               tuple(cfg.get("orb_session", ["09:30", "09:45"])),
                               tuple(cfg.get("trade_window", ["09:45", "12:00"])))
        self.last_t = 0
        self.agents = {a: _ag("wait", "starting") for a in AGENTS}
        self.signal = None
        self.armed_zone = None
        self.grade = "-"
        self.score = None
        self.score_items = []
        self.flow = {}
        self.day_open = None
        self.day_key = None
        self.bid = None
        self.ask = None
        self.trades_today = 0
        self.order_ticket = None
        self.checks = []             # [name, value, limit, ok] for the dashboard rules panel
        self.records = {}            # ticket -> {entry, sl, risk, be}


class Desk:
    def __init__(self, cfg, broker, sim=False):
        self.cfg = cfg
        self.b = broker
        self.sim = sim
        self.mode = "paper" if sim else cfg.get("mode", "paper")
        self.tz = ZoneInfo(cfg.get("timezone", "America/New_York"))
        self.syms = {s["name"]: Sym(s, cfg) for s in cfg["symbols"]}
        self.e = cfg.get("entry", {})
        self.strategy = cfg.get("strategy", "flipzone")      # "flipzone", "orb_trend" or "orb_retest"
        if self.strategy not in STRATEGIES:
            raise ValueError(f"config.json: unknown strategy '{self.strategy}' - use one of {', '.join(STRATEGIES)}")
        self.oc = cfg.get(self.strategy, {}) if self.strategy != "flipzone" else {}
        self.f = cfg.get("filter", {})
        self.r = cfg.get("risk", {})
        self.paper = PaperBook(cfg.get("paper_start_balance", 10000.0)) if self.mode == "paper" else None
        self.news = News(self.r.get("news_block_minutes", 30), offline=sim)
        bc = cfg.get("brain", {})
        self.brain = Brain(bc.get("enabled", True), bc.get("model", "claude-haiku-5-5"), offline=sim)
        self.log = deque(maxlen=250)
        self.signals = deque(maxlen=40)
        self.stats = {"scanned": 0, "signals": 0, "taken": 0}
        self.lock = threading.Lock()
        self.warming = True
        self.start_balance = None
        self.acct = {}
        self.trading_off = None      # reason text if the safety check blocks all trading
        self._prev_pos = {}
        self.equity_hist = deque(maxlen=1500)
        self.start_day = None
        os.makedirs(LOG_DIR, exist_ok=True)
        self.trades_csv = os.path.join(LOG_DIR, "trades.csv")
        self.log_file = os.path.join(LOG_DIR, "flipbot.log")

    # ------------------------------------------------------------------ utils
    def now(self):
        return self.b.now()

    def ny(self, ts=None):
        return datetime.fromtimestamp(ts if ts is not None else self.now(), self.tz)

    def day_start_ts(self):
        d = self.ny()
        return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def say(self, kind, sym, text):
        line = {"t": self.ny().strftime("%m-%d %H:%M"), "k": kind, "s": sym, "x": text}
        with self.lock:
            self.log.append(line)
        if not self.warming:
            try:
                with open(self.log_file, "a", encoding="utf-8") as fh:
                    fh.write(f"{line['t']} [{kind}] {sym} {text}\n")
            except OSError:
                pass

    def rr(self):
        return self.oc.get("rr", 2.0) if self.strategy != "flipzone" else self.e.get("rr", 2.0)

    def be_r(self):
        return self.oc.get("be_at_r", 0.0) if self.strategy != "flipzone" else self.e.get("be_at_r", 1.0)

    def _vpu(self, info):
        """Money per 1.0 price move for 1 lot."""
        return info["tick_value"] / info["tick_size"] if info["tick_size"] else 0.0

    def _fmt(self, sym, px):
        if px is None:
            return "-"
        d = self.b.info(sym)["digits"]
        return f"{px:.{d}f}"

    # ------------------------------------------------------------------ account / safety
    def refresh_account(self):
        a = self.b.account()
        if self.paper is not None:
            prices = {n: s.bid for n, s in self.syms.items() if s.bid is not None}
            a["balance"] = self.paper.balance
            a["equity"] = self.paper.equity(prices)
        if self.start_balance is None:
            self.start_balance = a["balance"]
        self.acct = a
        # safety: demo mode must be on a demo account; live needs allow_live
        if self.mode == "demo" and not a.get("is_demo"):
            self.trading_off = "REAL account detected but mode = demo -> trading OFF"
        elif self.mode == "live" and not self.cfg.get("allow_live", False):
            self.trading_off = "mode = live but allow_live = false -> trading OFF"
        else:
            self.trading_off = None

    def today_results(self):
        ds = self.day_start_ts()
        if self.paper is not None:
            tr = [t for t in self.paper.closed if (t["close_t"] or 0) >= ds]
            return [t["pnl"] for t in tr]
        try:
            return [d["profit"] for d in self.b.closed_since(ds)]
        except Exception:
            return []

    # ------------------------------------------------------------------ main loop pieces
    def warmup(self):
        for s in self.syms.values():
            bars = self.b.rates(s.name, "M5", 1500)
            for bar in bars:
                self._process_bar(s, bar)
            if bars:
                s.last_t = bars[-1]["t"]
        self.warming = False
        self.say("SYS", "", f"started · mode {self.mode.upper()} · {len(self.syms)} symbols · brain {self.brain.status}")

    def tick(self):
        self.refresh_account()
        for s in self.syms.values():
            tk = self.b.tick(s.name)
            if tk:
                s.bid, s.ask = tk["bid"], tk["ask"]
            new = [x for x in self.b.rates(s.name, "M5", 60) if x["t"] > s.last_t]
            for bar in new:
                self._process_bar(s, bar)
                s.last_t = bar["t"]
            if self.paper is None:
                self._manage_mt5(s)
        self.refresh_account()
        t = int(self.now())
        eq = self.acct.get("equity") or self.acct.get("balance")
        if eq is not None and (not self.equity_hist or t - self.equity_hist[-1][0] >= 900):
            self.equity_hist.append((t, round(eq, 2)))
        if self.start_day is None:
            self.start_day = self.ny().date()

    def _process_bar(self, s, bar):
        eng, ses = s.engine, s.session
        eng.add(bar)
        ses.update(bar, eng.abs_i())
        dk = ses.day
        if dk != s.day_key:
            s.day_key, s.day_open, s.trades_today = dk, bar["o"], 0
        want = ses.break_dir if ses.live() else 0
        zone = eng.pick(want, ses.orb_start_i, ses.live())
        if self.warming:
            return
        self.stats["scanned"] += 1
        # paper fills / exits on this closed bar
        if self.paper is not None:
            for ev in self.paper.on_bar(s.name, bar, self.be_r()):
                self._on_event(s, ev, bar)
        # end of the trading window: cancel / flatten
        if ses.window_ended:
            self._window_end(s, bar)
        self._pipeline(s, bar, zone)

    def _on_event(self, s, ev, bar):
        kind = ev[0]
        if kind == "fill":
            s.trades_today += 1
            self.stats["taken"] += 1
            for sg in self.signals:
                if sg["sym"] == s.name and sg["status"] == "working":
                    sg["status"] = "open"
                    break
            self.say("FILL", s.name, ev[1])
        elif kind == "be":
            self.say("TPSL", s.name, ev[1])
        elif kind == "exit":
            tr = ev[2]
            self.say("WIN" if tr["pnl"] > 0 else "LOSS" if tr["pnl"] < 0 else "EXIT", s.name, ev[1])
            self._record_trade(s, tr)

    def _record_trade(self, s, tr):
        new = not os.path.exists(self.trades_csv)
        try:
            with open(self.trades_csv, "a", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                if new:
                    w.writerow(["close_time_NY", "symbol", "side", "entry", "exit", "lots", "pnl", "R", "exit_reason", "mode"])
                w.writerow([self.ny(tr.get("close_t")).strftime("%Y-%m-%d %H:%M"), s.name,
                            "LONG" if tr["side"] == 1 else "SHORT", tr["entry"], tr["exit"], tr["lots"],
                            tr["pnl"], tr["r"], tr["why"], self.mode])
        except OSError:
            pass
        for sg in self.signals:
            if sg["sym"] == s.name and sg["status"] in ("open", "working"):
                sg["status"] = f"{tr['why']} {tr['r']:+.1f}R"
                sg["pnl"] = tr["pnl"]
                break
        self._webhook(s, tr)

    def _webhook(self, s, tr):
        j = self.cfg.get("journal", {})
        url = j.get("url")
        if not url or self.sim:
            return
        body = dict(tr)
        body.update({"symbol": s.name, "mode": self.mode, "source": "flipbot"})

        def run():
            try:
                req = urllib.request.Request(url, data=json.dumps(body, default=str).encode(), headers={
                    "content-type": "application/json", "x-key": os.environ.get("JOURNAL_KEY", "")})
                urllib.request.urlopen(req, timeout=10).read()
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

    def _window_end(self, s, bar):
        if self.paper is not None:
            if self.paper.cancel(s.name):
                self.say("EXEC", s.name, "window over -> pending order cancelled")
            if self.e.get("close_at_window_end", True) and s.name in self.paper.positions:
                ev = self.paper.close(s.name, bar["c"], "TIME", bar["t"])
                if ev:
                    self._on_event(s, ev, bar)
        else:
            for o in self.b.orders(s.name):
                self.b.cancel(o["ticket"])
                self.say("EXEC", s.name, "window over -> pending order cancelled")
            if self.e.get("close_at_window_end", True):
                for p in self.b.positions(s.name):
                    if self.b.close(p["ticket"], s.name):
                        self.say("EXEC", s.name, "window over -> position closed")
        for sg in self.signals:
            if sg["sym"] == s.name and sg["status"] == "working":
                sg["status"] = "expired"
        s.armed_zone = None
        s.signal = None

    # ------------------------------------------------------------------ the pipeline
    def _pipeline(self, s, bar, zone):
        if self.strategy == "orb_trend":
            return self._orb_pipeline(s, bar)
        if self.strategy == "orb_retest":
            return self._retest_pipeline(s, bar)
        ag = {a: _ag("wait", "-") for a in AGENTS}
        ses, eng = s.session, s.engine
        a = eng.atr or 0
        e = self.e
        has_pos = (s.name in self.paper.positions) if self.paper is not None else bool(self.b.positions(s.name))
        has_ord = (s.name in self.paper.orders) if self.paper is not None else bool(self.b.orders(s.name))
        ag["logger"] = _ag("ok", f"{len(self.log)} lines · trades.csv")
        ag["tpsl"] = _ag("active" if has_pos else "wait",
                         f"BE at {self.be_r()}R · TP {self.rr()}R" if has_pos else "no open trade")

        # ---- SCANNER ----
        sig = None
        if ses.in_orb:
            ag["scanner"] = _ag("active", f"building ORB {self._fmt(s.name, ses.orb_lo)} - {self._fmt(s.name, ses.orb_hi)}")
        elif not ses.in_trade:
            ag["scanner"] = _ag("wait", "outside NY window 09:45-12:00")
        elif ses.break_dir == 0:
            ag["scanner"] = _ag("wait", "waiting for ORB break")
        elif has_pos:
            ag["scanner"] = _ag("ok", "in a trade")
        elif s.trades_today >= e.get("max_trades_per_day", 1):
            ag["scanner"] = _ag("block", "max trades today reached")
        elif zone is None:
            ag["scanner"] = _ag("wait", f"ORB broke {'UP' if ses.break_dir == 1 else 'DOWN'} · no flip zone yet")
        else:
            d = zone.role
            ent = zone.top if d == 1 else zone.bot
            sl = zone.bot - a * e.get("sl_buffer_atr", 0.1) if d == 1 else zone.top + a * e.get("sl_buffer_atr", 0.1)
            dg = self.b.info(s.name)["digits"]
            ent, sl = round(ent, dg), round(sl, dg)
            risk = abs(ent - sl)
            side_ok = bar["c"] > sl if d == 1 else bar["c"] < sl
            dir_ok = (not e.get("need_break", True)) or d == ses.break_dir
            if not dir_ok:
                ag["scanner"] = _ag("wait", "zone not in break direction")
            elif not side_ok:
                ag["scanner"] = _ag("block", "price closed beyond the stop")
            elif risk <= 0 or risk > e.get("max_risk_atr", 1.0) * a:
                ag["scanner"] = _ag("block", f"stop too wide ({risk / a:.2f} ATR)")
            else:
                sig = {"sym": s.name, "side": d, "entry": ent, "sl": sl, "risk": risk,
                       "tp": round(ent + d * e.get("rr", 2.0) * risk, dg), "rr": e.get("rr", 2.0),
                       "risk_r": risk / a, "zone": zone.to_dict(), "zid": zone.zid}
                ag["scanner"] = _ag("ok", f"{'LONG' if d == 1 else 'SHORT'} setup @ {self._fmt(s.name, ent)}")

        # no valid setup but an order is still waiting -> cancel it (like the Pine strategy)
        if sig is None and has_ord and not has_pos:
            self._cancel(s, "setup gone")
            has_ord = False

        # ---- FLOW READER (always, for the dashboard) ----
        ds = self.day_start_ts() if not self.sim else self.ny(bar["t"]).replace(hour=0, minute=0).timestamp()
        m1 = self.b.rates(s.name, "M1", 400)
        s.flow = flow(m1, ds)
        fd = s.flow
        ag["flow"] = _ag("ok", f"delta {fd['delta_pct']:+.0f}% · CVD {'+' if fd['cvd'] >= 0 else '-'}{abs(fd['cvd']):,.0f}")

        if sig is None:
            if not has_ord:
                s.checks = []
            for k in ("filter", "risk", "sizer", "executor"):
                ag[k] = _ag("wait", "-")
            if has_ord:
                ag["executor"] = _ag("active", "order working")
            s.agents, s.signal = ag, None
            return

        # ---- FILTER (A+ score) ----
        d = sig["side"]
        items = []
        h1 = self.b.rates(s.name, "H1", 120)
        e50 = ema([x["c"] for x in h1], 50) if len(h1) >= 50 else None
        if e50 is not None:
            ok = (bar["c"] > e50) == (d == 1)
            items.append(("H1 trend", 1 if ok else -1))
        day_bars = [x for x in eng.bars if x["t"] >= ds]
        vw = day_vwap(day_bars) if day_bars else None
        if vw is not None:
            items.append(("VWAP side", 1 if (bar["c"] > vw) == (d == 1) else -1))
        items.append(("delta", 1 if fd["delta"] * d > 0 else -1))
        items.append(("day CVD", 1 if fd["cvd"] * d > 0 else -1))
        z = sig["zone"]
        if z["retests"] == 1:
            items.append(("1st retest", 1))
        if z["touches"] >= 3:
            items.append(("3+ touches", 1))
        score = sum(v for _, v in items)
        grade = "A+" if score >= self.f.get("a_plus_score", 3) else "B" if score >= self.f.get("b_score", 1) else "C"
        s.grade, s.score, s.score_items = grade, score, items
        sig.update({"grade": grade, "score": score, "items": items})
        order = {"A+": 2, "B": 1, "C": 0}
        need = self.f.get("min_grade", "B")
        s.checks = [["stop size (ATR)", f"{sig['risk_r']:.2f}", f"≤ {e.get('max_risk_atr', 1.0)}", True],
                    ["zone touches", z["touches"], f"≥ {self.cfg.get('flipzone', {}).get('min_touches', 2)}", True],
                    ["setup grade", f"{grade} ({score:+d})", f"≥ {need}", order[grade] >= order.get(need, 1)]]
        if order[grade] < order.get(need, 1):
            ag["filter"] = _ag("block", f"grade {grade} (score {score}) · need {need}")
            self._skip(s, sig, ag, f"grade {grade}")
            return
        ag["filter"] = _ag("ok", f"grade {grade} · score {score:+d}")
        self._gate(s, bar, sig, ag, has_ord, items)

    def _gate(self, s, bar, sig, ag, has_ord, items):
        """RISK GATE -> SIZER -> EXECUTOR (shared by every strategy)."""
        e = self.e
        d = sig["side"]
        grade = sig.get("grade", "-")
        # ---- RISK GATE (every check is also shown in the dashboard rules panel) ----
        nb, ntxt, known = self.news.check(s.ccy, self.now())
        res = self.today_results()
        losses = sum(1 for p in res if p < 0)
        bal = self.acct.get("balance", 0) or 0
        dd = (-sum(res) / bal * 100) if bal > 0 else 0.0
        open_n = (len(self.paper.positions) + len(self.paper.orders)) if self.paper is not None else \
            sum(len(self.b.positions(n)) + len(self.b.orders(n)) for n in self.syms)
        spread = (s.ask - s.bid) if (s.bid is not None and s.ask is not None) else 0.0
        sp_pct = spread / sig["risk"] * 100 if sig["risk"] else 0.0
        checks = list(s.checks)
        checks += [
            ["account safe", "demo" if self.acct.get("is_demo") else ("paper" if self.paper is not None else "REAL"),
             self.mode, not self.trading_off],
            ["high-impact news", "clear" if not nb else ntxt, f"±{self.r.get('news_block_minutes', 30)}m", not nb],
            ["spread % of stop", f"{sp_pct:.0f}%", f"≤ {s.max_spread_frac * 100:.0f}%", sp_pct <= s.max_spread_frac * 100],
            ["losses today", losses, f"< {self.r.get('max_losses_per_day', 2)}", losses < self.r.get("max_losses_per_day", 2)],
            ["daily loss", f"{max(dd, 0):.1f}%", f"< {self.r.get('max_daily_loss_pct', 3.0)}%", dd < self.r.get("max_daily_loss_pct", 3.0)],
            ["open trades", open_n, f"< {self.r.get('max_open_trades', 2)}", has_ord or open_n < self.r.get("max_open_trades", 2)],
        ]
        s.checks = checks
        why = None
        if self.trading_off:
            why = self.trading_off
        elif nb:
            why = f"news: {ntxt}"
        elif not known and self.r.get("block_if_news_unknown", False):
            why = f"news unknown: {ntxt}"
        elif sp_pct > s.max_spread_frac * 100:
            why = f"spread too wide ({sp_pct:.0f}% of risk)"
        elif losses >= self.r.get("max_losses_per_day", 2):
            why = f"{losses} losses today - stop for the day"
        elif dd >= self.r.get("max_daily_loss_pct", 3.0):
            why = "daily loss limit reached"
        elif not has_ord and open_n >= self.r.get("max_open_trades", 2):
            why = f"{open_n} trades already open"
        if why:
            ag["risk"] = _ag("block", why)
            self._skip(s, sig, ag, why)
            return
        ag["risk"] = _ag("ok", f"clear · {ntxt}")

        # ---- SIZER ----
        info = self.b.info(s.name)
        vpu = self._vpu(info)
        risk_money = bal * self.r.get("risk_pct", 1.0) / 100.0
        lots = risk_money / (sig["risk"] * vpu) if vpu > 0 else 0
        step = info["vol_step"] or 0.01
        lots = math.floor(lots / step + 1e-9) * step
        lots = round(min(lots, s.max_lot or self.r.get("max_lot", 5.0), info["vol_max"]), 2)
        if lots < info["vol_min"]:
            ag["sizer"] = _ag("block", f"account too small for {self.r.get('risk_pct', 1.0)}% risk")
            self._skip(s, sig, ag, "lot below minimum")
            return
        sig["lots"] = lots
        ag["sizer"] = _ag("ok", f"{lots} lots · risk {self.r.get('risk_pct', 1.0)}% = {risk_money:,.0f}")

        # ---- EXECUTOR ----
        same = s.armed_zone == sig["zid"] and has_ord
        if same:
            ag["executor"] = _ag("active", f"limit working @ {self._fmt(s.name, sig['entry'])}")
            s.agents, s.signal = ag, sig
            return
        if has_ord:
            self._cancel(s, "better zone -> replacing order")
        px = s.ask if d == 1 else s.bid
        if self.paper is not None:
            res = self.paper.place(s.name, d, lots, sig["entry"], sig["sl"], sig["tp"], bar["c"], vpu)
        else:
            ent = sig["entry"]
            if sig.get("market"):                      # ORB strategy: enter now at the live price
                tk = self.b.tick(s.name) or {}
                ent = tk.get("ask" if d == 1 else "bid") or ent
                live_risk = (ent - sig["sl"]) * d
                if live_risk <= 0:                     # price already ran through the stop
                    ag["executor"] = _ag("block", "live price is beyond the stop · no trade")
                    self._skip(s, sig, ag, "price beyond stop at entry")
                    return
                # keep the target at rr x the REAL risk (the bar close and the live price differ)
                sig["tp"] = round(ent + d * sig["rr"] * live_risk, info["digits"])
                if live_risk > sig["risk"]:            # wider stop than planned -> smaller lots, same 1% risk
                    lots = round(math.floor(lots * sig["risk"] / live_risk / step + 1e-9) * step, 2)
                    if lots < info["vol_min"]:
                        self._skip(s, sig, ag, "lot below minimum")
                        return
                    sig["lots"] = lots
            res = self.b.place(s.name, d, lots, ent, sig["sl"], sig["tp"], "flipbot")
        if not res.get("ok"):
            ag["executor"] = _ag("block", f"order rejected: {res.get('error')}")
            self.say("ERR", s.name, f"order rejected: {res.get('error')}")
            s.agents, s.signal = ag, sig
            return
        s.armed_zone = sig["zid"]
        s.order_ticket = res.get("ticket")
        self.stats["signals"] += 1
        how = "MARKET (price already in zone)" if res.get("market") else "LIMIT"
        ag["executor"] = _ag("ok", f"{how} {'BUY' if d == 1 else 'SELL'} {lots}")
        sig["status"] = "open" if res.get("market") else "working"
        self._add_signal(s, sig, sig["status"])
        self.say("SIGNAL", s.name, f"{'LONG' if d == 1 else 'SHORT'} {grade} · {how} @ {self._fmt(s.name, sig['entry'])} "
                 f"SL {self._fmt(s.name, sig['sl'])} TP {self._fmt(s.name, sig['tp'])} · {lots} lots")
        if res.get("market"):
            s.trades_today += 1
            self.stats["taken"] += 1
            self.say("FILL", s.name, f"filled at market {self._fmt(s.name, res.get('price'))}")
        if self.paper is None and res.get("ticket"):
            s.records[res["ticket"]] = {"entry": sig["entry"], "sl": sig["sl"], "tp": sig["tp"],
                                        "risk": sig["risk"], "be": False}
        entry_row = self.signals[0]

        def got_reason(txt, row=entry_row, sym=s.name):
            row["reason"] = txt
            self.say("BRAIN", sym, txt)
        self.brain.explain({k: v for k, v in sig.items() if k != "items"} | {"items": dict(items)}, got_reason)
        s.agents, s.signal = ag, sig

    # ------------------------------------------------------------------ strategy 2: ORB breakout + H1 trend
    def _orb_pipeline(self, s, bar):
        """First 5m close outside the 09:30-09:45 range -> enter at market in that direction,
        only if it agrees with the H1 EMA trend. Stop = other side of the range, TP = rr x risk,
        flat at the end of the trading window. One shot per symbol per day."""
        ag = {a: _ag("wait", "-") for a in AGENTS}
        ses, oc = s.session, self.oc
        has_pos = (s.name in self.paper.positions) if self.paper is not None else bool(self.b.positions(s.name))
        has_ord = (s.name in self.paper.orders) if self.paper is not None else bool(self.b.orders(s.name))
        ag["logger"] = _ag("ok", f"{len(self.log)} lines · trades.csv")
        ag["tpsl"] = _ag("active" if has_pos else "wait",
                         f"TP {self.rr()}R · stop = other side of ORB" if has_pos else "no open trade")
        ds = self.day_start_ts() if not self.sim else self.ny(bar["t"]).replace(hour=0, minute=0).timestamp()
        s.flow = flow(self.b.rates(s.name, "M1", 400), ds)
        fd = s.flow
        ag["flow"] = _ag("ok", f"delta {fd['delta_pct']:+.0f}% · CVD {'+' if fd['cvd'] >= 0 else '-'}{abs(fd['cvd']):,.0f}")
        syms = oc.get("symbols") or list(self.syms)
        last = oc.get("last_entry", "11:00")
        lh, lm = map(int, last.split(":"))
        bt = ses.local(bar["t"])
        sig = None
        if s.name not in syms:
            ag["scanner"] = _ag("wait", f"watch only · strategy trades {', '.join(syms)}")
            s.grade = "-"
        elif ses.in_orb:
            ag["scanner"] = _ag("active", f"building ORB {self._fmt(s.name, ses.orb_lo)} - {self._fmt(s.name, ses.orb_hi)}")
        elif not ses.in_trade:
            ag["scanner"] = _ag("wait", "outside NY window")
        elif has_pos:
            ag["scanner"] = _ag("ok", "in a trade")
        elif s.trades_today >= self.e.get("max_trades_per_day", 1):
            ag["scanner"] = _ag("block", "max trades today reached")
        elif ses.break_dir == 0:
            ag["scanner"] = _ag("wait", f"waiting for a close outside {self._fmt(s.name, ses.orb_lo)} - {self._fmt(s.name, ses.orb_hi)}")
        elif ses.break_i != s.engine.abs_i():
            ag["scanner"] = _ag("wait", f"ORB broke {'UP' if ses.break_dir == 1 else 'DOWN'} earlier · one shot per day")
        elif (bt.hour, bt.minute) >= (lh, lm):
            ag["scanner"] = _ag("block", f"break came after {last} · no trade today")
        else:
            d = ses.break_dir
            dg = self.b.info(s.name)["digits"]
            ent = round(bar["c"], dg)
            sl = round(ses.orb_lo if d == 1 else ses.orb_hi, dg)
            risk = (ent - sl) * d
            if risk <= 0:
                ag["scanner"] = _ag("block", "price already back inside the range")
            else:
                sig = {"sym": s.name, "side": d, "entry": ent, "sl": sl, "risk": risk, "market": True,
                       "tp": round(ent + d * self.rr() * risk, dg), "rr": self.rr(),
                       "risk_r": risk / (s.engine.atr or risk), "zone": {"touches": 0, "retests": 0},
                       "zid": f"orb-{ses.day}"}
                ag["scanner"] = _ag("ok", f"ORB break {'UP' if d == 1 else 'DOWN'} · {'LONG' if d == 1 else 'SHORT'} @ {self._fmt(s.name, ent)}")
        if sig is None:
            for k in ("filter", "risk", "sizer", "executor"):
                ag[k] = _ag("wait", "-")
            if not has_pos and not (ses.in_trade and ses.break_dir):
                s.checks = []
            s.agents, s.signal = ag, None
            return
        items = self._trend_filter(s, bar, sig, ag, bt, last)
        if items is not None:
            self._gate(s, bar, sig, ag, has_ord, items)

    def _trend_filter(self, s, bar, sig, ag, bt, last):
        """FILTER shared by the ORB strategies: trade only with the H1 EMA trend.
        Returns the score items when the trade may go on, None when it was skipped."""
        n = int(self.oc.get("trend_ema", 50))
        h1 = self.b.rates(s.name, "H1", max(120, n * 2))
        e50 = ema([x["c"] for x in h1], n) if len(h1) >= n else None
        d = sig["side"]
        ok = e50 is not None and (bar["c"] > e50) == (d == 1)
        items = [("H1 trend", 1 if ok else -1)]
        s.grade, s.score, s.score_items = ("TREND" if ok else "AGAINST"), (1 if ok else -1), items
        sig.update({"grade": s.grade, "score": s.score, "items": items})
        s.checks = [["ORB break", "UP" if d == 1 else "DOWN", "first 5m close outside", True],
                    ["break time (NY)", bt.strftime("%H:%M"), f"before {last}", True],
                    [f"H1 EMA{n} trend", "-" if e50 is None else self._fmt(s.name, e50), "same side as break", ok]]
        if not ok:
            ag["filter"] = _ag("block", "break is against the H1 trend · no trade today" if e50 is not None else "no H1 data")
            self._skip(s, sig, ag, "against H1 trend")
            return None
        ag["filter"] = _ag("ok", f"with H1 trend (EMA{n} {self._fmt(s.name, e50)})")
        return items

    # ------------------------------------------------------------------ strategy 3: ORB retest + H1 trend
    def _retest_pipeline(self, s, bar):
        """Same trigger as orb_trend (first 5m close outside the 09:30-09:45 range, with the H1 EMA trend),
        but instead of chasing the breakout candle it puts a LIMIT order back at the range edge
        (`pull` x range inside it). Stop = other side of the range, TP = rr x risk.
        The order is cancelled if it is not filled by `last_entry`; flat at the end of the window."""
        ag = {a: _ag("wait", "-") for a in AGENTS}
        ses, oc = s.session, self.oc
        has_pos = (s.name in self.paper.positions) if self.paper is not None else bool(self.b.positions(s.name))
        has_ord = (s.name in self.paper.orders) if self.paper is not None else bool(self.b.orders(s.name))
        ag["logger"] = _ag("ok", f"{len(self.log)} lines · trades.csv")
        ag["tpsl"] = _ag("active" if has_pos else "wait",
                         f"TP {self.rr()}R · stop = other side of ORB" if has_pos else "no open trade")
        ds = self.day_start_ts() if not self.sim else self.ny(bar["t"]).replace(hour=0, minute=0).timestamp()
        s.flow = flow(self.b.rates(s.name, "M1", 400), ds)
        fd = s.flow
        ag["flow"] = _ag("ok", f"delta {fd['delta_pct']:+.0f}% · CVD {'+' if fd['cvd'] >= 0 else '-'}{abs(fd['cvd']):,.0f}")
        syms = oc.get("symbols") or list(self.syms)
        last = oc.get("last_entry", "11:00")
        lh, lm = map(int, last.split(":"))
        bt = ses.local(bar["t"])
        late = (bt.hour, bt.minute) >= (lh, lm)
        if has_ord and not has_pos and late:
            self._cancel(s, f"not filled by {last}")
            has_ord = False
        sig = None
        if s.name not in syms:
            ag["scanner"] = _ag("wait", f"watch only · strategy trades {', '.join(syms)}")
            s.grade = "-"
        elif ses.in_orb:
            ag["scanner"] = _ag("active", f"building ORB {self._fmt(s.name, ses.orb_lo)} - {self._fmt(s.name, ses.orb_hi)}")
        elif not ses.in_trade:
            ag["scanner"] = _ag("wait", "outside NY window")
        elif has_pos:
            ag["scanner"] = _ag("ok", "in a trade")
        elif has_ord:
            o = self.paper.orders[s.name] if self.paper is not None else self.b.orders(s.name)[0]
            ag["scanner"] = _ag("ok", f"waiting for the retest of the range edge (until {last})")
            ag["executor"] = _ag("active", f"limit working @ {self._fmt(s.name, o['entry'])}")
            s.agents = ag
            return
        elif s.trades_today >= self.e.get("max_trades_per_day", 1):
            ag["scanner"] = _ag("block", "max trades today reached")
        elif ses.break_dir == 0:
            ag["scanner"] = _ag("wait", f"waiting for a close outside {self._fmt(s.name, ses.orb_lo)} - {self._fmt(s.name, ses.orb_hi)}")
        elif ses.break_i != s.engine.abs_i():
            ag["scanner"] = _ag("wait", f"ORB broke {'UP' if ses.break_dir == 1 else 'DOWN'} earlier · one shot per day")
        elif late:
            ag["scanner"] = _ag("block", f"break came after {last} · no trade today")
        else:
            d = ses.break_dir
            dg = self.b.info(s.name)["digits"]
            rng = ses.orb_hi - ses.orb_lo
            edge = ses.orb_hi if d == 1 else ses.orb_lo
            ent = round(edge - d * oc.get("pull", 0.1) * rng, dg)
            sl = round(ses.orb_lo if d == 1 else ses.orb_hi, dg)
            risk = (ent - sl) * d
            if risk <= 0:
                ag["scanner"] = _ag("block", "opening range has no size")
            else:
                sig = {"sym": s.name, "side": d, "entry": ent, "sl": sl, "risk": risk, "market": False,
                       "tp": round(ent + d * self.rr() * risk, dg), "rr": self.rr(),
                       "risk_r": risk / (s.engine.atr or risk), "zone": {"touches": 0, "retests": 0},
                       "zid": f"retest-{ses.day}"}
                ag["scanner"] = _ag("ok", f"ORB break {'UP' if d == 1 else 'DOWN'} · LIMIT {'BUY' if d == 1 else 'SELL'} "
                                          f"@ {self._fmt(s.name, ent)} on the retest")
        if sig is None:
            for k in ("filter", "risk", "sizer", "executor"):
                ag[k] = _ag("wait", "-")
            if not has_pos and not (ses.in_trade and ses.break_dir):
                s.checks = []
            s.agents, s.signal = ag, None
            return
        items = self._trend_filter(s, bar, sig, ag, bt, last)
        if items is not None:
            self._gate(s, bar, sig, ag, has_ord, items)

    def _skip(self, s, sig, ag, why):
        # one row per zone: update it instead of adding a new line every bar
        row = next((r for r in self.signals if r["sym"] == s.name and r.get("zid") == sig["zid"]
                    and r.get("day") == str(s.session.day)), None)
        if row is None:
            self.stats["signals"] += 1
            self._add_signal(s, sig, f"skip: {why}")
            self.say("SKIP", s.name, f"{'LONG' if sig['side'] == 1 else 'SHORT'} setup skipped - {why}")
        elif row["status"].startswith("skip"):
            row.update({"status": f"skip: {why}", "grade": sig.get("grade", "-"), "score": sig.get("score")})
        for k in ("sizer", "executor"):
            if ag[k]["st"] == "wait":
                ag[k] = _ag("wait", "-")
        s.agents, s.signal = ag, sig

    def _add_signal(self, s, sig, status):
        self.signals.appendleft({
            "t": self.ny().strftime("%m-%d %H:%M"), "sym": s.name, "side": sig["side"],
            "grade": sig.get("grade", "-"), "score": sig.get("score"), "entry": self._fmt(s.name, sig["entry"]),
            "sl": self._fmt(s.name, sig["sl"]), "tp": self._fmt(s.name, sig["tp"]),
            "lots": sig.get("lots"), "status": status, "reason": "", "zid": sig["zid"], "day": str(s.session.day)})

    def _cancel(self, s, why):
        if self.paper is not None:
            ok = self.paper.cancel(s.name)
        else:
            ok = all(self.b.cancel(o["ticket"]) for o in self.b.orders(s.name))
        if ok:
            self.say("EXEC", s.name, f"pending order cancelled ({why})")
            for sg in self.signals:
                if sg["sym"] == s.name and sg["status"] == "working":
                    sg["status"] = "cancelled"
                    break
        s.armed_zone = None

    # ------------------------------------------------------------------ live MT5 position care
    def _manage_mt5(self, s):
        pos = self.b.positions(s.name)
        now_t = {p["ticket"] for p in pos}
        before = self._prev_pos.get(s.name, set())
        for p in pos:
            if p["ticket"] not in before:
                s.trades_today += 1
                self.stats["taken"] += 1
                self.say("FILL", s.name, f"{'BUY' if p['side'] == 1 else 'SELL'} {p['lots']} @ {p['entry']}")
                for sg in self.signals:
                    if sg["sym"] == s.name and sg["status"] == "working":
                        sg["status"] = "open"
                        break
            rec = s.records.get(p["ticket"]) or {"risk": abs(p["entry"] - p["sl"]) if p["sl"] else 0, "be": False}
            s.records[p["ticket"]] = rec
            be_r = self.be_r()
            if be_r > 0 and not rec["be"] and rec["risk"] > 0 and s.bid is not None:
                px = s.bid if p["side"] == 1 else s.ask
                fav = (px - p["entry"]) * p["side"]
                if fav >= be_r * rec["risk"] and self.b.modify_sl(p["ticket"], s.name, p["entry"], p["tp"]):
                    rec["be"] = True
                    self.say("TPSL", s.name, f"stop moved to breakeven {p['entry']}")
        for gone in before - now_t:
            self.say("EXIT", s.name, f"position {gone} closed (SL/TP hit or closed)")
            for sg in self.signals:
                if sg["sym"] == s.name and sg["status"] in ("open", "working"):
                    sg["status"] = "closed"
                    break
        self._prev_pos[s.name] = now_t

    # ------------------------------------------------------------------ dashboard state
    def state(self):
        a = self.acct or {}
        res = self.today_results()
        if self.paper is not None:
            allc = self.paper.closed
            wins = sum(1 for t in allc if t["pnl"] > 0)
            losses = sum(1 for t in allc if t["pnl"] < 0)
            ntr = len(allc)
        else:
            wins = sum(1 for p in res if p > 0)
            losses = sum(1 for p in res if p < 0)
            ntr = len(res)
        syms = []
        for s in self.syms.values():
            eng, ses = s.engine, s.session
            bars = eng.bars[-120:]
            first_abs = eng.abs_i() - len(bars) + 1
            z = eng.best.to_dict() if eng.best else None
            pos = order = None
            if self.paper is not None:
                p = self.paper.positions.get(s.name)
                o = self.paper.orders.get(s.name)
                pos = p and {k: p[k] for k in ("side", "entry", "sl", "tp", "lots")}
                order = o and {k: o[k] for k in ("side", "entry", "sl", "tp", "lots")}
            else:
                ps, os_ = self.b.positions(s.name), self.b.orders(s.name)
                pos = ps[0] if ps else None
                order = os_[0] if os_ else None
            chg = ((s.bid - s.day_open) / s.day_open * 100) if s.bid and s.day_open else 0.0
            syms.append({
                "sym": s.name, "bid": s.bid, "digits": self.b.info(s.name)["digits"], "chg": chg,
                "atr": eng.atr, "zone": z, "zone_x": (z["first_i"] - first_abs) if z else None,
                "orb": ses.to_dict(), "orb_x": (ses.orb_start_i - first_abs) if ses.orb_start_i is not None else None,
                "grade": s.grade, "score": s.score, "items": s.score_items, "flow": s.flow,
                "agents": s.agents, "pos": pos, "order": order, "checks": s.checks,
                "candles": [[x["t"], x["o"], x["h"], x["l"], x["c"]] for x in bars],
            })
        with self.lock:
            log = list(self.log)[-80:]
        return {
            "updated": self.ny().strftime("%Y-%m-%d %H:%M:%S") + " NY",
            "mode": self.mode, "sim": self.sim, "trading_off": self.trading_off,
            "account": {"balance": a.get("balance"), "equity": a.get("equity"), "start": self.start_balance,
                        "currency": a.get("currency", "USD"), "server": a.get("server"), "is_demo": a.get("is_demo"),
                        "wins": wins, "losses": losses, "trades": ntr, "today_pnl": round(sum(res), 2)},
            "brain": self.brain.status, "stats": self.stats,
            "day_n": ((self.ny().date() - self.start_day).days + 1) if self.start_day else 1,
            "equity": list(self.equity_hist),
            "pnls": [t["pnl"] for t in (self.paper.closed[-60:] if self.paper is not None else [])],
            "strategy": self.strategy,
            "rules": {"rr": self.rr(), "be_at_r": self.be_r(),
                      "max_trades_per_day": self.e.get("max_trades_per_day", 1),
                      "risk_pct": self.r.get("risk_pct", 1.0), "min_grade": self.f.get("min_grade", "B"),
                      "window": self.cfg.get("trade_window", ["09:45", "12:00"]),
                      "orb": self.cfg.get("orb_session", ["09:30", "09:45"])},
            "symbols": syms, "log": log, "signals": list(self.signals)[:25],
        }
