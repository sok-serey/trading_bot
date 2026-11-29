"""
News filter - blocks trading around HIGH impact news (NFP, CPI, FOMC...).
Uses the free weekly calendar feed from Forex Factory (JSON). Cached for 1 hour.
"""
import json
import time
import urllib.request
from datetime import datetime

FEED = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


class News:
    def __init__(self, block_min=30, offline=False):
        self.block_min = block_min
        self.offline = offline
        self.events = []
        self.loaded_at = 0
        self.error = None

    def _load(self):
        if self.offline:
            self.error = "offline (simulation)"
            return
        if time.time() - self.loaded_at < 3600 and (self.events or self.error):
            return
        try:
            req = urllib.request.Request(FEED, headers={"User-Agent": "flipbot/1.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                data = json.loads(r.read().decode("utf-8"))
            ev = []
            for e in data:
                if str(e.get("impact", "")).lower() != "high":
                    continue
                try:
                    ts = datetime.fromisoformat(e["date"]).timestamp()
                except Exception:
                    continue
                ev.append({"t": ts, "ccy": e.get("country", ""), "title": e.get("title", "")})
            self.events = ev
            self.error = None
        except Exception as ex:
            self.error = f"calendar not reachable ({type(ex).__name__})"
        self.loaded_at = time.time()

    def check(self, currencies, now_ts):
        """Returns (blocked: bool, text: str, known: bool)."""
        self._load()
        if self.error:
            return False, self.error, False
        win = self.block_min * 60
        for e in self.events:
            if e["ccy"] in currencies and abs(e["t"] - now_ts) <= win:
                mins = int((e["t"] - now_ts) / 60)
                when = f"in {mins} min" if mins >= 0 else f"{-mins} min ago"
                return True, f"{e['ccy']} {e['title']} {when}", True
        nxt = [e for e in self.events if e["ccy"] in currencies and e["t"] > now_ts]
        if nxt:
            e = min(nxt, key=lambda x: x["t"])
            hrs = (e["t"] - now_ts) / 3600
            return False, f"next: {e['ccy']} {e['title']} in {hrs:.1f}h", True
        return False, "no high-impact news this week", True
