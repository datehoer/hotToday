# hotToday ops console

**English** · [简体中文](README.zh-CN.md) · [Project README](../README.md)

The Next.js console for collection rounds, source health, AI repairs and conversations, service status and configuration. It lives in `ops/` and is deployed separately from the Python crawler image. [See the example screenshots](../README.md#ops-console).

## Local setup

Use Node.js 22 and pnpm. Install dependencies, then create an ignored `.env.local` in this directory:

```dotenv
PGHOST=127.0.0.1
PGPORT=5432
PGDATABASE=hotday
PGUSER=hottoday_readonly
PGPASSWORD=''
AUTH_USER=admin
AUTH_PASSWORD_HASH=''
AUTH_SECRET=''
REDIS_URL=redis://127.0.0.1:6379
HOTTODAY_DIR=/absolute/path/to/hotToday
SUBPOOL_CONF=/absolute/path/to/subpool.conf
SUBPOOL_STATS=http://127.0.0.1:9090/stats
```

Set your own database password and authentication values. The console uses node-postgres's `PGHOST`/`PGPASSWORD` names; the Python configuration template uses `PG_HOST`/`PG_PASSWORD` instead. The database role needs read access to `ops`, source tables and `hot_topic`, including tables created by later crawler runs.

Generate `AUTH_SECRET` locally:

```bash
node -e 'console.log(require("node:crypto").randomBytes(32).toString("base64url"))'
```

For `AUTH_PASSWORD_HASH`, run the following in Bash. The password is read without echoing or putting it in the command arguments; copy the resulting `scrypt:…` value into `.env.local`:

```bash
read -r -s -p 'New admin password: ' OPS_PASSWORD
printf '\n'
printf '%s' "$OPS_PASSWORD" | node -e 'const c=require("node:crypto");let p="";process.stdin.on("data",d=>p+=d).on("end",()=>{const s=c.randomBytes(16);console.log("scrypt:"+s.toString("base64url")+":"+c.scryptSync(p,s,64).toString("base64url"))})'
unset OPS_PASSWORD
```

```bash
pnpm install --frozen-lockfile
pnpm dev --hostname 127.0.0.1
```

The console reads `ops.round` and `ops.run` written by the crawler, source snapshot tables, `hot_topic`, and repair/chat records. Run the crawler against your database to populate them before using the dashboard.

## Collection storage

From **Overview**, open **Collection storage** on the Status page. Coverage uses enabled sources recorded in the latest completed round. Expand the counts to inspect missing boards, stale boards (older than 90 minutes), boards with future timestamps and sources with missing or lagging history. A cursor trails a board when its source row ID is smaller. Late captures can advance the cursor without replacing the board.

Daily archive totals cover the last 30 complete UTC days. The gap compares the newest archived date across sources with yesterday in UTC. A retention window can leave an intentional gap. Verification counts use the stored SHA-256 and verification timestamp. Refreshing the page never downloads or decompresses blocks. The archive backlog counts each source and completed UTC date still awaiting publication, including dates older than 30 days. Jobs with a previous failure count toward retries even during backoff. Today's open UTC date is excluded.

Embedding queue counts exclude completed and skipped jobs. Ready jobs include pending and retry jobs due now, and expired leases are a subset of running jobs.

**Titles processed** counts upserts, including updates. Overview and round details show inserts, updates, captured snapshots and cleaning failures separately when the crawler records a matching `rank_store.etl_round`. The console keeps the existing totals for older rounds.

Apply the following grants only for installed tables, substituting your read-only role. Missing tables, incomplete migrations and insufficient access affect only the related metrics. No board contents, compressed data, job inputs or credentials are needed.

```sql
GRANT USAGE ON SCHEMA rank_store TO hottoday_readonly;
GRANT SELECT (source, source_row_id, captured_at) ON rank_store.current_board TO hottoday_readonly;
GRANT SELECT (source, source_row_id, captured_at) ON rank_store.history_cursor TO hottoday_readonly;
GRANT SELECT (round_at, inserted_titles, updated_titles, captures, failed_sources) ON rank_store.etl_round TO hottoday_readonly;
GRANT SELECT (day_utc, row_count, raw_bytes, compressed_bytes, checksum, verified_at) ON rank_store.raw_day TO hottoday_readonly;
GRANT SELECT (day_utc, attempts) ON rank_store.raw_pending TO hottoday_readonly;
GRANT SELECT (status, next_attempt_at, lease_until) ON rank_store.embedding_job TO hottoday_readonly;
```

## Database capacity

Open **Overview → Database capacity** or visit `/status#capacity`. Sampling is off by default. From the project root, preview with `python -m etl.capacity`. Follow the [migration and least-privilege grants](../docs/capacity.md) before scheduling `python -m etl.capacity --apply` once daily. The 7-day and 30-day daily averages require 8 and 31 consecutive samples respectively. Only set `--db-mount` on the database host after verifying its filesystem. Time to full uses the observed change in available space across that filesystem.

## Runtime integration

- **Configuration:** `task.py --config` runs inside the `hottoday-spider` container. Source files are read from `HOTTODAY_DIR`, with embedded credentials masked in the source viewer.
- **Administrative actions:** approval, rejection, reverting, chat and repair settings invoke `repair.py` inside that container. The console's OS user needs the appropriate Docker access; the console does not use its read-only database role to apply those changes.
- **Provider keys:** model settings live in `ops.setting`. Saving a new key writes `HOT_REPAIR_KEY` into the crawler's local `.env`, not the database. Set your own API base and model before supplying a provider key.
- **Service status:** PostgreSQL, Redis INFO and the proxy pool's statistics endpoint are checked on request. Configure `REDIS_URL` and `SUBPOOL_STATS` for your deployment.
- **Proxy configuration:** `SUBPOOL_CONF` supplies the proxy pool's editable settings and subscriptions. Saving requires file permissions and permission to restart the configured `subpool` systemd service. Authenticated administrators can view complete subscription URLs, including their tokens.
- **Sandbox:** repair analysis uses an unprivileged account and OS-level network isolation. Configure the firewall and sandbox proxy described in `repair.py` before enabling browser/external-program tools; the worker checks whether the isolation is active.

## Source navigation and live updates

- Source details show 24 runs per page. The page selector jumps directly to older runs. Legacy links such as `?runs=192` open page 8, which contains the 192nd run.
- Config lists 20 sources per page in key order. Search matches directory names before the crawler opens manifests for the requested page. **Show sources using proxies** reads the full catalog on demand. Only the AI repair settings tab requests the model list.
- Choose a source in a new AI agent chat or open **Ask AI** on its detail page. Choose Diagnose, Fix or Optimize. Follow-ups stay with that source and applying changes still requires approval. Start another chat to switch sources. Leave the selection empty to ask general questions or add sources.
- Overview, Sources and source details subscribe to the authenticated `/api/source-events` stream. The server checks run and repair progress every three seconds, sharing checks across tabs in the same process. Clients fetch fresh page data on changes, pause hidden tabs and fall back to 30-second checks on connection errors.

Deploy the matching `task.py`, `plugins.py` and `repair.py` to the crawler container before rebuilding and restarting the console. No database migration is needed. Disable proxy buffering and caching for the stream and set the read timeout above the 15-second heartbeat. The handler sends `X-Accel-Buffering: no`.

## Authentication and reverse proxy

There is one account configured by `AUTH_USER`, `AUTH_PASSWORD_HASH` and `AUTH_SECRET`, with no registration flow. Middleware, console pages and database reads all check authentication. Changing the password hash or session secret invalidates existing sessions.

Login requires a five-character image code: case-insensitive, valid for five minutes and consumed on every attempt. The browser receives a PNG and an opaque HttpOnly cookie; the answer digest stays in server memory. Images use the bundled OFL-licensed font, `svg-captcha` and `sharp`. Issuance is limited to 30 images per IP per five minutes, and failed verification counts toward the login limit.

The current challenge store runs in one process; use shared storage before running multiple instances. A restart invalidates outstanding image codes.

Serve the console behind HTTPS, keeping Next.js on loopback. Rate limiting trusts `CF-Connecting-IP`: the reverse proxy must validate the visitor address and overwrite that header, for example with `proxy_set_header CF-Connecting-IP $remote_addr;`. Behind Cloudflare, configure trusted Cloudflare ranges and `real_ip_header CF-Connecting-IP` first; the real-IP module alone does not overwrite the forwarded header.

## Production and checks

```bash
pnpm build
pnpm start --hostname 127.0.0.1 --port 3210
```

Point your process manager or `hottoday-ops` systemd service at this directory and proxy your own hostname, such as `ops.example.com`, to the loopback listener. Rebuild before restarting the service after a code change. The crawler image excludes `ops/`.

```bash
pnpm test:auth
pnpm test:storage
pnpm test:sources
pnpm typecheck
pnpm lint
```

For documentation captures with fictional data, see [docs/examples](../docs/examples/README.md).

## Collection center

Start the [internal collection service](../docs/content-service.md) and set `HOTDAY_API_URL`, `HOTDAY_READ_TOKEN` and `HOTDAY_WRITE_TOKEN` in the console's server-only environment. Restart the console and open `/collection` after signing in. Use loopback HTTP on one machine or a private HTTPS origin across machines. The console can refresh a source, retry a failed detail, change or reset its interval, inspect quality and compare recent versions. The AI action prepares a draft for review.

The overview shows success counts for the last 24 hours and seven days. Completed batches with saved results count as successful, including batches with summaries only. Single article lookups and network tests are excluded. Source details show index and article outcomes, publication dates, restrictions, request attempts and response counts by route. Older runs may lack per-request traces.

Open **Collection → source → Network settings** to adjust the HTTP client, route, timeout and retries or restore the source defaults. The comparison runs in the worker and refreshes automatically. It never saves articles or rankings. Specialized plugins keep their own client and use a public homepage for connectivity checks. Apply the [collector schema and proxy settings](../docs/content-service.md#单独设置一个来源的采集网络) before upgrading.
