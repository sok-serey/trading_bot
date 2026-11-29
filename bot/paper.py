"""
Paper trading book: pretend orders, filled on real (or simulated) closed 5m bars.
No money is ever sent anywhere. Used when mode = "paper" (the default) and always in sim mode.
Rules are conservative: if SL and TP are both inside one candle, the SL counts first.
"""


class PaperBook:
    def __init__(self, start_balance=10000.0):
        self.balance = start_balance
        self.start_balance = start_balance
        self.orders = {}      # sym -> order dict (one per symbol)
        self.positions = {}   # sym -> position dict
        self.closed = []      # finished trades
        self._next = 1

    def place(self, sym, side, lots, entry, sl, tp, price_now, value_per_unit, comment=""):
        o = {"ticket": self._next, "sym": sym, "side": side, "lots": lots, "entry": entry, "sl": sl,
             "tp": tp, "vpu": value_per_unit, "comment": comment}
        self._next += 1
        market = (side == 1 and price_now <= entry) or (side == -1 and price_now >= entry)
        if market:                               # price already past the limit -> fill now
            o["entry"] = price_now
            self._open(o, None)
        else:
            self.orders[sym] = o
        return {"ok": True, "ticket": o["ticket"], "market": market, "price": o["entry"]}

    def _open(self, o, t):
        o = dict(o)
        o["open_t"] = t
        o["risk"] = abs(o["entry"] - o["sl"])
        o["be"] = False
        self.positions[o["sym"]] = o

    def cancel(self, sym):
        return self.orders.pop(sym, None) is not None

    def on_bar(self, sym, bar, be_at_r=1.0):
        """Process one closed bar. Returns list of events (fills, exits, BE moves)."""
        ev = []
        o = self.orders.get(sym)
        fill_bar = False
        if o and ((o["side"] == 1 and bar["l"] <= o["entry"]) or (o["side"] == -1 and bar["h"] >= o["entry"])):
            del self.orders[sym]
            self._open(o, bar["t"])
            fill_bar = True
            ev.append(("fill", f"{'BUY' if o['side'] == 1 else 'SELL'} {o['lots']} filled @ {o['entry']}"))
            # the fill bar can also hit the SL. TP / breakeven are NOT counted on the fill bar:
            # inside one candle we cannot know if the target came before or after the fill (conservative).
        p = self.positions.get(sym)
        if p:
            s = p["side"]
            hit_sl = bar["l"] <= p["sl"] if s == 1 else bar["h"] >= p["sl"]
            hit_tp = (bar["h"] >= p["tp"] if s == 1 else bar["l"] <= p["tp"]) and not fill_bar
            if hit_sl:
                ev.append(self._exit(sym, p["sl"], "BE" if p["be"] else "SL", bar["t"]))
            elif hit_tp:
                ev.append(self._exit(sym, p["tp"], "TP", bar["t"]))
            elif be_at_r > 0 and not p["be"] and not fill_bar:
                fav = (bar["h"] - p["entry"]) if s == 1 else (p["entry"] - bar["l"])
                if fav >= be_at_r * p["risk"]:
                    p["sl"] = p["entry"]
                    p["be"] = True
                    ev.append(("be", f"stop moved to breakeven {p['entry']}"))
        return ev

    def close(self, sym, price, why, t):
        if sym in self.positions:
            return self._exit(sym, price, why, t)
        return None

    def _exit(self, sym, price, why, t):
        p = self.positions.pop(sym)
        pnl = (price - p["entry"]) * p["side"] * p["vpu"] * p["lots"]
        self.balance += pnl
        r = (price - p["entry"]) * p["side"] / p["risk"] if p["risk"] else 0.0
        tr = {"sym": sym, "side": p["side"], "entry": p["entry"], "exit": price, "lots": p["lots"],
              "pnl": round(pnl, 2), "r": round(r, 2), "why": why, "open_t": p["open_t"], "close_t": t}
        self.closed.append(tr)
        if abs(pnl) < 0.005:
            pnl, r = 0.0, 0.0
            tr["pnl"], tr["r"] = 0.0, 0.0
        return ("exit", f"{why}  {pnl:+.2f}  ({r:+.2f}R)", tr)

    def equity(self, prices):
        eq = self.balance
        for sym, p in self.positions.items():
            px = prices.get(sym)
            if px is not None:
                eq += (px - p["entry"]) * p["side"] * p["vpu"] * p["lots"]
        return eq
