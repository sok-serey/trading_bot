"""
Flip zone engine - Python port of Flipzone_v2 "Clean (v2)" logic.

How it works (same as the Pine script):
1) Every confirmed swing high / swing low makes a zone (from the wick to the candle bodies).
2) Swings at the same price are merged. Clean rule: a swing HIGH only counts for a
   RESISTANCE zone, a swing LOW only for a SUPPORT zone. Wrong-side swings = chop.
3) When a candle with a strong body CLOSES through a zone that was touched N times,
   the zone flips (resistance -> support, support -> resistance).
4) The best flip zone is picked by score: touches, 1st retest, fresh flip, close to price,
   no chop, flipped by today's ORB move.
"""
from dataclasses import dataclass
from typing import Optional


@dataclass
class Zone:
    top: float
    bot: float
    touches: int
    role: int                  # 1 = support (price above), -1 = resistance (price below)
    first_i: int
    last_i: int
    zid: int
    react_i: int
    flipped: bool = False
    retests: int = 0
    in_zone: bool = False
    alive: bool = True
    flip_i: Optional[int] = None
    flips: int = 0
    chop: int = 0

    def to_dict(self):
        return {"top": self.top, "bot": self.bot, "role": self.role, "touches": self.touches,
                "retests": self.retests, "flips": self.flips, "chop": self.chop,
                "first_i": self.first_i, "id": self.zid}


DEFAULTS = {
    "atr_len": 14,
    "pivot": 4,            # swing strength (bars each side)
    "tol": 0.25,           # merge touches within (x ATR)
    "max_h": 0.9,          # max zone height (x ATR)
    "min_h": 0.4,          # min zone height (x ATR)
    "min_touches": 2,      # touches before the flip
    "max_flips": 6,
    "brk": 0.2,            # flip needs close beyond zone by (x ATR)
    "leave": 0.4,          # retest counts only after price left by (x ATR)
    "body_min": 0.5,       # flip candle body >= 50% of candle
    "max_chop": 1,
    "max_dist": 4.0,       # only zones within (x ATR) of price
    "age_hours": 24,
}


