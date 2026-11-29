"""
Brain - Claude writes a short, plain reason for each trade and a daily summary.
It only READS and EXPLAINS. It never decides or changes a trade - your rules decide.

Needs the environment variable ANTHROPIC_API_KEY (never put the key in a file).
Without a key the bot still works and writes a simple template reason instead.
"""
import json
import os
import threading
import urllib.request

API = "https://api.anthropic.com/v1/messages"


class Brain:
    def __init__(self, enabled=True, model="claude-haiku-5-5", offline=False):
        self.key = os.environ.get("ANTHROPIC_API_KEY", "")
        self.enabled = enabled and bool(self.key) and not offline
        self.model = model
        self.status = "on" if self.enabled else ("off (no ANTHROPIC_API_KEY)" if not self.key else "off")

    @staticmethod
    def template(sig):
        side = "LONG" if sig["side"] == 1 else "SHORT"
        z = sig["zone"]
        return (f"{side} {sig['sym']}: ORB broke {'up' if sig['side'] == 1 else 'down'}, "
                f"price came back to a {'support' if sig['side'] == 1 else 'resistance'} flip zone "
                f"({z['touches']} touches, {z['retests']} retest{'s' if z['retests'] != 1 else ''}). Grade {sig['grade']} "
                f"(score {sig['score']}). Risk {sig['risk_r']:.2f} ATR, target {sig['rr']}R.")

    def explain(self, sig, callback):
        """Calls back with a text reason. Runs in the background so the bot never waits."""
        base = self.template(sig)
        if not self.enabled:
            callback(base)
            return

        def run():
            prompt = ("You are the journal writer of a rule-based trading bot. In 2 short, plain-English "
                      "sentences, explain why this trade was taken, for a trader who is still learning. "
                      "Do not give advice, do not predict, do not add facts that are not in the data.\n\n"
                      f"DATA: {json.dumps(sig, default=str)}")
            try:
                body = json.dumps({"model": self.model, "max_tokens": 160,
                                   "messages": [{"role": "user", "content": prompt}]}).encode()
                req = urllib.request.Request(API, data=body, headers={
                    "content-type": "application/json", "x-api-key": self.key,
                    "anthropic-version": "2023-06-01"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    data = json.loads(r.read().decode())
                txt = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
                callback(txt or base)
            except Exception as ex:
                callback(base + f"  [brain offline: {type(ex).__name__}]")

        threading.Thread(target=run, daemon=True).start()
