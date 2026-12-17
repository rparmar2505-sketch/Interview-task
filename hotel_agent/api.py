"""Careful client for the hotel's old API: rate-limited, retrying, defensive."""
import json
import random
import threading
import time
import urllib.error
import urllib.request

from .log import log


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class HotelApi:
    def __init__(self, base_url, key, max_rps=4.0, timeout=10):
        self.base = base_url.rstrip("/")
        self.key = key
        self.timeout = timeout
        self.set_rate(max_rps)
        self._lock = threading.Lock()
        self._last = 0.0
        self.hotel_time = None          # last hotel_time string seen
        self.request_count = 0

    def set_rate(self, max_rps):
        max_rps = max(0.2, min(float(max_rps), 4.5))  # never above the 5/s limit
        self.min_interval = 1.0 / max_rps
        self.max_rps = max_rps

    def _throttle(self):
        with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def request(self, method, path, body=None, retries=4):
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        delay = 0.5
        for attempt in range(retries + 1):
            self._throttle()
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Authorization", f"Bearer {self.key}")
            req.add_header("Accept", "application/json")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            self.request_count += 1
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    payload = json.loads(raw) if raw.strip() else {}
                    if isinstance(payload, dict) and "hotel_time" in payload:
                        self.hotel_time = payload["hotel_time"]
                    return payload
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", "replace")
                try:
                    payload = json.loads(raw)
                except ValueError:
                    payload = {"error": raw[:300]}
                if isinstance(payload, dict) and "hotel_time" in payload:
                    self.hotel_time = payload["hotel_time"]
                retryable = e.code == 429 or e.code >= 500
                if retryable and attempt < retries:
                    ra = e.headers.get("Retry-After") if e.headers else None
                    try:
                        sleep_for = float(ra) if ra else delay
                    except ValueError:
                        sleep_for = delay
                    log("api", f"{method} {path} -> {e.code}, retry in {sleep_for:.1f}s")
                    time.sleep(sleep_for + random.random() * 0.2)
                    delay = min(delay * 2, 8)
                    continue
                raise ApiError(e.code, payload)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                if attempt < retries:
                    log("api", f"{method} {path} network error {e}; retry in {delay:.1f}s")
                    time.sleep(delay + random.random() * 0.2)
                    delay = min(delay * 2, 8)
                    continue
                raise ApiError(0, {"error": str(e)})
            except ValueError as e:  # bad JSON in a 200
                if attempt < retries:
                    time.sleep(delay)
                    continue
                raise ApiError(0, {"error": f"bad JSON: {e}"})

    # --- endpoints -------------------------------------------------------
    def status(self):
        return self.request("GET", "/status")

    def rooms(self):
        return self.request("GET", "/rooms")

    def bookings(self):
        """All pages of the booking report, merged into one list."""
        first = self.request("GET", "/bookings")
        if not isinstance(first, dict):
            return first
        rows = list(first.get("bookings") or [])
        pages = int(first.get("pages") or 1)
        for page in range(2, min(pages, 20) + 1):
            nxt = self.request("GET", f"/bookings?page={page}")
            rows += list((nxt or {}).get("bookings") or [])
        first["bookings"] = rows
        return first

    def events(self, after):
        return self.request("GET", f"/events?after={after}")

    # Write calls: one retry only on network/5xx, to avoid double actions.
    def assign(self, booking_id, room):
        return self.request("POST", "/assign", {"booking_id": booking_id, "room": room}, retries=2)

    def clean(self, room):
        return self.request("POST", "/clean", {"room": room}, retries=2)

    def repair(self, room):
        return self.request("POST", "/repair", {"room": room}, retries=2)

    def reply(self, message_id, text, topics, escalate):
        return self.request("POST", "/reply", {
            "message_id": message_id, "text": text,
            "topics": topics, "escalate": bool(escalate)}, retries=2)
