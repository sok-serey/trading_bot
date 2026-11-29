"""Small indicator helpers (no pandas needed)."""


def ema(values, n):
    if not values:
        return None
    k = 2.0 / (n + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def day_vwap(bars):
    """VWAP of the given bars (typical price x tick volume)."""
    pv = sum((b["h"] + b["l"] + b["c"]) / 3.0 * max(b.get("v", 1), 1) for b in bars)
    vv = sum(max(b.get("v", 1), 1) for b in bars)
    return pv / vv if vv else None


def bar_delta(b):
    """Estimated delta of one bar: where it closed inside its range, times its volume.
    Close at the high = all buying (+v), close at the low = all selling (-v)."""
    rng = b["h"] - b["l"]
    f = (b["c"] - b["l"]) / rng if rng > 0 else 0.5
    return max(b.get("v", 1), 1) * (2 * f - 1)


def flow(m1_bars, since_ts, last_n=5):
    """Order-flow estimate from 1m bars: day CVD since `since_ts` and the delta of the last n bars."""
    day = [b for b in m1_bars if b["t"] >= since_ts]
    cvd = sum(bar_delta(b) for b in day)
    recent = sum(bar_delta(b) for b in m1_bars[-last_n:])
    vol = sum(max(b.get("v", 1), 1) for b in m1_bars[-last_n:])
    return {"cvd": cvd, "delta": recent, "delta_pct": (recent / vol * 100) if vol else 0.0}
