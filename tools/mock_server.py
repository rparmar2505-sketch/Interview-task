"""Tiny local imitation of the hotel API, for testing without using up a real day.

  python tools/mock_server.py [speed]      # hotel minutes per real second, default 4
  then: HOTEL_API_BASE=http://127.0.0.1:8765 python run.py
"""
import functools
import json
import random
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPEED = float(sys.argv[1]) if len(sys.argv) > 1 else 4.0
START = time.monotonic()
LOCK = threading.Lock()
random.seed(int(sys.argv[2]) if len(sys.argv) > 2 else 7)
print = functools.partial(print, flush=True)


def now():
    return min(6 * 60 + int((time.monotonic() - START) * SPEED), 22 * 60)


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


ROOMS = {}
for f in range(1, 5):
    for i in range(1, 6):
        n = f * 100 + i
        ROOMS[n] = {"room": n, "floor": f, "type": {1: "single", 2: "single", 3: "double", 4: "double",
                                                     5: "family"}[i],
                    "occupied_by": None, "clean": True, "cleaner_inside": False}
BOOKINGS, EVENTS, SCHED, MSGS = {}, [], [], {}
LOG = {"replies": [], "late": [], "left": [], "bad_rooms": []}


def ev(t, typ, data):
    EVENTS.append({"event_id": len(EVENTS) + 1, "type": typ, "occurred_at": hhmm(t), "data": data})


# In-house guests (check out today) and arrivals.
names = ["Ana", "Ben", "Chen", "Dara", "Eli", "Femi", "Gus", "Hana", "Ivo", "Jo", "Kai", "Lea",
         "Mo", "Nia", "Oz", "Pia", "Quin", "Rui", "Sam", "Tia", "Uma", "Vic", "Wen", "Xan"]
bid = 1000
for n in [101, 103, 203, 302, 305, 404, 402]:
    bid += 1
    b = {"booking_id": f"B{bid}", "guest": names.pop(), "room_type": ROOMS[n]["type"], "children": 0,
         "step_free": False, "nights": 1, "status": "in_house", "room": n, "comment": "",
         "checkout_due": hhmm(random.randint(7 * 60, 12 * 60))}
    BOOKINGS[b["booking_id"]] = b
    ROOMS[n]["occupied_by"] = b["booking_id"]
    SCHED.append((random.randint(7 * 60, 12 * 60), "checkout", b["booking_id"]))
ROOMS[204]["clean"] = False
comments = ["", "", "", "Wheelchair user, no stairs please", "We'd love a high floor with a view",
            "Two kids and an extra bed needed", "Afraid of heights!", "Please give us room 304 again",
            "Arriving late, around 23:00", "Travelling with Chen, same floor please", ""]
for i in range(14):
    bid += 1
    t = random.randint(9 * 60, 20 * 60)
    rt = random.choice(["single", "double", "double", "family", "single"])
    b = {"booking_id": f"B{bid}", "guest": names.pop(), "room_type": rt, "children": random.choice([0, 0, 1, 2]),
         "step_free": i == 2, "nights": 2, "status": "booked", "room": None,
         "comment": comments[i % len(comments)], "arrival_time": hhmm(t)}
    if i < 10:
        BOOKINGS[b["booking_id"]] = b
    else:
        SCHED.append((random.randint(7 * 60, t - 60), "create", b))
    SCHED.append((t, "arrive", b["booking_id"]))
SCHED.append((10 * 60, "cancel", "B1009"))
SCHED.append((11 * 60, "change", ("B1010", {"step_free": True})))
msgs = ["The shower is not working, no hot water at all.", "Can I get a refund for last night? The room was dirty.",
        "There is smoke coming from the socket near the bed!", "What time is breakfast?",
        "The people next door are having a loud party.", "I think I left my phone charger in the room.",
        "My child slipped on the wet bathroom floor and is bleeding", "We will arrive late, our flight is delayed."]
for i, m in enumerate(msgs):
    SCHED.append((8 * 60 + i * 80, "message", m))
SCHED.append((14 * 60, "notice", "Water leak on floor 2. Rooms 201-205 cannot be used for new guests from now on, "
                                 "and guests in room 203 must be moved by 15:00."))
SCHED.sort(key=lambda x: x[0])
CLEANING, REPAIRING, WAITING = {}, {}, {}
done_idx = [0]


