import os
import sys
import threading
import time

_lock = threading.Lock()
_file = None
_clock = lambda: ""  # replaced by the agent with a hotel-time getter


def setup(path, clock=None):
    global _file, _clock
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _file = open(path, "a", encoding="utf-8")
    if clock:
        _clock = clock


def log(tag, msg):
    line = f"{time.strftime('%H:%M:%S')} [hotel {_clock() or '--:--'}] {tag:<8} {msg}"
    with _lock:
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            print(line.encode("ascii", "replace").decode(), flush=True)
        if _file:
            _file.write(line + "\n")
            _file.flush()


def banner(msg):
    bar = "!" * 78
    log("ALERT", f"\n{bar}\n{msg}\n{bar}")
    try:
        sys.stdout.write("\a")
    except Exception:
        pass
