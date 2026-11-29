"""NY session + 15m Opening Range (ORB) tracker. Works on CLOSED 5m bars (bar time = open time, UTC)."""
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo


def _t(s):
    h, m = s.split(":")
    return dtime(int(h), int(m))


class Session:
    def __init__(self, tz="America/New_York", orb=("09:30", "09:45"), trade=("09:45", "12:00")):
        self.tz = ZoneInfo(tz)
        self.orb_a, self.orb_b = _t(orb[0]), _t(orb[1])
        self.tr_a, self.tr_b = _t(trade[0]), _t(trade[1])
        self.day = None
        self.reset_day()
        self.in_orb = False
        self.in_trade = False
        self.window_ended = False     # True on the first bar after the trading window

    def reset_day(self):
        self.orb_hi = None
        self.orb_lo = None
        self.orb_start_i = None
        self.break_dir = 0
        self.break_i = None
        self.trades_today = 0

    def local(self, ts):
        return datetime.fromtimestamp(ts, self.tz)

    def update(self, bar, abs_i):
        t = self.local(bar["t"])
        if t.date() != self.day:
            self.day = t.date()
            self.reset_day()
        tm = t.time()
        was_trade = self.in_trade
        self.in_orb = self.orb_a <= tm < self.orb_b
        self.in_trade = self.tr_a <= tm < self.tr_b
        self.window_ended = was_trade and not self.in_trade
        if self.in_orb:
            if self.orb_start_i is None:
                self.orb_start_i = abs_i
                self.orb_hi, self.orb_lo = bar["h"], bar["l"]
            else:
                self.orb_hi = max(self.orb_hi, bar["h"])
                self.orb_lo = min(self.orb_lo, bar["l"])
        elif self.in_trade and self.orb_hi is not None and self.break_dir == 0:
            if bar["c"] > self.orb_hi:
                self.break_dir, self.break_i = 1, abs_i
            elif bar["c"] < self.orb_lo:
                self.break_dir, self.break_i = -1, abs_i

    def live(self):
        return self.in_orb or self.in_trade

    def to_dict(self):
        return {"hi": self.orb_hi, "lo": self.orb_lo, "break": self.break_dir,
                "in_orb": self.in_orb, "in_trade": self.in_trade}
