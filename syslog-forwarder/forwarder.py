"""RouterOS syslog (BSD/RFC 3164 over UDP) -> Loki.

The receive loop does nothing but recvfrom and enqueue. A worker thread batches
and pushes.

That split is the whole point. This used to do one SYNCHRONOUS HTTP POST per
datagram: while blocked on Loki, arriving datagrams overflowed the kernel
socket buffer and were silently lost -- `/proc/net/udp` showed 1,003 drops on
port 1514. It also coupled customer activity to data loss, because Loki slows
under query load (a 7-day line filter is ~2-3s and four concurrent ones push it
past a full core), so browsing logs in the portal made the forwarder drop more.

Now: ~4 lines/sec becomes a few requests/sec instead of ~363k POSTs/day, the
receiver never blocks on the network, and if the worker still cannot keep up we
drop from a bounded queue with a counter rather than losing datagrams invisibly
in the kernel.
"""

import json
import os
import queue
import re
import socket
import threading
import time
import urllib.request

LISTEN_ADDR = ("0.0.0.0", 1514)
LOKI_PUSH_URL = os.environ.get("LOKI_PUSH_URL", "http://loki:3100/loki/api/v1/push")

# Bounded on purpose: an unbounded queue turns a Loki outage into unbounded
# memory growth. At ~4 lines/sec this holds well over an hour of backlog.
QUEUE_MAX = int(os.environ.get("SYSLOG_QUEUE_MAX", "20000"))
# A batch leaves when it is big enough OR old enough, so a quiet fleet still
# ships promptly and a busy one still batches.
BATCH_MAX = int(os.environ.get("SYSLOG_BATCH_MAX", "500"))
BATCH_WAIT = float(os.environ.get("SYSLOG_BATCH_WAIT", "1.0"))
# Bigger kernel buffer absorbs bursts while a batch is in flight.
RCVBUF = int(os.environ.get("SYSLOG_RCVBUF", str(4 * 1024 * 1024)))
STATS_EVERY = float(os.environ.get("SYSLOG_STATS_EVERY", "60"))

SEVERITY_NAMES = [
    "emergency", "alert", "critical", "error",
    "warning", "notice", "informational", "debug",
]

# Grafana's Logs panel color-codes rows only when it finds a label literally
# named `level` with one of its own short keywords (critical/error/warning/
# info/debug) -- RFC 5424's long-form names above don't match, so without this
# mapping every line renders in the same default color.
LEVEL_NAMES = [
    "critical", "critical", "critical", "error",
    "warning", "info", "info", "debug",
]

PRI_RE = re.compile(rb"^<(\d+)>(.*)$", re.DOTALL)

_q = queue.Queue(maxsize=QUEUE_MAX)
_stats = {"received": 0, "pushed": 0, "dropped_full": 0, "dropped_error": 0}
_lock = threading.Lock()


def parse(data):
    m = PRI_RE.match(data)
    if not m:
        return "unknown", "unknown", "unknown", data.decode("utf-8", errors="replace")

    pri = int(m.group(1))
    idx = pri & 0x7
    severity = SEVERITY_NAMES[idx]
    level = LEVEL_NAMES[idx]
    rest = m.group(2).decode("utf-8", errors="replace").strip()

    # "Mon dd hh:mm:ss host tag: msg" -- host is the 4th whitespace-separated token
    parts = rest.split(None, 4)
    host = parts[3] if len(parts) >= 4 else "unknown"
    return severity, level, host, rest


def push(batch):
    """One request for the whole batch, grouped into Loki streams by label set.

    Timestamps come from receive time, not push time, so batching never shifts
    when an event appears to have happened. Loki is configured with
    unordered_writes, so grouping does not have to preserve global order.
    """
    streams = {}
    for ts_ns, host, severity, level, message in batch:
        key = (host, severity, level)
        streams.setdefault(key, []).append([str(ts_ns), message])

    payload = {"streams": [
        {"stream": {"job": "mikrotik_syslog", "host": h,
                    "severity": s, "level": lv},
         "values": vals}
        for (h, s, lv), vals in streams.items()
    ]}
    req = urllib.request.Request(
        LOKI_PUSH_URL,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=20).read()


def worker():
    while True:
        batch = [_q.get()]
        deadline = time.monotonic() + BATCH_WAIT
        while len(batch) < BATCH_MAX:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                batch.append(_q.get(timeout=remaining))
            except queue.Empty:
                break
        try:
            push(batch)
            with _lock:
                _stats["pushed"] += len(batch)
        except Exception as exc:
            # Dropping a batch is better than blocking the receiver behind a
            # sick Loki; the counter makes it visible rather than silent.
            with _lock:
                _stats["dropped_error"] += len(batch)
            print(f"push failed ({len(batch)} lines): {exc}", flush=True)


def stats_loop():
    while True:
        time.sleep(STATS_EVERY)
        with _lock:
            s = dict(_stats)
        print(f"[syslog] received={s['received']} pushed={s['pushed']} "
              f"dropped_full={s['dropped_full']} dropped_error={s['dropped_error']} "
              f"queue={_q.qsize()}/{QUEUE_MAX}", flush=True)


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF)
    except OSError as exc:
        print(f"could not raise SO_RCVBUF: {exc}", flush=True)
    sock.bind(LISTEN_ADDR)

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=stats_loop, daemon=True).start()
    actual = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
    print(f"listening for syslog on {LISTEN_ADDR[0]}:{LISTEN_ADDR[1]}/udp "
          f"(rcvbuf={actual}, queue={QUEUE_MAX}, batch={BATCH_MAX}/{BATCH_WAIT}s)",
          flush=True)

    while True:
        data, addr = sock.recvfrom(65535)
        ts_ns = time.time_ns()
        with _lock:
            _stats["received"] += 1
        severity, level, host, message = parse(data)
        try:
            _q.put_nowait((ts_ns, host, severity, level, message))
        except queue.Full:
            with _lock:
                _stats["dropped_full"] += 1


if __name__ == "__main__":
    main()
