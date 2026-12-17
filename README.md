# Hotel Operator — an autonomous program that runs a small hotel for a day

The program connects to the hotel system's API and runs the front desk, housekeeping and
maintenance of a 20-room hotel by itself, from 06:00 to 22:00 hotel time:

- **Gives every arriving guest a room**: free, clean, big enough, on floor 1 for step-free guests.
  It picks the best fit and keeps scarce rooms (floor 1, family rooms) for guests who need them.
- **Follows booking comments** ("wheelchair user", "afraid of heights", "two kids and an extra bed",
  "room 304 again", "travelling with Chen") and turns them into room requirements.
- **Keeps rooms clean**: 2 cleaners, 30 min each. Rooms a waiting guest needs go first, then rooms
  for guests arriving soon, then the oldest dirty rooms, so everything is clean within 4 hours. A
  cleaner is never sent into an occupied room.
- **Answers every guest message** within minutes, with the right topics. It escalates refunds and
  anything where someone could get hurt, never promises money back, and sends the single repair
  person to broken rooms (safety problems first).
- **Handles the mid-day notice**: it shows a loud alert, turns the notice into actions (block rooms or
  floors, move affected guests, fewer cleaners, a lower API rate…) and applies them before the deadline.
  A human can also step in at any time through `overrides.json` or `manual.py`.

## Tech stack and why

| Part | Choice | Why |
|---|---|---|
| Language | Python 3, standard library only | Runs anywhere with no install step; the API is simple JSON over HTTPS |
| API client | `urllib` + its own rate limiter and retries | The system is "old, treat it with care": at most 4 requests/s (limit is 5), retries with backoff on 429/5xx, write calls are not retried blindly |
| Decisions | Rule-based scheduler | Room choice, cleaning and repairs follow fixed rules, so they should be predictable, fast and easy to explain |
| Language understanding | Regex rules, plus **Claude** (`claude-opus-5-5`) when available | Comments, messages and the notice are free text. Rules always work; with an Anthropic key, Claude reads the text with structured JSON output, and the rules remain a safety net (e.g. obvious danger always escalates, refund promises are blocked) |
| Concurrency | Thread pool for AI calls | A slow AI answer never blocks giving rooms; after 20 s it falls back to the rules |

## Business problem it solves

Small hotels run on thin staff. Missed check-ins, ignored accessibility needs, rooms not cleaned in
time, and safety messages answered late all cost money and reviews. This program does the
routine operations work without stopping, and leaves people only the decisions that need a person
(refunds, emergencies, unusual incidents), escalating those clearly.

## Run it

```bash
cp .env.example .env            # put your hotel key in HOTEL_API_KEY
# optional, for AI understanding:  pip install anthropic  and set ANTHROPIC_API_KEY
# 1. start the day on the interview page   2. straight away:
python run.py
```

Logs and a state snapshot go to `runs/<timestamp>/` (`run.log`, `state.json`, `notices.txt`).

### Taking over by hand during the day

- Edit `overrides.json` while it runs (it is read again every second): `blocked_rooms`, `blocked_floors`,
  `keep_free_rooms`, `evacuate_rooms`, `unblock_rooms`, `max_cleaners`, `repair_available`, `max_rps`,
  `manual_assign: [{"booking_id": "B12", "room": 104}]`.
- Call the API directly: `python manual.py rooms`, `python manual.py assign B12 104`, `python manual.py repair 203`, ...

### Test without using up a real day

```bash
python tools/mock_server.py 8          # fake hotel, 8 hotel minutes per second
HOTEL_API_BASE=http://127.0.0.1:8765 HOTEL_TICK=0.5 python run.py
```

## Code map

- `hotel_agent/agent.py`: the event loop, the hotel state, and every decision (rooms, cleaning, repairs, replies, notice)
- `hotel_agent/understanding.py`: comment, message and notice understanding (rules + Claude)
- `hotel_agent/api.py`: the careful API client
- `run.py`: entry point. `manual.py`: hand calls. `tools/mock_server.py`: local test hotel
