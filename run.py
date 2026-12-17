"""Start the hotel operator.  Usage:  python run.py   (start the day on the web page first)"""
import os
import sys
import time

from hotel_agent.agent import HotelAgent
from hotel_agent.api import HotelApi
from hotel_agent import log as L

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env(path):
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main():
    load_env(os.path.join(HERE, ".env"))
    key = os.environ.get("HOTEL_API_KEY")
    if not key:
        sys.exit("Set HOTEL_API_KEY in .env (see .env.example)")
    base = os.environ.get("HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
    api = HotelApi(base, key, max_rps=float(os.environ.get("HOTEL_MAX_RPS", "4")))
    run_id = time.strftime("%Y%m%d-%H%M%S")
    state_dir = os.path.join(HERE, "runs", run_id)
    L.setup(os.path.join(state_dir, "run.log"), clock=lambda: api.hotel_time and str(api.hotel_time)[-8:])
    agent = HotelAgent(api, os.path.join(HERE, "overrides.json"), state_dir,
                       tick=float(os.environ.get("HOTEL_TICK", "1.0")))
    try:
        agent.run()
    except KeyboardInterrupt:
        L.log("stop", "stopped by user")
        agent.save_state()


if __name__ == "__main__":
    main()