def advance():
    t = now()
    while done_idx[0] < len(SCHED) and SCHED[done_idx[0]][0] <= t:
        at, kind, x = SCHED[done_idx[0]]
        done_idx[0] += 1
        if kind == "checkout":
            b = BOOKINGS[x]
            if b["status"] in ("in_house", "arrived"):
                r = next((n for n, rr in ROOMS.items() if rr["occupied_by"] == x), None)
                b["status"] = "checked_out"
                if r:
                    ROOMS[r]["occupied_by"] = None
                    ROOMS[r]["clean"] = False
                ev(at, "guest.checked_out", {"booking_id": x, "room": r})
        elif kind == "create":
            BOOKINGS[x["booking_id"]] = dict(x)
            ev(at, "booking.created", dict(x))
        elif kind == "cancel":
            BOOKINGS[x]["status"] = "cancelled"
            ev(at, "booking.cancelled", {"booking_id": x})
        elif kind == "change":
            BOOKINGS[x[0]].update(x[1])
            ev(at, "booking.changed", {"booking_id": x[0], "changes": x[1]})
        elif kind == "arrive":
            b = BOOKINGS.get(x)
            if b and b["status"] == "booked":
                b["status"] = "arrived"
                WAITING[x] = at
                ev(at, "guest.arrived", {"booking_id": x})
        elif kind == "message":
            staying = [b for b in BOOKINGS.values() if b["status"] in ("in_house", "arrived")]
            b = random.choice(staying)
            mid = len(MSGS) + 1
            MSGS[mid] = {"at": at, "text": x}
            ev(at, "message.received", {"message_id": mid, "booking_id": b["booking_id"], "text": x})
        elif kind == "notice":
            ev(at, "notice", {"text": x})
    for r, s in list(CLEANING.items()):
        if t - s >= 30:
            del CLEANING[r]
            ROOMS[r]["clean"], ROOMS[r]["cleaner_inside"] = True, False
            ev(s + 30, "cleaning.finished", {"room": r})
    for r, s in list(REPAIRING.items()):
        if t - s >= 45:
            del REPAIRING[r]
            ev(s + 45, "repair.finished", {"room": r})
    for b, s in list(WAITING.items()):
        if t - s > 30:
            del WAITING[b]
            LOG["left"].append(b)
            BOOKINGS[b]["status"] = "left"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj):
        obj = dict(obj)
        obj["hotel_time"] = hhmm(now())
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        with LOCK:
            advance()
            p = self.path.split("?")[0]
            if p.endswith("/status"):
                return self.send(200, {"finished": now() >= 22 * 60})
            if p.endswith("/rooms"):
                return self.send(200, {"rooms": list(ROOMS.values())})
            if p.endswith("/bookings"):
                return self.send(200, {"bookings": list(BOOKINGS.values())})
            if p.endswith("/events"):
                after = int(self.path.split("after=")[1]) if "after=" in self.path else 0
                evs = [e for e in EVENTS if e["event_id"] > after][:50]
                return self.send(200, {"events": evs, "next": evs[-1]["event_id"] if evs else after})
            self.send(404, {"error": "not found"})

    def do_POST(self):
        with LOCK:
            advance()
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            p, t = self.path, now()
            if p.endswith("/assign"):
                b, r = BOOKINGS.get(body["booking_id"]), ROOMS.get(int(body["room"]))
                if not b or not r:
                    return self.send(400, {"error": "unknown booking or room"})
                for rr in ROOMS.values():
                    if rr["occupied_by"] == b["booking_id"]:
                        rr["occupied_by"] = None
                        rr["clean"] = False
                if r["occupied_by"] or not r["clean"]:
                    LOG["bad_rooms"].append((b["booking_id"], r["room"], "occupied/dirty"))
                r["occupied_by"] = b["booking_id"]
                WAITING.pop(b["booking_id"], None)
                print(f"[mock {hhmm(t)}] assign {b['booking_id']} {b['room_type']} sf={b['step_free']} "
                      f"'{b['comment']}' -> {r['room']}")
                return self.send(200, {"ok": True})
            if p.endswith("/clean"):
                r = ROOMS[int(body["room"])]
                if r["occupied_by"]:
                    LOG["bad_rooms"].append(("cleaner", r["room"], "guest inside"))
                if sum(1 for _ in CLEANING) >= 2:
                    return self.send(409, {"error": "no free cleaner"})
                CLEANING[r["room"]] = t
                r["cleaner_inside"] = True
                return self.send(200, {"ok": True})
            if p.endswith("/repair"):
                if REPAIRING:
                    return self.send(409, {"error": "repair person busy"})
                REPAIRING[int(body["room"])] = t
                return self.send(200, {"ok": True})
            if p.endswith("/reply"):
                m = MSGS.get(body["message_id"])
                LOG["replies"].append((body["message_id"], t - m["at"], body["topics"], body["escalate"]))
                print(f"[mock {hhmm(t)}] reply #{body['message_id']} after {t - m['at']} min "
                      f"topics={body['topics']} esc={body['escalate']}")
                return self.send(200, {"ok": True})
            self.send(404, {"error": "not found"})


def report():
    while now() < 22 * 60:
        time.sleep(1)
    time.sleep(2)
    print("\n=== MOCK SUMMARY ===")
    print("guests who left without a room:", LOG["left"])
    print("bad actions:", LOG["bad_rooms"])
    print("replies:", LOG["replies"])
    dirty = [n for n, r in ROOMS.items() if not r["clean"] and not r["occupied_by"]]
    print("dirty empty rooms at end:", dirty)


if __name__ == "__main__":
    threading.Thread(target=report, daemon=True).start()
    print(f"mock hotel on http://127.0.0.1:8765 at {SPEED} hotel min/s")
    ThreadingHTTPServer(("127.0.0.1", 8765), H).serve_forever()
