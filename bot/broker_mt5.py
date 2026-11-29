"""
MetaTrader 5 connection (Windows only - needs the MT5 terminal installed and logged in).
Uses the official `MetaTrader5` Python package.

Safety:
- The bot only touches orders/positions with its own magic number.
- Passwords are never stored in files: set MT5_PASSWORD as an environment variable if you
  want the bot to log in for you. Otherwise just log in inside the MT5 terminal yourself.
"""
import os
import time

try:
    import MetaTrader5 as mt5
except ImportError:  # pragma: no cover
    mt5 = None

TF = {}


class MT5Error(Exception):
    pass


class MT5Broker:
    is_sim = False

    def __init__(self, cfg, symbol_map):
        if mt5 is None:
            raise MT5Error("The MetaTrader5 package is not installed. Run:  pip install MetaTrader5  (Windows only)")
        c = cfg.get("mt5", {})
        kw = {}
        if c.get("terminal_path"):
            kw["path"] = c["terminal_path"]
        if c.get("login"):
            kw["login"] = int(c["login"])
            kw["server"] = c.get("server", "")
            pw = os.environ.get("MT5_PASSWORD")
            if pw:
                kw["password"] = pw
        if not mt5.initialize(**kw):
            raise MT5Error(f"MT5 initialize failed: {mt5.last_error()}  -> open MT5, log in, and enable Algo Trading")
        TF.update({"M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15, "H1": mt5.TIMEFRAME_H1})
        self.magic = int(c.get("magic", 15015))
        self.map = {}                              # our name -> broker name (e.g. XAUUSD -> XAUUSD.m)
        self.missing = []                          # symbols this broker does not have (skipped)
        for s, bs in symbol_map.items():
            if mt5.symbol_select(bs, True):
                self.map[s] = bs
            else:
                self.missing.append(f"{s} (broker_name '{bs}')")
        if not self.map:
            raise MT5Error("None of the symbols in config.json were found in MT5. Check each 'broker_name'.")
        self.offset = self._server_offset()

    # Broker server time vs real UTC (MT5 gives bar times in server time)
    def _server_offset(self):
        best = 0
        for bs in self.map.values():
            tk = mt5.symbol_info_tick(bs)
            if tk and tk.time:
                diff = tk.time - time.time()
                if abs(diff) < 15 * 3600:
                    best = int(round(diff / 3600.0)) * 3600
                    break
        return best

    def now(self):
        return time.time()

    def rates(self, sym, tf, n):
        r = mt5.copy_rates_from_pos(self.map[sym], TF[tf], 1, n)   # pos 1 = skip the forming bar
        if r is None:
            return []
        off = self.offset
        return [{"t": int(x["time"]) - off, "o": float(x["open"]), "h": float(x["high"]),
                 "l": float(x["low"]), "c": float(x["close"]), "v": int(x["tick_volume"])} for x in r]

    def tick(self, sym):
        tk = mt5.symbol_info_tick(self.map[sym])
        if tk is None:
            return None
        return {"bid": tk.bid, "ask": tk.ask, "t": tk.time - self.offset}

    def info(self, sym):
        i = mt5.symbol_info(self.map[sym])
        return {"digits": i.digits, "point": i.point, "tick_size": i.trade_tick_size,
                "tick_value": i.trade_tick_value, "vol_min": i.volume_min, "vol_step": i.volume_step,
                "vol_max": i.volume_max, "stops_level": i.trade_stops_level, "filling": i.filling_mode}

    def account(self):
        a = mt5.account_info()
        if a is None:
            raise MT5Error("No account info - is MT5 logged in?")
        return {"balance": a.balance, "equity": a.equity, "currency": a.currency, "login": a.login,
                "server": a.server, "name": a.name, "is_demo": a.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO}

    # ------------------- execution -------------------
    def _filling(self, sym):
        fm = mt5.symbol_info(self.map[sym]).filling_mode
        if fm & 1:
            return mt5.ORDER_FILLING_FOK
        if fm & 2:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    def place(self, sym, side, lots, entry, sl, tp, comment="flipbot"):
        """Limit order at the zone edge. If price is already past the entry, sends a market order."""
        bs = self.map[sym]
        tk = mt5.symbol_info_tick(bs)
        digits = mt5.symbol_info(bs).digits
        market = (side == 1 and tk.ask <= entry) or (side == -1 and tk.bid >= entry)
        req = {
            "symbol": bs, "volume": float(lots), "sl": round(sl, digits), "tp": round(tp, digits),
            "magic": self.magic, "comment": comment[:30], "type_time": mt5.ORDER_TIME_GTC,
        }
        if market:
            req.update({"action": mt5.TRADE_ACTION_DEAL,
                        "type": mt5.ORDER_TYPE_BUY if side == 1 else mt5.ORDER_TYPE_SELL,
                        "price": tk.ask if side == 1 else tk.bid, "deviation": 20,
                        "type_filling": self._filling(sym)})
        else:
            req.update({"action": mt5.TRADE_ACTION_PENDING,
                        "type": mt5.ORDER_TYPE_BUY_LIMIT if side == 1 else mt5.ORDER_TYPE_SELL_LIMIT,
                        "price": round(entry, digits), "type_filling": mt5.ORDER_FILLING_RETURN})
        res = mt5.order_send(req)
        if res is None or res.retcode not in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED):
            err = res.comment if res is not None else mt5.last_error()
            return {"ok": False, "error": str(err), "retcode": getattr(res, "retcode", None)}
        return {"ok": True, "ticket": res.order, "market": market, "price": res.price or entry}

    def cancel(self, ticket):
        res = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": int(ticket)})
        return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE

    def modify_sl(self, ticket, sym, sl, tp):
        digits = mt5.symbol_info(self.map[sym]).digits
        res = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": int(ticket),
                              "symbol": self.map[sym], "sl": round(sl, digits), "tp": round(tp, digits)})
        return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE

    def close(self, ticket, sym):
        pos = [p for p in (mt5.positions_get(ticket=int(ticket)) or [])]
        if not pos:
            return False
        p = pos[0]
        tk = mt5.symbol_info_tick(self.map[sym])
        side = mt5.ORDER_TYPE_SELL if p.type == mt5.POSITION_TYPE_BUY else mt5.ORDER_TYPE_BUY
        res = mt5.order_send({"action": mt5.TRADE_ACTION_DEAL, "symbol": self.map[sym], "volume": p.volume,
                              "type": side, "position": p.ticket, "deviation": 20, "magic": self.magic,
                              "price": tk.bid if side == mt5.ORDER_TYPE_SELL else tk.ask,
                              "type_filling": self._filling(sym), "comment": "flipbot window end"})
        return res is not None and res.retcode == mt5.TRADE_RETCODE_DONE

    def orders(self, sym):
        out = []
        for o in mt5.orders_get(symbol=self.map[sym]) or []:
            if o.magic == self.magic:
                out.append({"ticket": o.ticket, "side": 1 if o.type == mt5.ORDER_TYPE_BUY_LIMIT else -1,
                            "entry": o.price_open, "sl": o.sl, "tp": o.tp, "lots": o.volume_current})
        return out

    def positions(self, sym):
        out = []
        for p in mt5.positions_get(symbol=self.map[sym]) or []:
            if p.magic == self.magic:
                out.append({"ticket": p.ticket, "side": 1 if p.type == mt5.POSITION_TYPE_BUY else -1,
                            "entry": p.price_open, "sl": p.sl, "tp": p.tp, "lots": p.volume,
                            "profit": p.profit, "open_t": p.time - self.offset})
        return out

    def closed_since(self, ts):
        """Closed trades (our magic) since ts -> list of {'profit','symbol'}."""
        deals = mt5.history_deals_get(int(ts + self.offset), int(time.time() + self.offset + 86400)) or []
        out = []
        for d in deals:
            if d.magic == self.magic and d.entry == mt5.DEAL_ENTRY_OUT:
                out.append({"profit": d.profit + d.commission + d.swap, "symbol": d.symbol,
                            "ticket": d.position_id, "t": d.time - self.offset})
        return out

    def shutdown(self):
        mt5.shutdown()
