-- 032: merge duplicate incident rows into one row per real incident.
--
-- One-off data cleanup; no schema change, so nothing to mirror into init.sql.
--
-- Until the detector fix that ships with this migration, every 5-minute pass
-- re-detected a recently CLOSED incident with its start clipped to the 6h
-- lookback window. A clipped start is a new natural key, so each pass inserted
-- another closed row with the same ended_at and a started_at 5 minutes later
-- than the last: 50-70 rows per real incident (e.g. customer 5's dhcp_full
-- that ended 2026-12-02 10:20 UTC had 70). The portal sums incident durations,
-- so for an `outage` kind this also counted the same downtime over and over.
--
-- Rule (the same one the fixed detector uses to match): rows for the same
-- customer / kind / router / pool / site / interface whose spans OVERLAP are
-- one incident. A span touching the next at exactly the same instant is NOT an
-- overlap -- runs end at the first clear bucket, so a later run starting there
-- is a separate occurrence. The earliest row of each overlapping group is kept
-- with:
--   started_at     = earliest start (its own)
--   ended_at       = latest end, or NULL if any row in the group is still open
--   monitoring_gap = true if any row was flagged as our gap (never un-suppress)
--   notified       = true if any row was notified (never re-notify)
-- and the rest are deleted. No other table references incidents.id.
--
-- Step 1 first fixes a second detector bug: a router_unreachable outage longer
-- than the 6h window never closed when the router came back (no gap left in the
-- window to see), so it stayed open until some LATER short gap happened to
-- close it. Router 24 (customer 30) showed 578h down from 2026-10-05 when it
-- was back after 154h. Each such row is cut at the router's first push after
-- the outage began. This runs before the merge so that a genuine later outage
-- that the inflated row swallowed is kept as its own incident.
--
-- Apply:  docker exec -i qxm-timescaledb-1 psql -U qoe -d qoe < db/migrations/032_merge_duplicate_incidents.sql
-- Re-running it is harmless: a clean table has no overlapping groups.

BEGIN;

SELECT 'before' AS stage, kind, count(*) AS rows FROM incidents GROUP BY kind ORDER BY kind;

-- step 1: end each router_unreachable at the router's first push after it began
WITH back AS (
    SELECT i.id, (SELECT min(m.time) FROM router_metrics m
                  WHERE m.router_id = i.router_id AND m.time > i.started_at) AS t
    FROM incidents i WHERE i.kind = 'router_unreachable'
)
UPDATE incidents i SET ended_at = back.t, updated_at = now()
  FROM back
 WHERE i.id = back.id AND back.t IS NOT NULL
   AND back.t < COALESCE(i.ended_at, 'infinity')
RETURNING i.id, i.customer_id, i.router_id, i.started_at, i.ended_at AS new_ended_at;

-- step 2: merge overlapping duplicates

CREATE TEMP TABLE _incident_groups ON COMMIT DROP AS
WITH ordered AS (
    SELECT id, started_at, ended_at, monitoring_gap, notified,
           customer_id, kind, COALESCE(router_id, -1) AS rid,
           detail->'pool' AS pool, detail->'site' AS site, detail->'interface' AS iface,
           -- the furthest end of any EARLIER row in the same key (NULL end = open = infinity)
           max(COALESCE(ended_at, 'infinity')) OVER (
               PARTITION BY customer_id, kind, COALESCE(router_id, -1),
                            detail->'pool', detail->'site', detail->'interface'
               ORDER BY started_at, id
               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS prev_end
    FROM incidents
),
islands AS (
    SELECT *,
           -- a new incident starts unless this row begins before an earlier one ended
           sum(CASE WHEN prev_end IS NOT NULL AND started_at < prev_end THEN 0 ELSE 1 END) OVER (
               PARTITION BY customer_id, kind, rid, pool, site, iface
               ORDER BY started_at, id) AS island
    FROM ordered
)
SELECT id,
       first_value(id) OVER w AS keep_id,
       NULLIF(max(COALESCE(ended_at, 'infinity')) OVER w, 'infinity') AS merged_end,
       bool_or(monitoring_gap) OVER w AS merged_gap,
       bool_or(notified) OVER w AS merged_notified
FROM islands
WINDOW w AS (PARTITION BY customer_id, kind, rid, pool, site, iface, island
             ORDER BY started_at, id
             ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING);

-- what is being merged: one line per real incident that had duplicates
SELECT i.kind, i.severity, count(*) AS duplicates_removed,
       count(DISTINCT g.keep_id) AS incidents
FROM _incident_groups g JOIN incidents i ON i.id = g.keep_id
WHERE g.id <> g.keep_id
GROUP BY 1, 2 ORDER BY 3 DESC;

UPDATE incidents i
   SET ended_at = g.merged_end, monitoring_gap = g.merged_gap,
       notified = g.merged_notified, updated_at = now()
  FROM _incident_groups g
 WHERE i.id = g.keep_id AND g.id = g.keep_id
   AND (i.ended_at IS DISTINCT FROM g.merged_end
        OR i.monitoring_gap <> g.merged_gap OR i.notified <> g.merged_notified);

DELETE FROM incidents i USING _incident_groups g
 WHERE i.id = g.id AND g.id <> g.keep_id;

SELECT 'after' AS stage, kind, count(*) AS rows FROM incidents GROUP BY kind ORDER BY kind;

COMMIT;
