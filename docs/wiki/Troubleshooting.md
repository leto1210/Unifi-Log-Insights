# Troubleshooting

Common failures with the actual container log line that points at each, and what to do about it.

## Container exits at boot with `Schema migration failed`

Log signature:

```
psycopg2.errors.CantChangeRuntimeParam: parameter "log_autovacuum_min_duration" cannot be changed now
Schema migration failed
[supervisord] WARN exited: receiver (exit status 1; not expected)
```

The runtime `ALTER DATABASE … SET log_autovacuum_min_duration` migration needs superuser privilege to succeed on the target DB and can also fail when the current session doesn't allow it. Fixed in v3.8.0-beta.2+ — the migration is now best-effort (warns and continues). If you're on beta.1 or you built from a commit older than 4c7e45f, upgrade.

## Firewall policies without an id

Some UniFi controllers return firewall policies from the Integration API without an `id` field — usually legacy rules that the zone-based firewall migration did not fully convert. Their logging cannot be toggled from Insights Plus because there is nothing to PATCH.

What you see:

- **Firewall Rules** shows a yellow notice with the number of such policies. They stay in the zone matrix (the gateway still enforces them), but their syslog toggle is disabled.
- **Log detail → Rule Logging** shows "Legacy rule …" when the only matching policy has no id.
- Container logs, once per distinct set: `Integration API returned N firewall policies without an id`.

Fix: toggle syslog for that rule in the UniFi Network app, or recreate the rule there so the controller assigns it an id. The API rejects any non-UUID policy id with `400 Invalid firewall policy id`; in a bulk update those items are counted as failed and the rest still apply.

Older images (before v3.8.0-beta.3) crashed the bulk toggle with `KeyError: 'id'` in `bulk_patch_logging`; upgrade if you see that.

## Ingestion runs but the health check reports 0 logs

1. Confirm the UniFi gateway is reachable and sending: `sudo tcpdump -i <host-iface> -n port 514`. Expect UDP packets from the gateway IP.
2. Check the receiver socket bound: `docker logs unifi-log-insight | grep "listening on UDP port"`. Must say `UDP port 514`.
3. Firewall / NAT on the Docker host may drop the UDP traffic. Test with `nc -u <host-ip> 514` from any machine on the LAN.
4. Docker port mapping: `docker port unifi-log-insight` should list `514/udp -> 0.0.0.0:514`.

## `duplicate key value violates unique constraint` in `_ensure_schema` on boot

Benign — the schema migration retries on rare startup races between the receiver and the API process both trying to run `_ensure_schema` at the same time. There's an advisory lock but the second process still tries the DDL before giving up. If the container comes up healthy afterwards, ignore.

## Dashboard shows "Failed to load…" after a large retention delete

Symptom: `/api/stats/*` (and 24h/7d map queries) return `500` with `QueryCanceled: canceling statement due to statement timeout` in the app log, shortly after a retention run that deleted millions of rows.

Cause: the delete left tens of millions of dead tuples; the autovacuum that follows saturates disk I/O and, until autoanalyze runs, the planner statistics are stale. Check progress with `SELECT phase, heap_blks_scanned, heap_blks_vacuumed, heap_blks_total FROM pg_stat_progress_vacuum;` and `n_dead_tup` / `last_autoanalyze` in `pg_stat_user_tables`.

