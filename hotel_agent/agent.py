"""The hotel operator: reads the event stream, keeps a model of the hotel,
and decides what to do every tick."""
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from . import understanding as U
from .api import ApiError
from .log import banner, log

SIZE = U.TYPE_SIZE
CLEAN_MINUTES = 30
REPAIR_MINUTES = 45
GUEST_PATIENCE = 30
CLEAN_DEADLINE = 240


def hhmm_to_min(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    m = re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?\s*([ap]\.?m\.?)?", str(value), re.I)
    if not m:
        m2 = re.search(r"\b(\d{1,2})\s*([ap]\.?m\.?)", str(value), re.I)
        if not m2:
            return None
        h, mi, ap = int(m2.group(1)), 0, m2.group(2)
    else:
        h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    if ap:
        ap = ap.lower()[0]
        if ap == "p" and h < 12:
            h += 12
        if ap == "a" and h == 12:
            h = 0
    return h * 60 + mi


def min_to_hhmm(m):
    return "--:--" if m is None else f"{int(m) // 60:02d}:{int(m) % 60:02d}"


def room_type_of(room):
    last = str(room)[-1]
    return {"1": "single", "2": "single", "3": "double", "4": "double", "5": "family"}.get(last)


def floor_of(room):
    s = re.sub(r"\D", "", str(room))
    return int(s[0]) if s else None


def as_list(payload, key):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in (key, "items", "data", "results"):
            if isinstance(payload.get(k), list):
                return payload[k]
    return []


class HotelAgent:
    def __init__(self, api, overrides_path, state_dir, tick=1.0):
        self.api = api
        self.overrides_path = overrides_path
        self.state_dir = state_dir
        self.tick = tick
        self.pool = ThreadPoolExecutor(max_workers=4)

        self.rooms = {}            # "304" -> room dict (latest /rooms)
        self.room_raw = {}         # "304" -> value to send back to the API
        self.report = {}           # booking id -> row from /bookings
        self.ev = {}               # booking id -> fields learnt from events
        self.bid_raw = {}          # booking id -> value to send back
        self.arrived = {}          # booking id -> hotel minute of arrival
        self.checked_out = set()
        self.cancelled = set()
        self.assigned = {}         # booking id -> room key (our view)
        self.prefs = {}            # booking id -> parsed comment prefs
        self.prefs_comment = {}    # booking id -> comment the prefs were made from
        self.prefs_jobs = {}

        self.msg_jobs = {}         # message id -> (future, message, submitted wall time)
        self.replied = set()
        self.messages = {}

        self.cleaning = {}         # room -> hotel minute we sent the cleaner
        self.dirty_since = {}      # room -> hotel minute it became dirty
        self.broken = {}           # room -> {"since", "safety"}
        self.repair_room = None
        self.repair_started = None
        self.repair_failed_at = {}
        self.repaired_at = {}

        self.blocked_rooms = set()
        self.blocked_floors = set()
        self.keep_free = set()
        self.evacuate = set()      # rooms whose guests must be moved
        self.manual_evacuate = set()
        self.max_cleaners = 2
        self.child_max_floor = 0       # 0 = no limit; notice may limit families to low floors
        self.repair_available = True
        self.notices = []
        self.notice_jobs = []
        self.done_manual = set()
        self.our_assignments = set()   # bookings we placed ourselves
        self.verified = set()
        self.arrived_today = set()      # arrived via event during this run
        self.last_wait_log = {}

        self.cursor = 0
        self.replaying = False         # True while catching up on old events at startup
        self.release_at = {}           # room -> hotel minute when a notice hold ends
        self.seen_events = set()
        self.finished = False
        self.last_rooms = 0
        self.last_bookings = 0
        self.last_status = 0
        self.last_save = 0
        self.stats = {"assigned": 0, "moved": 0, "cleaned": 0, "repairs": 0, "replies": 0,
                      "escalated": 0, "errors": 0}

    # ----------------------------------------------------------- helpers ---
    @property
    def now(self):
        return hhmm_to_min(self.api.hotel_time) or 0

    def booking(self, bid):
        b = dict(self.report.get(bid, {}))
        b.update(self.ev.get(bid, {}))
        return b

    def all_bids(self):
        return set(self.report) | set(self.ev)

    def key_bid(self, raw):
        k = str(raw)
        self.bid_raw.setdefault(k, raw)
        return k

    def occupant(self, room_key):
        """Booking id (or 'unknown') of whoever is in the room, else None."""
        r = self.rooms.get(room_key, {})
        occ = r.get("occupied_by")
        if occ:
            if isinstance(occ, dict):
                occ = occ.get("booking_id") or occ.get("guest")
            k = str(occ)
            if k in self.all_bids():
                return k
            for bid in self.all_bids():  # might be a guest name
                if str(self.booking(bid).get("guest", "")).strip().lower() == k.strip().lower() \
                        and bid not in self.checked_out:
                    return bid
            return "unknown:" + k
        for bid, rk in self.assigned.items():
            if rk == room_key and bid not in self.checked_out and bid not in self.cancelled:
                return bid
        return None

    def room_of(self, bid):
        if bid in self.assigned:
            return self.assigned[bid]
        for rk in self.rooms:
            occ = self.rooms[rk].get("occupied_by")
            if occ is not None and (str(occ) == bid or str(occ).lower() == str(
                    self.booking(bid).get("guest", "")).lower()):
                return rk
        return None

    def is_clean(self, rk):
        return bool(self.rooms.get(rk, {}).get("clean"))

    def cleaner_inside(self, rk):
        return bool(self.rooms.get(rk, {}).get("cleaner_inside")) or rk in self.cleaning

    def needed_size(self, b, prefs, strict=True):
        size = SIZE.get(str(b.get("room_type", "")).lower(), 1)
        if strict and prefs.get("min_room_type"):
            size = max(size, SIZE.get(prefs["min_room_type"], 1))
        return size

    def is_step_free(self, b, prefs):
        return bool(b.get("step_free")) or bool(prefs.get("step_free"))

    def get_prefs(self, bid):
        b = self.booking(bid)
        comment = b.get("comment") or ""
        if self.prefs_comment.get(bid) != comment or bid not in self.prefs:
            self.prefs[bid] = U.parse_comment_rules(comment, b.get("children") or 0, b.get("room_type") or "")
            self.prefs_comment[bid] = comment
            if comment and U.ai_available() and bid not in self.prefs_jobs:
                self.prefs_jobs[bid] = (self.pool.submit(U.parse_comment, comment, b), comment)
        job = self.prefs_jobs.get(bid)
        if job and job[0].done():
            fut, comment_used = self.prefs_jobs.pop(bid)
            try:
                if comment_used == comment:
                    self.prefs[bid] = fut.result()
                    log("comment", f"{bid} {b.get('guest')}: '{comment}' -> {self._fmt_prefs(self.prefs[bid])}")
            except Exception as e:
                log("ai", f"prefs job failed {e}")
        return self.prefs[bid]

    @staticmethod
    def _fmt_prefs(p):
        keys = ["step_free", "required_floor", "avoid_floors", "preferred_floors", "min_room_type",
                "required_room", "avoid_rooms", "near_guest"]
        return {k: p[k] for k in keys if p.get(k)} or "no room impact"

    # ------------------------------------------------------------- sync ---
    def refresh_rooms(self):
        rows = as_list(self.api.rooms(), "rooms")
        if not rows:
            return
        fresh = {}
        for r in rows:
            raw = r.get("room", r.get("number", r.get("id")))
            k = str(raw)
            self.room_raw[k] = raw
            r.setdefault("floor", floor_of(k))
            want = room_type_of(k)
            if r.get("type") and want and str(r["type"]).lower() != want:
                log("warn", f"room {k}: API says type {r['type']}, number rule says {want}; using {want}")
            r["rtype"] = want or str(r.get("type", "single")).lower()
            fresh[k] = r
            if not r.get("clean") and not r.get("occupied_by") and k not in self.dirty_since:
                self.dirty_since[k] = self.now
            if r.get("clean"):
                self.dirty_since.pop(k, None)
                if k in self.cleaning and not r.get("cleaner_inside"):
                    self.cleaning.pop(k, None)
        self.rooms = fresh
        # Confirm or drop our own assignment memory against reality.
        for bid, rk in list(self.assigned.items()):
            if bid in self.checked_out or bid in self.cancelled:
                self.assigned.pop(bid, None)
        self.last_rooms = time.monotonic()

    def refresh_bookings(self):
        rows = as_list(self.api.bookings(), "bookings")
        for row in rows:
            bid = self.key_bid(row.get("booking_id", row.get("id")))
            self.report[bid] = row
            st = str(row.get("status", "")).lower()
            if "cancel" in st:
                self.cancelled.add(bid)
            elif st in ("arrived", "checked_in", "in_house", "staying", "checked-in"):
                self.arrived.setdefault(bid, hhmm_to_min(row.get("arrival_time")) or self.now)
            elif "out" in st or st in ("departed", "left", "no_show", "gone"):
                self.checked_out.add(bid)
            if row.get("room") and bid not in self.assigned and st not in ("", "booked", "confirmed",
                                                                           "expected", "pending",
                                                                           "reserved", "upcoming"):
                self.assigned.setdefault(bid, str(row["room"]))
        self.last_bookings = time.monotonic()

    def poll_events(self):
        for _ in range(10):  # up to 500 events per tick
            resp = self.api.events(self.cursor)
            events = as_list(resp, "events")
            for ev in events:
                eid = ev.get("event_id")
                if eid is not None and eid in self.seen_events:
                    continue
                self.seen_events.add(eid)
                try:
                    self.handle_event(ev)
                except Exception as e:
                    self.stats["errors"] += 1
                    log("error", f"event {ev} failed: {e!r}")
            nxt = resp.get("next") if isinstance(resp, dict) else None
            if nxt is None and isinstance(resp, dict):
                nxt = resp.get("next_after", resp.get("cursor"))
            if nxt is None and events:
                nxt = events[-1].get("event_id", self.cursor)
            if nxt is not None:
                self.cursor = nxt
            if len(events) < 50:
                break

    # ----------------------------------------------------------- events ---
    def handle_event(self, ev):
        typ = ev.get("type", "")
        data = ev.get("data") or {}
        at = hhmm_to_min(ev.get("occurred_at")) or self.now
        bid = self.key_bid(data["booking_id"]) if data.get("booking_id") is not None else None

        if typ == "booking.created":
            b = data.get("booking") if isinstance(data.get("booking"), dict) else data
            bid = self.key_bid(b.get("booking_id", bid))
            self.ev.setdefault(bid, {}).update(b)
            p = self.get_prefs(bid)
            log("booking", f"new {bid} {b.get('guest')} {b.get('room_type')} step_free={b.get('step_free')} "
                           f"children={b.get('children')} arr={b.get('arrival_time')} comment={b.get('comment')!r}"
                           + (f" -> {self._fmt_prefs(p)}" if b.get("comment") else ""))
        elif typ == "booking.changed":
            changes = data.get("changes") or data.get("changed") or data.get("what_changed")
            upd = {}
            if isinstance(changes, dict):
                for k, v in changes.items():
                    upd[k] = v.get("new", v.get("to", v)) if isinstance(v, dict) and (
                        "new" in v or "to" in v) else v
            elif data.get("field"):
                upd[data["field"]] = data.get("new", data.get("value", data.get("to")))
            else:
                upd = {k: v for k, v in data.items() if k not in ("booking_id", "changes", "changed")}
            self.ev.setdefault(bid, {}).update(upd)
            log("booking", f"changed {bid}: {upd}")
            if "comment" in upd:
                self.get_prefs(bid)
            self.recheck_staying_guest(bid)
        elif typ == "booking.cancelled":
            self.cancelled.add(bid)
            rk = self.assigned.pop(bid, None)
            log("booking", f"cancelled {bid}" + (f" (released room {rk})" if rk else ""))
        elif typ == "guest.arrived":
            self.arrived[bid] = at
            self.arrived_today.add(bid)
            self.get_prefs(bid)
            b = self.booking(bid)
            log("arrive", f"{bid} {b.get('guest')} arrived ({b.get('room_type')}, step_free={b.get('step_free')})")
        elif typ == "guest.checked_out":
            self.checked_out.add(bid)
            rk = str(data.get("room")) if data.get("room") is not None else self.assigned.get(bid)
            self.assigned.pop(bid, None)
            if rk:
                self.dirty_since[rk] = at
                if rk in self.rooms and not self.replaying:
                    self.rooms[rk]["clean"] = False
                    self.rooms[rk]["occupied_by"] = None
            log("depart", f"{bid} checked out of {rk}; room dirty, clean by {min_to_hhmm(at + CLEAN_DEADLINE)}")
        elif typ == "message.received":
            mid = data.get("message_id")
            msg = {"message_id": mid, "booking_id": bid, "text": data.get("text", ""), "at": at}
            self.messages[str(mid)] = msg
            msg["replayed"] = self.replaying
            if str(mid) not in self.replied and str(mid) not in self.msg_jobs:
                b = self.booking(bid) if bid else {}
                rk = self.room_of(bid) if bid else None
                fut = self.pool.submit(U.classify_message, msg["text"], b.get("guest"), rk)
                self.msg_jobs[str(mid)] = (fut, msg, time.monotonic())
            log("message", f"#{mid} from {bid} ({self.booking(bid).get('guest') if bid else '?'}): {msg['text']!r}")
        elif typ == "cleaning.finished":
            rk = str(data.get("room"))
            self.cleaning.pop(rk, None)
            self.dirty_since.pop(rk, None)
            if rk in self.rooms and not self.replaying:
                self.rooms[rk]["clean"] = True
                self.rooms[rk]["cleaner_inside"] = False
            self.stats["cleaned"] += 1
            log("clean", f"room {rk} is clean")
        elif typ == "repair.finished":
            rk = str(data.get("room"))
            self.broken.pop(rk, None)
            self.repaired_at[rk] = at
            if self.repair_room == rk:
                self.repair_room = None
            log("repair", f"room {rk} repaired")
        elif typ == "notice":
            self.handle_notice(data.get("text") or json.dumps(data), at)
        else:
            log("event", f"unhandled {typ}: {data}")

    # ----------------------------------------------------------- notice ---
    def handle_notice(self, text, at):
        banner(f"NOTICE at {min_to_hhmm(at)}: {text}")
        os.makedirs(self.state_dir, exist_ok=True)
        with open(os.path.join(self.state_dir, "notices.txt"), "a", encoding="utf-8") as f:
            f.write(f"[{min_to_hhmm(at)}] {text}\n")
        plan = U.parse_notice_rules(text)
        self.apply_notice(plan, "rules")
        self.notices.append({"text": text, "at": at, "plan": plan})
        if U.ai_available():
            self.notice_jobs.append(self.pool.submit(U.parse_notice, text))

    def apply_notice(self, plan, source):
        log("notice", f"plan ({source}): {plan}")
        self.blocked_rooms |= {str(r) for r in plan.get("block_rooms", [])}
        self.blocked_floors |= {int(f) for f in plan.get("block_floors", []) if f}
        self.keep_free |= {str(r) for r in plan.get("keep_rooms_free", [])}
        rel = hhmm_to_min(plan.get("release_at"))
        if rel:
            for r in plan.get("keep_rooms_free", []) + plan.get("block_rooms", []):
                self.release_at[str(r)] = rel
            log("notice", f"rooms held until {min_to_hhmm(rel)}")
        ev_rooms = {str(r) for r in plan.get("evacuate_rooms", [])}
        if plan.get("move_guests_out") and not ev_rooms:
            ev_rooms = {rk for rk in self.rooms
                        if rk in self.blocked_rooms or floor_of(rk) in self.blocked_floors}
        if source == "ai" and plan.get("move_guests_out") is not None:
            self.evacuate = {rk for rk in self.evacuate if rk in ev_rooms or rk in self.manual_evacuate}
        self.evacuate |= ev_rooms
        if ev_rooms:
            log("notice", f"guests to move out of: {sorted(ev_rooms)}")
        if plan.get("cleaners_available", -1) >= 0:
            self.max_cleaners = int(plan["cleaners_available"])
        if plan.get("repair_available") is False:
            self.repair_available = False
        if plan.get("max_requests_per_second"):
            self.api.set_rate(min(float(plan["max_requests_per_second"]) * 0.8,
                                  float(plan["max_requests_per_second"]) - 0.2))
            log("notice", f"API rate now {self.api.max_rps:.2f}/s")
        for r in plan.get("repair_rooms", []):
            self.broken.setdefault(str(r), {"since": self.now, "safety": True})
        for r in plan.get("clean_rooms_first", []):
            self.dirty_since.setdefault(str(r), self.now - CLEAN_DEADLINE)
        if plan.get("other_actions"):
            banner(f"OPERATOR ACTION NEEDED: {plan['other_actions']}  (deadline {plan.get('deadline')})")

    def release_holds(self):
        for rk, t in list(self.release_at.items()):
            if self.now >= t:
                self.release_at.pop(rk)
                self.keep_free.discard(rk); self.blocked_rooms.discard(rk); self.evacuate.discard(rk)
                log("notice", f"hold on room {rk} ended at {min_to_hhmm(t)}; room back in use")

    def load_overrides(self):
        try:
            with open(self.overrides_path, encoding="utf-8") as f:
                o = json.load(f)
        except FileNotFoundError:
            return
        except ValueError as e:
            log("warn", f"overrides.json is not valid JSON: {e}")
            return
        self.blocked_rooms |= {str(r) for r in o.get("blocked_rooms", [])}
        self.blocked_floors |= {int(f) for f in o.get("blocked_floors", [])}
        self.keep_free |= {str(r) for r in o.get("keep_free_rooms", [])}
        self.manual_evacuate = {str(r) for r in o.get("evacuate_rooms", [])}
        self.evacuate |= self.manual_evacuate
        for r in o.get("unblock_rooms", []):
            self.blocked_rooms.discard(str(r)); self.keep_free.discard(str(r)); self.evacuate.discard(str(r))
        for f in o.get("unblock_floors", []):
            self.blocked_floors.discard(int(f))
        if "child_max_floor" in o and int(o["child_max_floor"]) != self.child_max_floor:
            self.child_max_floor = int(o["child_max_floor"])
            log("notice", f"guests with children only on floors <= {self.child_max_floor}")
        if self.child_max_floor:
            for rk in self.rooms:
                occ = self.occupant(rk)
                if occ and not occ.startswith("unknown:") and occ not in self.checked_out \
                        and floor_of(rk) > self.child_max_floor and self.has_children(occ) \
                        and rk not in self.evacuate:
                    self.evacuate.add(rk)
                    log("notice", f"room {rk}: {occ} has children above floor {self.child_max_floor}; moving")
        if "max_cleaners" in o:
            self.max_cleaners = int(o["max_cleaners"])
        if "repair_available" in o:
            self.repair_available = bool(o["repair_available"])
        if o.get("max_rps"):
            self.api.set_rate(float(o["max_rps"]))
        for cmd in o.get("manual_assign", []):
            key = f"{cmd.get('booking_id')}->{cmd.get('room')}"
            if key in self.done_manual:
                continue
            self.done_manual.add(key)
            bid = self.key_bid(cmd["booking_id"])
            self.do_assign(bid, str(cmd["room"]), "manual override")

    # ------------------------------------------------------ room choice ---
    def room_usable(self, rk):
        return (rk not in self.blocked_rooms and floor_of(rk) not in self.blocked_floors
                and rk not in self.keep_free)

    def fits(self, bid, rk, level):
        """level 0: booking + comment; 1: booking only (comment wishes relaxed)."""
        b, p = self.booking(bid), self.get_prefs(bid)
        r = self.rooms[rk]
        if SIZE.get(r["rtype"], 1) < self.needed_size(b, p, strict=(level == 0)):
            return False
        if self.is_step_free(b, p) and floor_of(rk) != 1:
            return False
        if self.child_max_floor and self.has_children(bid) and floor_of(rk) > self.child_max_floor:
            return False
        if level == 0:
            if p.get("required_floor") and floor_of(rk) != int(p["required_floor"]):
                return False
            if p.get("required_room") and str(p["required_room"]) in self.rooms \
                    and rk != str(p["required_room"]) and self.room_free_for(str(p["required_room"]), bid):
                return False
            if rk in {str(x) for x in p.get("avoid_rooms", [])}:
                return False
            if floor_of(rk) in set(p.get("avoid_floors", [])):
                return False
        return True

    def has_children(self, bid):
        b = self.booking(bid)
        try:
            if int(b.get("children") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
        text = " ".join([str(b.get("comment") or "")] + [m["text"] for m in self.messages.values()
                                                       if m.get("booking_id") == bid])
        return bool(re.search(r"\b(child|children|kid|kids|baby|babies|toddler|infant|son|daughter|"
                              r"pram|stroller|buggy)\b", text, re.I))

    def room_free_for(self, rk, bid=None):
        occ = self.occupant(rk)
        return occ is None or occ == bid

    def room_ready(self, rk, bid=None):
        return (self.room_free_for(rk, bid) and self.is_clean(rk) and not self.cleaner_inside(rk)
                and rk not in self.broken and self.room_usable(rk))

    def upcoming(self, horizon=180):
        out = []
        for bid in self.all_bids():
            if bid in self.arrived or bid in self.cancelled or bid in self.checked_out:
                continue
            b = self.booking(bid)
            t = hhmm_to_min(b.get("arrival_time"))
            if t is not None and self.now - 60 <= t <= self.now + horizon:
                out.append(bid)
        return out

    def score(self, bid, rk, level):
        b, p = self.booking(bid), self.get_prefs(bid)
        floor = floor_of(rk)
        need = self.needed_size(b, p, strict=(level == 0))
        s = (SIZE.get(self.rooms[rk]["rtype"], 1) - need) * 10
        up = [self.booking(x) for x in self.upcoming()]
        if self.child_max_floor and not self.has_children(bid) and floor <= self.child_max_floor:
            s += 8  # keep low floors for families while the lift is limited
        if floor == 1 and not self.is_step_free(b, p):
            s += 5 + 6 * sum(1 for x in up if x.get("step_free"))
        if self.rooms[rk]["rtype"] == "family" and need < 3:
            s += 4 * sum(1 for x in up if str(x.get("room_type")).lower() == "family")
        pf = p.get("preferred_floors") or []
        if pf:
            s += pf.index(floor) * 2 if floor in pf else 12
        if level > 0 and floor in set(p.get("avoid_floors", [])):
            s += 25
        if p.get("required_room") and rk == str(p["required_room"]):
            s -= 40
        if level > 0 and p.get("required_floor") and floor == int(p["required_floor"]):
            s -= 15
        if p.get("near_guest"):
            for ob in self.all_bids():
                g = str(self.booking(ob).get("guest", ""))
                orr = self.room_of(ob)
                if orr and p["near_guest"].lower() in g.lower():
                    s += abs(int(orr) - int(rk)) / 10 if orr.isdigit() and rk.isdigit() else 0
                    s -= 8 if floor_of(orr) == floor else 0
        if (b.get("children") or 0) and SIZE.get(self.rooms[rk]["rtype"], 1) < 2:
            s += 6
        return s

    def choose_room(self, bid, exclude=()):
        for level in (0, 1):
            cands = [rk for rk in self.rooms
                     if rk not in exclude and self.room_ready(rk, bid) and self.fits(bid, rk, level)]
            if cands:
                cands.sort(key=lambda rk: (self.score(bid, rk, level), rk))
                return cands[0], level
        return None, None

    def do_assign(self, bid, rk, why):
        try:
            self.api.assign(self.bid_raw.get(bid, bid), self.room_raw.get(rk, int(rk) if rk.isdigit() else rk))
        except ApiError as e:
            self.last_rooms = 0  # force a room refresh
            already = e.status == 409 and "already" in str(e.body).lower()
            if not already:
                self.stats["errors"] += 1
                log("error", f"assign {bid} -> {rk} failed: {e}")
                return False
            log("assign", f"{bid} -> {rk}: server says already done ({e.body})")
        old = self.assigned.get(bid)
        self.assigned[bid] = rk
        self.our_assignments.add(bid)
        if rk in self.rooms:
            self.rooms[rk]["occupied_by"] = self.bid_raw.get(bid, bid)
        if old and old != rk:
            self.stats["moved"] += 1
            if old in self.rooms:
                self.rooms[old]["occupied_by"] = None
        else:
            self.stats["assigned"] += 1
        b = self.booking(bid)
        log("assign", f"{bid} {b.get('guest')} -> room {rk} ({self.rooms.get(rk, {}).get('rtype')}, floor "
                      f"{floor_of(rk)}) [{why}]")
        return True

    # --------------------------------------------------------- decisions ---
    def waiting_guests(self):
        out = []
        for bid, t in self.arrived.items():
            if bid in self.checked_out or bid in self.cancelled:
                continue
            if self.room_of(bid):
                continue
            out.append((t, bid))
        out.sort()
        return [bid for _, bid in out]

    def verify_placed_guests(self):
        """Guests the old system put in a room themselves: make sure it suits them."""
        for bid in list(self.arrived):
            if bid not in self.arrived_today or bid in self.verified or bid in self.checked_out \
                    or bid in self.cancelled:
                continue
            rk = self.room_of(bid)
            if not rk or rk not in self.rooms:
                continue
            self.verified.add(bid)
            if bid in self.our_assignments:
                continue
            if not self.fits(bid, rk, 1):
                new, _ = self.choose_room(bid, exclude={rk})
                if new:
                    self.do_assign(bid, new, f"system had put guest in unsuitable room {rk}")
                else:
                    log("warn", f"{bid} is in unsuitable room {rk}; no better room ready yet")
                    self.verified.discard(bid)

    def assign_waiting(self):
        taken = set()
        for bid in self.waiting_guests():
            b = self.booking(bid)
            pre = str(b["room"]) if b.get("room") else None
            if pre and pre in self.rooms and pre not in taken and self.room_ready(pre, bid) \
                    and self.fits(bid, pre, 0):
                if self.do_assign(bid, pre, "booking's own room is ready and suitable"):
                    taken.add(pre)
                continue
            rk, level = self.choose_room(bid, exclude=taken)
            if rk:
                why = "fits booking + comment" if level == 0 else "comment wish not possible; fits booking"
                if self.do_assign(bid, rk, why):
                    taken.add(rk)
            else:
                waited = self.now - self.arrived[bid]
                if time.monotonic() - self.last_wait_log.get(bid, 0) > 10:
                    self.last_wait_log[bid] = time.monotonic()
                    log("wait", f"{bid} {b.get('guest')} waiting {waited} min, no ready room "
                                f"({b.get('room_type')}, step_free={b.get('step_free')})")

    def recheck_staying_guest(self, bid):
        rk = self.room_of(bid)
        if not rk or bid not in self.arrived or bid in self.checked_out or rk not in self.rooms:
            return
        if not self.fits(bid, rk, 1):
            new, _ = self.choose_room(bid)
            if new:
                self.do_assign(bid, new, f"booking changed; room {rk} no longer suitable")
            else:
                log("wait", f"{bid} needs a move from {rk} but no suitable room is ready yet")
                self.evacuate.add(rk)

    def do_evacuations(self):
        for rk in sorted(self.evacuate):
            bid = self.occupant(rk)
            if not bid or bid.startswith("unknown:"):
                if bid is None:
                    self.evacuate.discard(rk)
                continue
            if bid in self.checked_out:
                self.evacuate.discard(rk)
                continue
            new, _ = self.choose_room(bid, exclude={rk})
            if new and self.do_assign(bid, new, f"moved out of {rk} because of the notice"):
                self.evacuate.discard(rk)

    def clean_rooms(self):
        busy = {rk for rk, r in self.rooms.items() if r.get("cleaner_inside")} | set(self.cleaning)
        # Forget our own cleaning jobs that should long be over.
        for rk, t in list(self.cleaning.items()):
            if self.now - t > CLEAN_MINUTES + 30:
                self.cleaning.pop(rk, None)
        free = self.max_cleaners - len(busy)
        if free <= 0:
            return
        waiting = [self.booking(b) | {"_bid": b} for b in self.waiting_guests()]
        up = self.upcoming(240)
        cands = []
        for rk, r in self.rooms.items():
            if r.get("clean") or rk in busy or self.occupant(rk) is not None:
                continue
            prio = 0
            # A waiting guest who could use this room (and has nothing else ready).
            for w in waiting:
                if self.fits(w["_bid"], rk, 1):
                    prio += 1000 + (self.now - self.arrived.get(w["_bid"], self.now)) * 10
                    if self.fits(w["_bid"], rk, 0):
                        prio += 100
            for ub in up:
                if self.fits(ub, rk, 1):
                    prio += 50
            age = self.now - self.dirty_since.get(rk, self.now)
            prio += age  # older dirt first, to meet the 4-hour rule
            if age > CLEAN_DEADLINE - 60:
                prio += 500
            if not self.room_usable(rk):
                prio -= 300
            cands.append((prio, rk))
        cands.sort(reverse=True)
        for prio, rk in cands[:free]:
            try:
                self.api.clean(self.room_raw.get(rk, rk))
                self.cleaning[rk] = self.now
                self.rooms[rk]["cleaner_inside"] = True
                log("clean", f"cleaner sent to {rk} (priority {prio})")
            except ApiError as e:
                self.last_rooms = 0
                if e.status == 409 and "already" in str(e.body).lower():
                    self.cleaning[rk] = self.now  # an earlier timed-out call did go through
                    log("clean", f"cleaner already in {rk} (earlier call went through)")
                    continue
                self.stats["errors"] += 1
                log("error", f"clean {rk} failed: {e}")

    def do_repairs(self):
        if not self.repair_available or not self.broken:
            return
        if self.repair_room and self.now - (self.repair_started or 0) < REPAIR_MINUTES + 15:
            return
        order = sorted(self.broken.items(), key=lambda kv: (not kv[1].get("safety"), kv[1]["since"]))
        for rk, info in order:
            if self.now - self.repair_failed_at.get(rk, -999) < 5:
                continue
            try:
                self.api.repair(self.room_raw.get(rk, rk))
                self.repair_room, self.repair_started = rk, self.now
                self.stats["repairs"] += 1
                log("repair", f"repair person sent to {rk} (reported {min_to_hhmm(info['since'])})")
                return
            except ApiError as e:
                if e.status == 409 and "already" in str(e.body).lower() and rk in str(e.body):
                    self.repair_room, self.repair_started = rk, self.now
                    log("repair", f"repair person already on {rk}")
                    return
                self.repair_failed_at[rk] = self.now
                log("error", f"repair {rk} failed: {e}")
                if e.status in (409, 429):
                    return  # repair person busy; wait

    def answer_messages(self):
        for mid, (fut, msg, started) in list(self.msg_jobs.items()):
            late = time.monotonic() - started > 20
            if not fut.done() and not late:
                continue
            try:
                res = fut.result() if fut.done() else None
            except Exception as e:
                log("ai", f"classify failed {e}")
                res = None
            if res is None:
                b = self.booking(msg["booking_id"]) if msg["booking_id"] else {}
                res = U.classify_message_rules(msg["text"])
                res["topics"] = res["topics"]
                res["escalate"] = "safety" in res["topics"] or "refund" in res["topics"]
                res["reply"] = U.template_reply(res, b.get("guest"))
            bid = msg["booking_id"]
            rk = self.room_of(bid) if bid else None
            try:
                self.api.reply(msg["message_id"], res["reply"], res["topics"], res["escalate"])
                self.stats["replies"] += 1
                self.stats["escalated"] += int(bool(res["escalate"]))
                log("reply", f"#{mid} topics={res['topics']} escalate={res['escalate']} :: {res['reply']}")
            except ApiError as e:
                if e.status in (0, 429) or e.status >= 500:
                    log("error", f"reply #{mid} failed: {e}; will retry")
                    continue  # temporary: try again next tick
                # any other 4xx (e.g. already answered by an earlier run): do not retry
                log("reply", f"#{mid} not sent: {e.body}")
                self.replied.add(mid)
                self.msg_jobs.pop(mid, None)
                if "already" in str(e.body).lower():
                    continue  # the earlier run also handled the repair
            self.replied.add(mid)
            self.msg_jobs.pop(mid, None)
            if rk and (res.get("needs_repair") or "room_problem" in res["topics"]) \
                    and self.repaired_at.get(rk, -1) < msg["at"]:
                self.broken.setdefault(rk, {"since": self.now, "safety": "safety" in res["topics"]})
                log("repair", f"room {rk} queued for repair (message #{mid})")

    def collect_notice_jobs(self):
        for fut in list(self.notice_jobs):
            if fut.done():
                self.notice_jobs.remove(fut)
                try:
                    self.apply_notice(fut.result(), "ai")
                except Exception as e:
                    log("ai", f"notice job failed {e}")

    def check_status(self):
        st = self.api.status()
        self.last_status = time.monotonic()
        txt = json.dumps(st).lower()
        if (isinstance(st, dict) and (st.get("finished") is True or st.get("day_finished") is True
                                      or st.get("running") is False or st.get("active") is False
                                      or str(st.get("status", "")).lower() in
                                      ("finished", "ended", "over", "complete", "completed", "closed"))):
            self.finished = True
            log("status", f"day finished: {st}")
        return st

    def save_state(self):
        os.makedirs(self.state_dir, exist_ok=True)
        snap = {
            "hotel_time": self.api.hotel_time, "cursor": self.cursor, "stats": self.stats,
            "waiting": self.waiting_guests(), "assigned": self.assigned,
            "broken": self.broken, "cleaning": self.cleaning, "dirty_since": self.dirty_since,
            "blocked_rooms": sorted(self.blocked_rooms), "blocked_floors": sorted(self.blocked_floors),
            "keep_free": sorted(self.keep_free), "evacuate": sorted(self.evacuate),
            "max_cleaners": self.max_cleaners, "notices": self.notices,
            "rooms": self.rooms, "prefs": self.prefs,
        }
        with open(os.path.join(self.state_dir, "state.json"), "w", encoding="utf-8") as f:
            json.dump(snap, f, indent=1, default=str)
        self.last_save = time.monotonic()

    # ------------------------------------------------------------- loop ---
    def step(self):
        self.load_overrides()
        self.release_holds()
        self.poll_events()
        if time.monotonic() - self.last_rooms > 2.0:
            self.refresh_rooms()
        if time.monotonic() - self.last_bookings > 30:
            self.refresh_bookings()
        self.collect_notice_jobs()
        self.answer_messages()        # safety messages first: replies are cheap
        self.assign_waiting()
        self.verify_placed_guests()
        self.do_evacuations()
        self.clean_rooms()
        self.do_repairs()
        if time.monotonic() - self.last_status > 15:
            self.check_status()
        if time.monotonic() - self.last_save > 10:
            self.save_state()

    def run(self):
        log("start", f"AI {'ON (' + U.MODEL + ')' if U.ai_available() else 'OFF (rules only)'}")
        self.check_status()
        self.refresh_bookings()
        self.refresh_rooms()
        log("start", f"{len(self.rooms)} rooms, {len(self.report)} bookings in report")
        self.replaying = True
        self.poll_events()          # catch up on the day so far
        self.replaying = False
        self.refresh_rooms()        # live room state wins over history
        log("start", f"caught up to event {self.cursor}; {len(self.waiting_guests())} guests waiting")
        while not self.finished:
            t0 = time.monotonic()
            try:
                self.step()
            except ApiError as e:
                self.stats["errors"] += 1
                log("error", f"tick failed: {e}")
                if e.status == 410 or "day is over" in str(e.body).lower() or \
                        (e.status in (400, 404, 409) and "no hotel day" in str(e.body).lower()):
                    log("status", "no day running; stopping")
                    break
                time.sleep(2)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                self.stats["errors"] += 1
                log("error", f"tick crashed: {e!r}")
                import traceback
                traceback.print_exc()
                time.sleep(1)
            time.sleep(max(0.0, self.tick - (time.monotonic() - t0)))
        # Finish replies still in flight.
        self.save_state()
        log("done", f"stats: {self.stats}")
