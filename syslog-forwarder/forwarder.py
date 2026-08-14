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

import datetime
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
_stats = {"received": 0, "pushed": 0, "dropped_full": 0, "dropped_error": 0,
          "classified": 0, "stored": 0, "db_dropped": 0}
_lock = threading.Lock()

# --- curated event classification (migration 030) ----------------------------
# Loki indexes labels, never message content, so a filtered query there is a
# brute-force scan. These four categories are ~1.2% of lines, so they are
# classified here and written to Postgres where they are indexed and outlive
# Loki's 14 days. errors/warnings deliberately stay on Loki only.
#
# This runs on a SEPARATE queue and thread from the Loki push: a slow or broken
# database must never delay log delivery, and must never reach the receiver.

DATABASE_URL = os.environ.get("DATABASE_URL", "")
DB_QUEUE_MAX = int(os.environ.get("SYSLOG_DB_QUEUE_MAX", "10000"))
DB_BATCH_MAX = int(os.environ.get("SYSLOG_DB_BATCH_MAX", "200"))
DB_BATCH_WAIT = float(os.environ.get("SYSLOG_DB_BATCH_WAIT", "2.0"))
ROUTER_MAP_REFRESH = float(os.environ.get("SYSLOG_ROUTER_MAP_REFRESH", "300"))

# Subscriber PPPoE auth failures are ~95% of error-level lines and are somebody
# mistyping a password, not a service event. Never classified.
_EXCLUDE_RE = re.compile(r"authentication failed", re.I)

_CATEGORY_RES = [
    ("config", re.compile(r"(added|removed|changed|scheduled|disabled|enabled|reset|moved) by", re.I)),
    ("sessions", re.compile(r"(user \S+ logged (in|out) from|login failure for user)", re.I)),
    ("connectivity", re.compile(r"link (up|down)", re.I)),
    ("system", re.compile(r"(reboot|upgrade|firmware|watchdog|out of memory)", re.I)),
]

_LOGIN_RE = re.compile(r"user (\S+) logged (?:in|out) from \S+ via (\S+)", re.I)
_LOGIN_FAIL_RE = re.compile(r"login failure for user (\S+) from \S+ via (\S+)", re.I)
# "... by winbox-4.4/tcp-msg(winbox):jazuli@10.0.0.5" -> jazuli / winbox
_BY_SESSION_RE = re.compile(r"\bby\s+\S*\((\w+)\):(\S+?)@", re.I)
# "... by script:qoe-baseline-hardening/action:1"
_BY_SCRIPT_RE = re.compile(r"\bby\s+script:([\w-]+)", re.I)
# "... changed by agung"
_BY_PLAIN_RE = re.compile(r"\bby\s+([\w.@-]+)\s*$", re.I)

_db_q = queue.Queue(maxsize=DB_QUEUE_MAX)
_router_map = {}
_router_map_lock = threading.Lock()

# "Aug 14 16:10:02 <host> <message>" -- time and router_id are columns of their
# own in router_events, so keeping the prefix stores them twice and forces every
# reader to strip it. Loki keeps the raw line; only the stored row is trimmed.
_SYSLOG_PREFIX_RE = re.compile(r"^\w{3}\s+\d+\s+[\d:]+\s+\S+\s+")


def classify(message):
    """(category, actor, via) or None when the line is not a curated event."""
    if _EXCLUDE_RE.search(message):
        return None
    category = None
    for name, rx in _CATEGORY_RES:
        if rx.search(message):
            category = name
            break
    if category is None:
        return None

    actor = via = None
    if category == "sessions":
        m = _LOGIN_RE.search(message) or _LOGIN_FAIL_RE.search(message)
        if m:
            actor, via = m.group(1), m.group(2)
    else:
        m = _BY_SESSION_RE.search(message)
        if m:
            via, actor = m.group(1), m.group(2)
        else:
            m = _BY_SCRIPT_RE.search(message)
            if m:
                actor, via = f"script:{m.group(1)}", "script"
            else:
                m = _BY_PLAIN_RE.search(message)
                if m:
                    actor = m.group(1)
    # The raw message is always stored, so a parse miss degrades to "no actor"
    # rather than a lost row.
    return category, actor, via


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