class FlipZoneEngine:
    def __init__(self, params=None, bar_sec=300):
        self.p = dict(DEFAULTS)
        if params:
            self.p.update(params)
        self.bar_sec = bar_sec
        self.bars = []
        self.atr = None
        self._trs = []
        self.zones = []
        self.best: Optional[Zone] = None

    # ---------- helpers ----------
    @property
    def i(self):
        return len(self.bars) - 1

    def _age_bars(self):
        return int(round(self.p["age_hours"] * 3600 / self.bar_sec))

    def _update_atr(self, b):
        n = self.p["atr_len"]
        if len(self.bars) == 1:
            tr = b["h"] - b["l"]
        else:
            pc = self.bars[-2]["c"]
            tr = max(b["h"] - b["l"], abs(b["h"] - pc), abs(b["l"] - pc))
        if self.atr is None:
            self._trs.append(tr)
            if len(self._trs) >= n:
                self.atr = sum(self._trs[-n:]) / n
        else:
            self.atr = (self.atr * (n - 1) + tr) / n

    # ---------- main entry: one CLOSED bar ----------
    def add(self, b):
        """b = {'t','o','h','l','c','v'}"""
        self.bars.append(b)
        if len(self.bars) > 3000:           # keep memory small, indexes stay absolute via offset
            self._trim()
        self._update_atr(b)
        if self.atr is None or self.atr <= 0:
            return
        a = self.atr
        self._roles(b, a)
        self._pivots(a)
        while len(self.zones) > 80:
            z = self.zones.pop(0)
            z.alive = False

    _offset = 0  # absolute index of bars[0]

    def abs_i(self):
        return self._offset + len(self.bars) - 1

    def _trim(self):
        cut = 1000
        self.bars = self.bars[cut:]
        self._offset += cut

    def bar_at(self, abs_index):
        k = abs_index - self._offset
        if 0 <= k < len(self.bars):
            return self.bars[k]
        return None

    # 1) role changes, retests, expiry
    def _roles(self, b, a):
        p = self.p
        i = self.abs_i()
        rng = b["h"] - b["l"]
        body_r = abs(b["c"] - b["o"]) / rng if rng > 0 else 0.0
        strong = body_r >= p["body_min"]
        for z in list(reversed(self.zones)):
            kill = False
            up = b["c"] > z.top + a * p["brk"]
            dn = b["c"] < z.bot - a * p["brk"]
            if (z.role == -1 and up) or (z.role == 1 and dn):
                if (not z.flipped and z.touches < p["min_touches"]) or z.flips >= p["max_flips"]:
                    kill = True
                elif strong:
                    z.role = -z.role
                    z.flipped = True
                    z.flips += 1
                    z.in_zone = True
                    z.last_i = i
                    z.react_i = i
                    z.flip_i = i
            if z.flipped and not kill:
                touch = b["l"] <= z.top if z.role == 1 else b["h"] >= z.bot
                away = b["l"] > z.top + a * p["leave"] if z.role == 1 else b["h"] < z.bot - a * p["leave"]
                if touch and not z.in_zone:
                    z.retests += 1
                    z.last_i = i
                    z.react_i = i
                if touch:
                    z.in_zone = True
                elif away:
                    z.in_zone = False
            if i - z.last_i > self._age_bars():
                kill = True
            if kill:
                z.alive = False
                self.zones.remove(z)

    # 2) new touches from confirmed swings
    def _pivots(self, a):
        pv = self.p["pivot"]
        n = len(self.bars)
        k = n - 1 - pv                       # local index of the candidate swing bar
        if k - pv < 0 or k + 1 >= n:
            return
        bk = self.bars[k]
        left = self.bars[k - pv:k]
        right = self.bars[k + 1:k + pv + 1]
        is_ph = bk["h"] > max(x["h"] for x in left) and bk["h"] >= max(x["h"] for x in right)
        is_pl = bk["l"] < min(x["l"] for x in left) and bk["l"] <= min(x["l"] for x in right)
        trio = self.bars[k - 1:k + 2]
        pbar = self._offset + k
        close = self.bars[-1]["c"]
        if is_ph:
            body_top = min(max(x["o"], x["c"]) for x in trio)
            self._add(bk["h"], body_top, 1, pbar, a, close)
        if is_pl:
            body_bot = max(min(x["o"], x["c"]) for x in trio)
            self._add(bk["l"], body_bot, 0, pbar, a, close)

    def _add(self, wick, body_edge, is_high, pbar, a, close):
        p = self.p
        i = self.abs_i()
        min_h = a * p["min_h"]
        if is_high:
            zt = wick
            zb = min(max(body_edge, wick - a * p["max_h"]), wick - min_h)
        else:
            zb = wick
            zt = max(min(body_edge, wick + a * p["max_h"]), wick + min_h)
        tol = a * p["tol"]
        hit = hit_f = hit_w = None
        for z in self.zones:
            if zb <= z.top + tol and zt >= z.bot - tol:
                side_ok = (is_high and z.role == -1) or ((not is_high) and z.role == 1)
                if side_ok:
                    if z.flipped:
                        hit_f = hit_f or z
                    else:
                        hit = hit or z
                else:
                    hit_w = hit_w or z
        if hit_f is None and hit is None and hit_w is not None:
            hit_w.chop += 1                    # price swung on both sides = chop
            hit_w.last_i = i
        elif hit_f is not None:
            hit_f.touches += 1                 # reaction at a flip zone
            hit_f.last_i = i
            hit_f.react_i = pbar
        elif hit is not None:
            nt, nb = max(hit.top, zt), min(hit.bot, zb)
            mh = a * p["max_h"]
            if nt - nb > mh:
                if is_high:
                    nb = max(nb, nt - mh)
                else:
                    nt = min(nt, nb + mh)
            hit.top, hit.bot = nt, nb
            hit.touches += 1
            hit.last_i = i
            hit.react_i = pbar
        else:
            rl = 1 if close > zt else -1 if close < zb else (-1 if is_high else 1)
            self.zones.append(Zone(zt, zb, 1, rl, pbar, i, pbar * 2 + is_high, pbar))

    # ---------- picking the best zone ----------
    def _dist(self, z, close):
        a = self.atr
        return (close - z.top) / a if z.role == 1 else (z.bot - close) / a

    def _ok(self, z, close, want):
        if not (z.alive and z.flipped):
            return False
        if want != 0 and z.role != want:
            return False
        d = self._dist(z, close)
        return d <= self.p["max_dist"] and d >= -(z.top - z.bot) / self.atr and z.chop <= self.p["max_chop"]

    def score(self, z, close, orb_start_i=None, live=False):
        d = self._dist(z, close)
        hrs_f = 24.0 if z.flip_i is None else (self.abs_i() - z.flip_i) * self.bar_sec / 3600.0
        rb = 0.5 if z.retests == 0 else 2.0 if z.retests == 1 else 1.0 if z.retests == 2 else -1.0
        sc = (2.0 * min(z.touches, 4) + rb - 1.0 * max(d, 0.0) - min(hrs_f, 24.0) / 6.0
              - 2.0 * z.chop - 1.5 * max(z.flips - 1, 0))
        if live and z.flip_i is not None and orb_start_i is not None and z.flip_i >= orb_start_i:
            sc += 3.0                          # flipped by today's ORB move
        return sc

    def pick(self, want=0, orb_start_i=None, live=False):
        if self.atr is None or not self.bars:
            self.best = None
            return None
        close = self.bars[-1]["c"]
        cand, cs = None, -1e9
        for z in self.zones:
            if self._ok(z, close, want):
                s = self.score(z, close, orb_start_i, live)
                if s > cs:
                    cand, cs = z, s
        # keep the current zone unless a clearly better one appears (no flicker)
        if self.best is not None and cand is not None and self._ok(self.best, close, want):
            if cand.zid != self.best.zid and cs < self.score(self.best, close, orb_start_i, live) + 1.0:
                cand = self.best
        self.best = cand
        return cand
