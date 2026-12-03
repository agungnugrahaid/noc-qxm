-- 033: turn real-time aggregation ON for the three report/portal rollups.
--
-- 027 meant to leave real-time aggregation on ("so a report ending now still
-- sees the last few minutes from raw"), but TimescaleDB >= 2.13 creates
-- continuous aggregates with materialized_only = true by default. The live
-- rollups therefore only showed data up to the last half-hourly refresh, so
-- the portal's path, router-resource and Wi-Fi-quality charts ran 10-40 min
-- behind (found 2026-12-03 while adding custom ping targets).
--
-- With materialized_only = false, a query reads the materialized buckets plus
-- raw rows newer than the refresh watermark (at most ~40 min of raw), so the
-- extra cost is small and bounded.
-- Apply: docker exec -i qxm-timescaledb-1 psql -U qoe -d qoe < db/migrations/033_caggs_realtime.sql

ALTER MATERIALIZED VIEW path_metrics_5m   SET (timescaledb.materialized_only = false);
ALTER MATERIALIZED VIEW router_metrics_5m SET (timescaledb.materialized_only = false);
ALTER MATERIALIZED VIEW wifi_quality_5m   SET (timescaledb.materialized_only = false);
