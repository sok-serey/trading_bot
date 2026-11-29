"""
Simulated market - lets you run and watch the whole bot without MT5 (for testing only).
Prices are random (trend regimes + pull back to levels), NOT real market data.
"""
import math
import random
import time

SPECS = {
    "XAUUSD": {"price": 4150.0, "vol": 1.1, "digits": 2, "tick_size": 0.01, "tick_value": 1.0,
               "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.25},
    "EURUSD": {"price": 1.0850, "vol": 0.00022, "digits": 5, "tick_size": 0.00001, "tick_value": 1.0,
               "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.00006},
    "GBPUSD": {"price": 1.2700, "vol": 0.00026, "digits": 5, "tick_size": 0.00001, "tick_value": 1.0,
               "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.00008},
    "NAS100": {"price": 21000.0, "vol": 8.0, "digits": 2, "tick_size": 0.01, "tick_value": 0.01,
               "vol_min": 0.1, "vol_step": 0.1, "vol_max": 100, "spread": 1.0},
    "US30":   {"price": 44000.0, "vol": 12.0, "digits": 2, "tick_size": 0.01, "tick_value": 0.01,
               "vol_min": 0.1, "vol_step": 0.1, "vol_max": 100, "spread": 2.0},
    "US500":  {"price": 6000.0, "vol": 1.6, "digits": 2, "tick_size": 0.01, "tick_value": 0.01,
               "vol_min": 0.1, "vol_step": 0.1, "vol_max": 100, "spread": 0.5},
    "USDJPY": {"price": 150.00, "vol": 0.03, "digits": 3, "tick_size": 0.001, "tick_value": 0.667,
               "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.012},
    "USDCAD": {"price": 1.3900, "vol": 0.00020, "digits": 5, "tick_size": 0.00001, "tick_value": 0.72,
               "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.00012},
}
DEFAULT_SPEC = {"price": 100.0, "vol": 0.05, "digits": 2, "tick_size": 0.01, "tick_value": 1.0,
                "vol_min": 0.01, "vol_step": 0.01, "vol_max": 50, "spread": 0.02}

TF_SEC = {"M1": 60, "M5": 300, "M15": 900, "H1": 3600}


class _Path:
    def __init__(self, spec, rnd):
        self.s = spec
        self.r = rnd
        self.p = spec["price"]
        self.drift = 0.0
        self.left = 0
        self.magnet = self.p

    def next_m1(self, t):
        s, r = self.s, self.r
        if self.left <= 0:                              # new regime every 20-120 minutes
            self.left = r.randint(20, 120)
            self.drift = r.choice([-1, -0.5, 0, 0, 0.5, 1]) * s["vol"] * 0.35
            if r.random() < 0.4:
                self.magnet = self.p + r.uniform(-25, 25) * s["vol"]
        self.left -= 1
        # busier in London/NY hours (UTC 07-17)
        hr = (t // 3600) % 24
        act = 1.6 if 13 <= hr < 17 else 1.2 if 7 <= hr < 13 else 0.6
        o = self.p
        pull = (self.magnet - o) * 0.01
        steps = [o]
        x = o
        for _ in range(4):
            x += self.drift / 4 + pull / 4 + r.gauss(0, s["vol"] * act / 2)
            steps.append(x)
        c = steps[-1]
        h = max(steps) + abs(r.gauss(0, s["vol"] * 0.25 * act))
        l = min(steps) - abs(r.gauss(0, s["vol"] * 0.25 * act))
        self.p = c
        v = int(40 + 400 * act * (abs(c - o) / s["vol"] + 0.3) * r.uniform(0.6, 1.4))
        d = s["digits"]
        return {"t": t, "o": round(o, d), "h": round(h, d), "l": round(l, d), "c": round(c, d), "v": v}


class SimBroker:
    is_sim = True

    def __init__(self, symbols, start_utc=None, seed=7, warmup_days=3):
        self.r = random.Random(seed)
        self.symbols = symbols
        # start on a Monday 00:00 UTC
        self.t = start_utc or 1795737600 - (1795737600 % 86400)   # aligned to a day
        self.paths = {s: _Path(SPECS.get(s, DEFAULT_SPEC), self.r) for s in symbols}
        self.m1 = {s: [] for s in symbols}
        for _ in range(warmup_days * 1440):
            self._gen_minute()

    def _gen_minute(self):
        for s in self.symbols:
            self.m1[s].append(self.paths[s].next_m1(self.t))
            if len(self.m1[s]) > 6000:
                del self.m1[s][:1000]
        self.t += 60

    def step(self, minutes=5):
        for _ in range(minutes):
            self._gen_minute()
            # skip weekends (Sat/Sun UTC)
        wd = time.gmtime(self.t).tm_wday
        if wd >= 5:
            self.t += (7 - wd) * 86400 - (self.t % 86400)

    def now(self):
        return self.t

    def rates(self, sym, tf, n):
        sec = TF_SEC[tf]
        src = self.m1[sym]
        if tf == "M1":
            return [dict(b) for b in src[-n:]]
        out = []
        cur = None
        for b in src:
            bt = b["t"] - (b["t"] % sec)
            if cur is None or cur["t"] != bt:
                if cur is not None:
                    out.append(cur)
                cur = {"t": bt, "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": b["v"]}
            else:
                cur["h"] = max(cur["h"], b["h"])
                cur["l"] = min(cur["l"], b["l"])
                cur["c"] = b["c"]
                cur["v"] += b["v"]
        # only closed bars: the last one is closed only if the next bar time has been reached
        if cur is not None and cur["t"] + sec <= self.t:
            out.append(cur)
        return out[-n:]

    def tick(self, sym):
        b = self.m1[sym][-1]
        sp = SPECS.get(sym, DEFAULT_SPEC)["spread"]
        return {"bid": b["c"], "ask": round(b["c"] + sp, SPECS.get(sym, DEFAULT_SPEC)["digits"]), "t": self.t}

    def info(self, sym):
        s = SPECS.get(sym, DEFAULT_SPEC)
        return {"digits": s["digits"], "point": s["tick_size"], "tick_size": s["tick_size"],
                "tick_value": s["tick_value"], "vol_min": s["vol_min"], "vol_step": s["vol_step"],
                "vol_max": s["vol_max"], "stops_level": 0}

    def account(self):
        return {"is_demo": True, "currency": "USD", "login": 0, "server": "SIMULATION", "name": "Sim"}
