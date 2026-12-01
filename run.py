"""
FLIP BOT - start here.

  python run.py --sim          test with a simulated market (no MT5 needed, no money)
  python run.py                connect to MT5 (mode from config.json: paper / demo / live)

Then open  http://127.0.0.1:8765  in your browser to see the dashboard.
Press Ctrl+C to stop.
"""
import argparse
import calendar
import json
import os
import sys
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if sys.version_info < (3, 9):
    sys.exit(f"Python 3.9 or newer is needed - this is Python {sys.version.split()[0]}. "
             "Install Python 3.12 from python.org (README Step 1), or run setup.bat.")

from bot.desk import Desk  # noqa: E402

STATE = {"json": b"{}"}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=os.path.join(HERE, "web"), **kw)

    def do_GET(self):
        if self.path.startswith("/state.json"):
            body = STATE["json"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path in ("/", ""):
            self.path = "/dashboard.html"
        return super().do_GET()

    def log_message(self, *args):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", action="store_true", help="simulated market, no MT5")
    ap.add_argument("--speed", type=float, default=1.0, help="sim: 5-minute bars per second (default 1)")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--steps", type=int, default=0, help="sim: stop after N bars (0 = run forever)")
    ap.add_argument("--no-server", action="store_true")
    args = ap.parse_args()

    with open(args.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    names = [s["name"] for s in cfg["symbols"]]

    if args.sim:
        from bot.broker_sim import SimBroker
        start = calendar.timegm((2026, 11, 16, 0, 0, 0))      # a Monday
        broker = SimBroker(names, start_utc=start)
        print("SIMULATION: random prices for testing - not real market data.")
    else:
        from bot.broker_mt5 import MT5Broker, MT5Error
        try:
            broker = MT5Broker(cfg, {s["name"]: s.get("broker_name", s["name"]) for s in cfg["symbols"]})
        except MT5Error as ex:
            print("ERROR:", ex)
            sys.exit(1)
        for m in broker.missing:
            print(f"WARNING: {m} not found in MT5 - skipped. Fix 'broker_name' in config.json to trade it.")
        cfg["symbols"] = [s for s in cfg["symbols"] if s["name"] in broker.map]
        print(f"MT5 connected. Server time offset: {broker.offset // 3600:+d}h. Mode: {cfg.get('mode', 'paper').upper()}")

    desk = Desk(cfg, broker, sim=args.sim)
    desk.warmup()
    STATE["json"] = json.dumps(desk.state(), default=str).encode()

    if not args.no_server:
        sc = cfg.get("server", {})
        srv = ThreadingHTTPServer((sc.get("host", "127.0.0.1"), int(sc.get("port", 8765))), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print(f"Dashboard: http://{sc.get('host', '127.0.0.1')}:{sc.get('port', 8765)}")

    n = 0
    try:
        while True:
            if args.sim:
                broker.step(5)
            desk.tick()
            STATE["json"] = json.dumps(desk.state(), default=str).encode()
            n += 1
            if args.steps and n >= args.steps:
                break
            time.sleep((1.0 / args.speed) if args.sim else cfg.get("loop_seconds", 3))
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        if not args.sim:
            broker.shutdown()
    return desk


if __name__ == "__main__":
    main()
