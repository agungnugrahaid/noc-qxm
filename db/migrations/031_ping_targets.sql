-- 031: per-customer extra ping targets.
--
-- The metrics script always pings the 4 standard targets (google-dns,
-- cloudflare-dns, google.com, facebook.com). A customer can additionally ask
-- for its own targets (e.g. its HQ, a gmedia DNS resolver). deploy_lib renders
-- these into every one of the customer's routers' metrics scripts, which then
-- report them into path_metrics with target_name = 'custom:<label>'.
--
-- The 'custom:' prefix is the contract: everything that summarises "the
-- internet" (internet_down detection, PDF/portal averages, Grafana stat
-- panels) filters it out, so an on-net target that stays up during a transit
-- outage can't mask the outage or flatter the headline latency.
--
-- Changes only take effect on the router after a redeploy.
-- Apply: docker exec -i qxm-timescaledb-1 psql -U qoe -d qoe < db/migrations/031_ping_targets.sql

CREATE TABLE IF NOT EXISTS customer_ping_targets (
    id          SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    label       TEXT NOT NULL,   -- shown as target_name 'custom:<label>'
    host        TEXT NOT NULL,   -- IPv4 address or hostname
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (customer_id, label),
    UNIQUE (customer_id, host)
);