What to do: use the 1h/6h ranges until the vacuum finishes (can take 45+ minutes on ~80M rows), then click **Refresh Statistics** in Settings > Data if `last_autoanalyze` is still empty. To avoid a single huge burst, `RETENTION_MAX_DELETE_PER_PASS` (default 5M rows) caps each pass — see [Configuration](Configuration.md#retention).

Lasting fix: migrate the table to daily partitions, so retention drops whole days instead of deleting rows — see [Logs table partitioning](Logs-Partitioning).

## Retention cleanup log shows deletes but disk usage doesn't drop

Autovacuum reclaim is scheduled aggressively (`scale_factor=0.01`) but VACUUM only frees space to the filesystem when it can truncate the trailing empty pages. Between big cleanups you'll see WAL and dead tuples pile up. The container runs an explicit `VACUUM ANALYZE logs` after any cleanup that deletes more than `VACUUM_MIN_DELETED` rows (see `receiver/db.py`).

If the DB genuinely won't shrink, check `pg_stat_user_tables.n_dead_tup` for the `logs` table — if it's growing, autovacuum isn't keeping up (raise `autovacuum_vacuum_cost_limit`, or investigate long-held transactions holding the tuples visible).

## MCP tool call returns "MCP server disabled"

`Settings > MCP > Enable MCP server` is off, or `AUTH_ENABLED=false`. Enable both. MCP requires auth to be on so tokens have meaning.

## MCP stats tools time out, or the agent marks the server "unreachable"

Symptom: `get_log_stats` / `get_top_threat_ips` on `24h` or `7d` fail. On releases before 3.8.5-beta.6 the agent only sees `Internal server error`. Some MCP clients count tool errors against the server; Hermes, for example, logs `MCP server 'unifi-log-insight' is unreachable after N consecutive failures` and then blocks every other tool for about a minute. The app log shows `Error fetching stats tables … QueryCanceled: canceling statement due to statement timeout`. The audit log keeps each failed call: `SELECT created_at, detail FROM audit_log WHERE action='api_call' AND (detail->>'success')::bool = false ORDER BY created_at DESC LIMIT 20;`.

Cause: before 3.8.5-beta.7, the per-IP top-N tables (blocked IPs, threat IPs, allowed destinations, active internal IPs) scanned raw `logs`. On a 60 M+ row table, a 7d range seq-scans the whole legacy partition, which takes minutes.

Since 3.8.5-beta.7 these tables come from the hourly rollup (`logs_hourly_ip_stats`). The stats tables transaction gets a 90 s `statement_timeout`. A timeout returns `504 Stats query timed out for time_range=<r>; retry with a shorter range`, so agents can narrow the range instead of retrying.

Right after upgrading, the rollup re-backfills every hour in the background, newest first. Until it reaches the start of a range, that range keeps the raw path and can still time out. To check progress, run `SELECT version, count(*), min(hour), max(hour) FROM logs_hourly_stats_hours GROUP BY version;`. Hours at the current version are done.

## UniFi status shows `connected: false`

Log line:

```
[unifi_api] ERROR: Authentication failed. Check your API key.
```

or:

```
[unifi_api] ERROR: SSL certificate verification failed. Enable "Skip SSL verification" for self-signed certificates.
```

- API key: regenerate in the UniFi controller, paste into Settings > UniFi.
- SSL: for a self-signed cert set `UNIFI_VERIFY_SSL=false` (env) or untick "Verify SSL" in Settings.
- Host: must include the scheme (`https://192.168.1.1`), no trailing slash.

## Logs missing for about a minute after a restart

When the receiver's port closes, a UniFi gateway stops sending for about 60 seconds (the `time-reopen` default of its syslog-ng), queues its logs, then sends them all at once. Logs arriving late after a restart is therefore normal. They are lost only if the burst does not fit in the UDP receive buffer.

The receiver asks for 4 MB, but the Docker host's `net.core.rmem_max` caps it (often at 208 KB). If so, this warning appears at boot:

```text
UDP receive buffer capped at 212992 bytes: log bursts (e.g. after a restart) may be dropped.
```

Raise the limit **on the Docker host** (not in the container), make it persistent, then restart the container:

```bash
sudo sysctl -w net.core.rmem_max=4194304
echo 'net.core.rmem_max=4194304' | sudo tee -a /etc/sysctl.conf
```

To count dropped packets, read the `RcvbufErrors` column: `docker exec unifi-log-insight grep ^Udp: /proc/net/snmp`.

## Container is running but `/api/health` hangs

Almost always DB-side. Check:

```bash
docker exec unifi-log-insight su - postgres -c "psql -c 'SELECT pid, state, wait_event, query FROM pg_stat_activity WHERE state != \\'idle\\';'"
```

If you see a long-running `COUNT(*)` on `logs`, you're on an old image (pre-v3.8.0). Upgrade — `get_stats` uses `pg_class.reltuples` now.

## Docker log volume explodes

The default compose file caps the container's Docker log at 10 MB × 5 rotated files. If you use a custom compose, add:

```yaml
logging:
  driver: json-file
  options:
    max-size: "10m"
    max-file: "5"
```

## Where to look

- Container logs: `docker logs -f unifi-log-insight`
- Health snapshot: `curl -s http://<host>:8090/api/health | jq`
- Direct DB access (embedded mode): `docker exec -it unifi-log-insight su - postgres -c "psql unifi_logs"`
- App logs table (auth cleanup, retention runs, MCP audit): tables `audit_log`, `sessions` in the DB

Still stuck? [Open an issue](https://github.com/leto1210/Unifi-Log-Insights/issues) with the container logs (`docker logs --tail 200`) attached.