def refresh_router_map():
    """host label -> router_id. The Loki `host` label is routers.identity_name,
    which is why identities must not contain spaces."""
    import psycopg2
    conn = psycopg2.connect(DATABASE_URL)
    try:
        cur = conn.cursor()
        cur.execute("SELECT identity_name, id FROM routers WHERE identity_name <> ''")
        m = {name: rid for name, rid in cur.fetchall()}
    finally:
        conn.close()
    with _router_map_lock:
        _router_map.clear()
        _router_map.update(m)
    return len(m)


def router_map_loop():
    while True:
        try:
            n = refresh_router_map()
        except Exception as exc:
            print(f"router map refresh failed: {exc}", flush=True)
            n = -1
        time.sleep(ROUTER_MAP_REFRESH)


def db_worker():
    """Batched INSERT of classified events. Isolated from the Loki path: if the
    database is slow or down this backs up and eventually drops with a counter,
    and neither the receiver nor Loki delivery notices."""
    import psycopg2
    import psycopg2.extras
    conn = None
    while True:
        batch = [_db_q.get()]
        deadline = time.monotonic() + DB_BATCH_WAIT
        while len(batch) < DB_BATCH_MAX:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                batch.append(_db_q.get(timeout=remaining))
            except queue.Empty:
                break
        try:
            if conn is None or conn.closed:
                conn = psycopg2.connect(DATABASE_URL)
            cur = conn.cursor()
            psycopg2.extras.execute_values(
                cur,
                "INSERT INTO router_events "
                "(time, router_id, category, level, actor, via, message) VALUES %s",
                batch,
            )
            conn.commit()
            with _lock:
                _stats["stored"] += len(batch)
        except Exception as exc:
            with _lock:
                _stats["db_dropped"] += len(batch)
            print(f"router_events insert failed ({len(batch)} rows): {exc}", flush=True)
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            conn = None


def stats_loop():
    while True:
        time.sleep(STATS_EVERY)
        with _lock:
            s = dict(_stats)
        print(f"[syslog] received={s['received']} pushed={s['pushed']} "
              f"dropped_full={s['dropped_full']} dropped_error={s['dropped_error']} "
              f"queue={_q.qsize()}/{QUEUE_MAX} | classified={s['classified']} "
              f"stored={s['stored']} db_dropped={s['db_dropped']} "
              f"dbq={_db_q.qsize()}/{DB_QUEUE_MAX}", flush=True)


def main():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF)
    except OSError as exc:
        print(f"could not raise SO_RCVBUF: {exc}", flush=True)
    sock.bind(LISTEN_ADDR)

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=stats_loop, daemon=True).start()
    if DATABASE_URL:
        try:
            n = refresh_router_map()
            print(f"router map loaded: {n} routers", flush=True)
        except Exception as exc:
            print(f"initial router map load failed: {exc}", flush=True)
        threading.Thread(target=router_map_loop, daemon=True).start()
        threading.Thread(target=db_worker, daemon=True).start()
    else:
        print("DATABASE_URL unset -- curated events not stored", flush=True)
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

        if DATABASE_URL:
            hit = classify(message)
            if hit:
                with _router_map_lock:
                    router_id = _router_map.get(host)
                # An unmapped host still reaches Loki; it just has no router to
                # attribute the event to, so there is nothing to store.
                if router_id is not None:
                    category, actor, via = hit
                    with _lock:
                        _stats["classified"] += 1
                    try:
                        _db_q.put_nowait((
                            datetime.datetime.fromtimestamp(
                                ts_ns / 1e9, datetime.timezone.utc),
                            router_id, category, level, actor, via,
                            _SYSLOG_PREFIX_RE.sub("", message).strip()))
                    except queue.Full:
                        with _lock:
                            _stats["db_dropped"] += 1


if __name__ == "__main__":
    main()
