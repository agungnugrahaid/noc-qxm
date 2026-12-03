# QXM — Agent Handoff (2026-12-03)

Read this first, then README.md (its "Documentation map" indexes every other doc).
This file is the distilled memory of ~5 months of agent sessions. Treat facts as
point-in-time and verify against code/DB before acting.

## 1. What QXM is
Quality eXperience Monitoring for **gmedia** (Indonesian ISP). Self-hosted on one
VM in Jogja (8 vCPU / 32 GB / 491 GB, 37% disk used, lightly loaded) at `/opt/qxm`,
running as two docker compose projects:

- `docker-compose.yml` (project `qxm`): timescaledb, ingestion-api, collector,
  admin-ui ("QXM Console" + customer portal), grafana (+ renderer), reporter,
  loki/promtail/syslog-forwarder, sftp + config-snapshot-watcher, caddy (TLS),
  pg-backup, watchdog (+ incident detector), adminer.
- `docker-compose.flow.yml` (project `qxmflow`, joins `qxm_default`):
  flow-collector (goflow2 IPFIX → Python inserter), clickhouse (db `flow`), flow-sync.

Data paths:
1. **MikroTik routers push** every 5 min. admin-ui deploys RouterOS scripts over the
   RouterOS API (`routeros/deploy_lib.py`), and the scripts POST to ingestion-api
   (authenticated by the router's bearer `auth_token` only).
2. **Collector polls** UniFi (6 shared unifiyk01-06 + unifi-eastparc) and the Ruijie
   cloud. It discovers ALL sites but collects only sites paired to a customer
   (pairing on the Console Sites page is the on/off switch).
3. **IPFIX traffic-flow** from flow-enabled routers → ClickHouse. Hourly rollup MVs
   (13-month retention) feed "Top Content Providers / Top Internal Users / abuse".
4. **Syslog** from routers → syslog-forwarder → Loki (14d). Curated categories are
   also classified into the Postgres `router_events` table (13-month retention).

Surfaces:
- **QXM Console**: the operator UI on the qxm-admin host. It has an app-level login
  (HMAC cookie, 8h). Caddy basicauth was removed for this host.
- **Customer portal** (`/portal`, admin-ui): per-customer logins
  (`customer_users`, migration 028). It has sections Overview / Internet /
  Wireless / Traffic Insights / Health & Capacity / Inventory / Service, a
  right-hand rail, and lazy loading. Operators preview it via `/portal?as=<customer_id>`.
- **Grafana** (`qxm-dashboard` host): the provisioned `customer_overview.json`
  (per-customer via `$customer_id`) and `flow_overview.json`. Internal/NOC use only;
  see the security note in §6.
- **Monthly PDF report**: `reporting/report_lib.py`. Rendered natively with
  WeasyPrint + matplotlib, no Grafana. Merges SLA + QoE + flow.
- **Incidents**: `watchdog/detector.py` → `incidents` table (migration 029), shown
  in the portal Service section with measured availability.

Live state (checked 2026-12-03):
- 30 customers and 27 router rows. 16 routers pushed in the last 15 min.
- 33 paired sites. 5 open incidents.
- All 19 containers up. Daily pg-backup present (`qoe-20261203.sql.gz`).

## 2. Working on it from another machine
- The stack runs **only on this VM**, and the agent session runs here too (the
  desktop app on the user's laptop — Mac before, Windows now — is just the client,
  connected over SSH). Work in `/opt/qxm` on the VM; don't clone elsewhere.
- Agent memory lives on the VM at `~/.claude/projects/-opt-qxm/memory/`
  (`MEMORY.md` index + overview / gotchas / open-items / erp-api / controller-fields)
  and is auto-loaded by Claude Code sessions opened on `/opt/qxm`. This file is the
  tool-agnostic summary of it, for Codex/Antigravity or a cold start.
- Repo: `git@github.com:agungnugrahaid/qxm.git`, branch `main`.
- **Local main is 13 commits ahead of origin** (`f32d149..58bd2f9`, all the Aug 14 to
  Sep 21 portal/syslog/incident work) — unpushed work only exists on this VM's disk.
  The agent harness blocks `git push`, so the user always pushes.
- Secrets live only in gitignored files on the VM and were never committed:
  - `.env`: DB, Grafana, SFTP, RADIUS, ClickHouse, ADMIN_UI_*, ROUTER_API_DEFAULT_*.
  - `collector/controllers.yaml`: UniFi/Ruijie creds.
  - `caddy/Caddyfile`: real domains plus the adminer basicauth.
  - Templates: `.env.example`, `*.example`.
- No migration runner. Apply migrations by hand:
  `docker exec -i qxm-timescaledb-1 psql -U qoe -d qoe < db/migrations/0NN_*.sql`.
  Also mirror schema changes into `db/init.sql`. Latest migration: `030_router_events.sql`.
- admin-ui code is baked into the image: `docker compose up -d --build admin-ui`.
  `report_lib.py`/`charts.py` are baked into BOTH admin-ui and reporter, so rebuild both.

## 3. Timeline of what was built (newest first)
| When | What | Key commits |
|---|---|---|
| Sep 21 | Portal fix: operator-preview PDF form kept `?as=` (was 500) | 58bd2f9 |
| Aug 14-15 | **Customer portal** phases A/B/C: sections + rail, per-uplink traffic, conntrack, interface errors, AP detail/status/MAC/inventory, hardware health, per-core CPU, band split, provider brand marks, searchable AP list, controller shown (deep link operators-only) | c24967a, 120dfbc, 1512b0f, e1ee7f0, e3d50de, 0e44952, 29fd68a, e200409 |
| Aug 14 | **Incident timeline** phases A-C: router_unreachable, internet_down (outage), uplink/AP/DHCP/conntrack (degraded), flow abuse merged as advisory. Upsert extends open incidents instead of duplicating | b679d1f, 4c9463a, 7e8402c, 9ffac9d |
| Aug 14 | **Syslog**: forwarder decoupled receive from Loki push (it was dropping datagrams). Curated events → `router_events`. Portal log viewer reads Postgres | 2781e07, 7bc7727, 7610ae4, 4591e24 |
| Aug 14 | Console: share-dashboard button/route and `dashboard_share.py` removed | f32d149, a6f0cec |
| Jul 23 - Aug 10 | **Traffic-flow stack** (goflow2 + ClickHouse), ASN + on-net CDN labels, rollup MVs, exporter mapping from Postgres, Console flow UI, deploy_lib flow step + sampling, NAT download fix, abuse detector, flow in dashboard + PDF | a44f608 → 1352c69, 926ff3f |
| Jul 25-27 | PDF report made fully native (52s → 4-13s), continuous aggregates (migration 027), Font Awesome provider logos, AP MAC | dbf9cc8, 4c0ab75, 6b5609d, c1ea7a5 |
| Jul 17-24 | Monthly Report = SLA + QoE (WeasyPrint, Montserrat). Customer-centric Console, topology files, manual SLA/ticket entry, device-mode handling | 7e129ee, a1cffdf, 1338d48, d5465e1, e9db6d7 |
| Jul 11-14 | QXM Console rebrand + login, bulk deploy skips unmanaged routers, 422 logging, `numClean` (space thousands separator), firmware v6/v7 split, config-diff normalisation, WIB timestamps, packet-loss area, export wait-loop | 7088c24 … bd277cd |

## 4. Open items (ranked)
1. **`WEBHOOK_URL` is empty.** This is the single highest-leverage fix. Setting it
   (Slack/Telegram-compatible) turns on the flow abuse alerts that are already
   built. **Incident Phase D** (deferred by the user) is to make
   `watchdog/detector.py` post on incident open/close. That finally gives the
   collector/data-freshness alert, which has been missing since the start, and
   includes a 13-month backfill from `router_metrics_5m`/`path_metrics_5m`.
2. **Off-site backups**: pg dumps are local-only on the same VM. Ship them to
   S3-compatible storage outside Jogja. Include the `clickhouse-data` volume and
   the gitignored config files.
3. **SMTP unconfigured** (`changeme`). Monthly report email is inert.
4. **Adminer basicauth still uses the password whose bcrypt hash leaked in git
   history.** Rotate it with `caddy hash-password`, edit `caddy/Caddyfile`, then
   `docker compose up -d --force-recreate caddy`.
5. **Grafana Viewer accounts** (`dummy`, `operator`, `grandambarrukmo`) can run
   arbitrary SQL. Audit and remove them (see §6).
6. **ERP integration, both directions, keyed on `customers.external_id`. That
   column does NOT exist yet.**
   - *Inbound tickets/SLA*: the ERP developer delivered one endpoint,
     `GET http://103.217.209.175:8257/api/v1/customer/report?year=YYYY` (basic
     auth; ask the user for creds).
     - Only `year` filters; `month` is ignored. It returns a flat list for all
       ~835 customers.
     - Fields: `cid_number` (→ external_id), `sid_number` (→
       `customer_sla_services.service_id`), `report_type`, `report_start/end`,
       subject/content/actions.
     - User decisions:
       - SLA is derived from `report_type='gangguan'` windows only.
       - The derived SLA is stored editable, and manual edits are STICKY across
         re-syncs (overridden flag).
       - The PDF ticket log lists all three types.
       - The cover KPI shows a breakdown, e.g. "3 / 10".
       - Sync runs daily with `?year=<current>`.
     - Gaps: no ticket number (synthesise `ERP-<cid>-<ts>`), no service name or
       node count, and services with zero incidents never appear.
     - Data needs cleaning: padded ids, U+00A0, HTML entities, end < start.
     - Derived SLA disagrees with manual entries (UNISA Jul: 100.000 vs 99.878).
       **Confirm the official SLA formula/exclusions with the ERP dev before
       automating.**
     - `ERP_SLA_API.md` is our original wish-list contract, not what exists.
       `ERP_API_QUESTIONS.md` holds the questions for the ERP dev.
   - *Outbound per-customer traffic API* (designed and approved in July, never
     built):
     - New read-only `integration-api/` FastAPI container on :8090, routed by
       Caddy `handle /api/v1/*` on the qxm ingestion host.
     - Bearer `ERP_API_KEY`, fail-closed, docs disabled.
     - `GET /api/v1/customers` and
       `GET /api/v1/customers/{external_id}/traffic?from=&to=` return the raw
       5-min series (download/upload bps + bytes), capped at 31 days, with WIB
       offsets.
     - The SQL reuses the uplink-traffic LAG/delta query in `report_lib`'s
       `collect_traffic`.
     - Also needs the `external_id` column + Console field (follow the
       `set_report_email` pattern) and a README contract.
7. **4 routers fail script deploys**: Ro-Agregat-1, THE-UTARA, GREENHOST, mabes.
   DR-AJIBARANG refuses the API. Uninvestigated. A fleet bulk deploy is also
   needed to spread the firmware export wait-loop (bd277cd), which is
   canary-only on INTERCON-PI.
8. **Flow**:
   - Routers 9 (Reseller Wahana) and 26 (Prima Inn) are still unsampled, against
     the policy "sampling is default for all routers".
   - Prima Inn's second public NAT IP (`203.30.236.59`, ~9% of its traffic) is
     dropped from rollups. The user said "leave it"; the real fix is to widen the
     MV internal-side test.
   - Router 7 (Grand Ambarrukmo) has a 3rd active WAN `ether2` that flow doesn't
     cover.
   - Shorten `flows_raw` TTL 7d → 2-3d.
   - Per-client download attribution needs MikroTik `nat-dst-address`, which
     goflow2's default JSON drops. See FLOW_COLLECTION_PLAN.md.
9. Field follow-ups for the user: Kesatuan Bangsa ether4 failing cable (FCS
   errors); Grand Ambarrukmo host `10.100.99.147` doing ~5k SYN/s (report to
   hotel NOC).
10. Parked ideas: richer Ruijie fields (pktLoseRate, fingerprints), MOS-style QoE
    score, server-side pings, `timescaledb-ha` swap for hyperloglog (Melia's
    report is ~13s).

## 5. Rules / user decisions that must not be undone
- **PDF stays as-is.** `report_lib.generate_report` is the PDF's contract;
  portal-only collectors live in `admin-ui/main.py`.
- Portal **never exposes**:
  - `routers.mgmt_host/admin_user/admin_password/auth_token`
  - `router_config_snapshots`
  - `controllers` (incl. base_url)
  - firmware version / update status

  Per-client WiFi detail IS allowed (authenticated, customer owns the network).
  Controller deep links are for operators only.
- Range defaults are per portal section: Health/Wireless 24h, Internet 7d,
  Service monthly. Lazy-load per section (Melia's client-distinct scan alone is
  ~3.6s).
- Flow byte totals are NOT volume truth (sampling). Volume comes from uplink
  interface counters; flow is for composition/ranking. The PDF sampling caveat is
  shown unconditionally.
- Incident detection rules:
  - `internet_down` requires ALL ping targets to fail.
  - The monitoring-gap guard runs first: a fleet-wide quiet window is ours, not
    the customer's.
  - `aps_offline` compares against the site's own median, scaled by estate size.
  - Only `outage` severity counts against availability.
- Every RouterOS script is split v6/v7. Never add syntax to a shared `.rsc`
  without checking v6.
- Router identity: no spaces, and `routers.identity_name` must match the live
  `/system identity` or that router's logs vanish (Loki `host` label).
- Commits are authored `agungnugrahaid`. Don't commit secrets. Don't push (the
  user pushes).

## 6. Gotchas (hard-won)
- **Grafana OSS Viewer can run arbitrary SQL** via `/api/ds/query` against any
  datasource. Never give customers Grafana logins; that's why the portal exists.
  Public dashboards are the only safe Grafana sharing path.
- Single-file bind mounts pin the inode. After editing the Caddyfile:
  `docker compose up -d --force-recreate caddy`.
- RouterOS:
  - The v6 parser fails on v7 syntax even in untaken branches. Diagnose with
    `/system/script/run` via the API, which returns the parse error.
  - Counters ≥1000 render as "1 881" (`numClean` handles it).
  - `/export` can take 14s+.
  - 7.17+ device-mode locks scheduler/fetch and needs physical confirmation.
  - Logging action name must be alphanumeric (`remoteloki`).
  - Ping data is only real on scheduler runs.
  - deploy_lib's immediate `run_script` kicks are best-effort.
- "Router down but its WiFi data is fresh" → suspect ingestion-api 422s first.
  They are logged as `[validation-422]`.
- Collector uses one shared DB connection, so it rolls back on error. Ruijie
  numeric fields can be `""`. The Ruijie api_token dies after 30 min idle, and
  quota is 5000/day (the real scale ceiling, ~16-25 buildings).
- Flow:
  - The collector image must stay on the goflow2 Alpine (musl) base.
  - Any `/ip traffic-flow` change emits a garbage burst; the inserter caps guard
    against it.
  - MV changes = DROP + recreate + TRUNCATE + backfill with the collector paused.
  - Use the CH dictionary `dictGet` with 4 args; the ASN attribute is `org`.
  - Never alias `sum(bytes) AS bytes`.
  - Sampling distorts the up/down split on tiny-flow-churn routers.
- Reports:
  - WeasyPrint must be ≥63.1. Use `table-layout:fixed` with `box-sizing:border-box`.
  - Verify layout by walking the box tree.
  - A font is embedded only if it was rendered. FA7 is vendored as OTF.
  - Don't reintroduce Grafana rendering.
  - In hot loops, `dict.setdefault(k, [None]*n)` is a perf trap.
- Testing admin-ui:
  - It listens on :8082 with no host port and no curl. Use python urllib with a
    no-redirect handler and grab `Set-Cookie` from the login 303 (the cookie is
    `Secure`).
  - Write scripts to a scratch dir and `docker cp` them in; heredoc piped into
    `docker exec` swallows output.
  - Rebuilds wipe the container's `/tmp`.
- Validate Grafana query edits through `/api/ds/query`; provisioning reloads
  every 30s.
- The admin-ui DB session uses `timezone=Asia/Jakarta`. Storage is timestamptz.
  The host VM is UTC. pg-backup `@daily` = 07:00 WIB.

## 7. Health checks
    docker compose ps; docker compose -f docker-compose.flow.yml -p qxmflow ps
    docker logs qxm-collector-1 --tail 20
    docker logs qxm-ingestion-api-1 --tail 50 | grep validation-422
    docker logs qxm-flow-collector --tail 4 | grep inserter     # dropped= counter
    docker logs qxm-flow-sync --tail 6                          # [sync] + [abuse]
    docker exec qxm-pg-backup-1 ls -t /backups/daily | head -3

## 8. Suggested next steps
1. User: `git push` from the VM (13 commits + this file).
2. Set `WEBHOOK_URL`, then build incident Phase D (alert on open/close). This
   closes the freshness-alert gap.
3. Off-site backups (Postgres dumps + clickhouse-data + gitignored configs).
4. Add `customers.external_id` and populate it from ERP `cid_number`. Then
   either the inbound ERP ticket/SLA sync (after the SLA formula is confirmed) or
   the outbound traffic API, whichever the user prioritises.
5. Rotate adminer basicauth; audit Grafana Viewer accounts.
6. Investigate the 4 failing deploys, then run a fleet bulk deploy.
