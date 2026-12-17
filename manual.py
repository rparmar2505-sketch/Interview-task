"""Call the hotel API by hand while the day runs.

  python manual.py status | rooms | bookings | events [after]
  python manual.py assign <booking_id> <room>
  python manual.py clean <room>
  python manual.py repair <room>
  python manual.py reply <message_id> "<text>" <topic,topic> <true|false>
"""
import json
import os
import sys

from hotel_agent.api import HotelApi, ApiError
from run import load_env, HERE


def num(x):
    return int(x) if x.isdigit() else x


def main(argv):
    load_env(os.path.join(HERE, ".env"))
    api = HotelApi(os.environ.get("HOTEL_API_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1"),
                   os.environ["HOTEL_API_KEY"], max_rps=2)
    if not argv:
        print(__doc__)
        return
    cmd, a = argv[0], argv[1:]
    try:
        if cmd in ("status", "rooms", "bookings"):
            out = getattr(api, cmd)()
        elif cmd == "events":
            out = api.events(a[0] if a else 0)
        elif cmd == "assign":
            out = api.assign(num(a[0]), num(a[1]))
        elif cmd == "clean":
            out = api.clean(num(a[0]))
        elif cmd == "repair":
            out = api.repair(num(a[0]))
        elif cmd == "reply":
            out = api.reply(num(a[0]), a[1], a[2].split(","), a[3].lower() == "true")
        else:
            print(__doc__)
            return
    except ApiError as e:
        out = {"status": e.status, "error": e.body}
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
