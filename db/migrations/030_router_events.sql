-- 030: curated router events, classified at ingest.
--
-- Loki indexes LABELS only, never message content, so every `|~` line filter
-- is a brute-force scan of decompressed chunks: showing 1,395 config-change
-- lines means scanning all ~363k lines of that day. Measured, a 7-day filtered
-- query is 2-3s and four concurrent ones push Loki past a full core with 3 of
-- 4 returning HTTP 429 -- unacceptable for a customer-facing panel.
--
-- The curated categories are tiny (config ~1,395/day, sessions ~2,840/day
-- fleet-wide), so syslog-forwarder classifies them at ingest and writes them
-- here, where they are indexed and can outlive Loki's 14-day retention. The
-- errors/warnings category deliberately STAYS on Loki.
--
-- Trade-off, same as provider_hourly/cdn_override: classification happens at
-- ingest, so changing the rules is not retroactive. Loki's 14 days is the
-- backstop to re-derive from.

CREATE TABLE IF NOT EXISTS router_events (
  time       TIMESTAMPTZ NOT NULL,
  router_id  INTEGER REFERENCES routers(id) ON DELETE CASCADE,
  -- config | sessions | connectivity | system
  category   TEXT NOT NULL,
  level      TEXT,
  -- Who did it, when we can tell: "agung", "jazuli", "script:qoe-baseline-hardening".
  actor      TEXT,
  -- How: winbox | api | ssh | telnet | script | web
  via        TEXT,
  message    TEXT NOT NULL
);

SELECT create_hypertable('router_events', 'time', if_not_exists => TRUE);

-- The portal reads "this customer's routers, this category, newest first".
CREATE INDEX IF NOT EXISTS idx_router_events_router_time
  ON router_events (router_id, time DESC);
CREATE INDEX IF NOT EXISTS idx_router_events_category_time
  ON router_events (category, time DESC);

-- 13 months, matching the flow rollups and report caggs. The point of keeping
-- these longer than Loki is the audit trail: "who changed the firewall last
-- March" is exactly what a 14-day window cannot answer.
SELECT add_retention_policy('router_events', INTERVAL '13 months', if_not_exists => TRUE);
