import type { CapacitySample } from "@/lib/capacity"

// Read-only rank_store probes. Keep SQL independent of Next so the same queries
// can be exercised against an isolated PostgreSQL instance or fixtures.
type Query = <T>(sql: string, args?: unknown[]) => Promise<T[]>
type Issue = "missing" | "denied" | "unavailable"
type Result<T> = { data: T } | { issue: Issue }
type Position = { source: string; source_row_id: string; captured_at: number }
type Archive = {
  blocks: number
  snapshots: number
  raw_bytes: number
  compressed_bytes: number
  verified: number
  last_verified: number | null
  latest_day: string | null
  days_behind: number | null
  latest_sources: number
}
type ArchiveBacklog = { pending: number; retry: number }
type Queue = {
  pending: number
  running: number
  retry: number
  ready: number
  expired: number
  failed: number
}
type EtlRound = {
  inserted_titles: number
  updated_titles: number
  captures: number
  failed_sources: number
}

export const FRESH_MINUTES = 90
export const ARCHIVE_DAYS = 30

const tables = [
  "current_board",
  "board_inbox",
  "history_cursor",
  "raw_day",
  "raw_pending",
  "embedding_job",
  "etl_round",
  "capacity_daily",
] as const
type Table = (typeof tables)[number]

function issue(error: unknown): Issue {
  const code = (error as { code?: string } | null)?.code
  if (code === "42501") return "denied"
  if (code === "42P01" || code === "3F000" || code === "42703") return "missing"
  return "unavailable"
}

export async function storageReader(query: Query) {
  // Avoid logging undefined-table errors on every refresh of older installations.
  // Check column-level grants too. The actual SELECT still enforces all privileges.
  let access: Map<Table, boolean> | undefined
  let catalogIssue: Issue = "unavailable"
  try {
    const rows = await query<{ name: Table; readable: boolean }>(
      `select c.relname as name,
              has_schema_privilege(n.oid, 'USAGE') and
              has_any_column_privilege(c.oid, 'SELECT') as readable
         from pg_catalog.pg_class c
         join pg_catalog.pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'rank_store' and c.relname = any($1::text[])
          and c.relkind in ('r', 'p')`,
      [tables]
    )
    access = new Map(rows.map((row) => [row.name, row.readable]))
  } catch (error) {
    catalogIssue = issue(error)
  }

  async function read<T>(
    table: Table,
    load: () => Promise<T>
  ): Promise<Result<T>> {
    if (!access) return { issue: catalogIssue }
    if (!access.has(table)) return { issue: "missing" }
    if (!access.get(table)) return { issue: "denied" }
    try {
      return { data: await load() }
    } catch (error) {
      // A concurrent migration, permission change or timeout only affects this probe.
      return { issue: issue(error) }
    }
  }

  async function round(at: number) {
    return read("etl_round", async () => {
      const [row] = await query<EtlRound>(
        `select inserted_titles, updated_titles, captures, failed_sources
           from rank_store.etl_round where round_at = $1`,
        [at]
      )
      return row ?? null
    })
  }

  async function status(enabled: string[], now = Date.now() / 1000) {
    const [boards, history, archive, backlog, queue] = await Promise.all([
      read("current_board", () =>
        query<Position>(
          `select source, source_row_id::text, captured_at
           from rank_store.current_board where source = any($1::text[])`,
          [enabled]
        )
      ),
      read("history_cursor", () =>
        query<Position>(
          `select source, source_row_id::text, captured_at
           from rank_store.history_cursor where source = any($1::text[])`,
          [enabled]
        )
      ),
      read("raw_day", async () => {
        // Only metadata for complete UTC days. No block is read or reverified here.
        const [row] = await query<Archive>(
          `with recent as (
             select day_utc, row_count, raw_bytes, compressed_bytes, verified_at,
                    verified_at is not null and checksum ~ '^[0-9a-f]{64}$' as verified
               from rank_store.raw_day
              where day_utc >= (now() at time zone 'UTC')::date - $1::int
                and day_utc < (now() at time zone 'UTC')::date
           )
           select count(*) as blocks, coalesce(sum(row_count), 0) as snapshots,
                  coalesce(sum(raw_bytes), 0)::bigint as raw_bytes,
                  coalesce(sum(compressed_bytes), 0)::bigint as compressed_bytes,
                  count(*) filter (where verified) as verified,
                  extract(epoch from max(verified_at) filter (where verified))::bigint as last_verified,
                  to_char(max(day_utc), 'YYYY-MM-DD') as latest_day,
                  (now() at time zone 'UTC')::date - 1 - max(day_utc) as days_behind,
                  count(*) filter (where day_utc = (select max(day_utc) from recent)) as latest_sources
             from recent`,
          [ARCHIVE_DAYS]
        )
        return row
      }),
      read("raw_pending", async () => {
        // The backlog can predate the archive totals window. Today's open UTC
        // day already has rows, and failed jobs can still be in backoff.
        const [row] = await query<ArchiveBacklog>(
          `select count(*) as pending,
                  count(*) filter (where attempts > 0) as retry
             from rank_store.raw_pending
            where day_utc < (now() at time zone 'UTC')::date`
        )
        return row
      }),
      read("embedding_job", async () => {
        // Match the queue's partial index, excluding all completed/skipped jobs.
        const [row] = await query<Queue>(
          `select count(*) filter (where status = 'pending') as pending,
                  count(*) filter (where status = 'running') as running,
                  count(*) filter (where status = 'retry') as retry,
                  count(*) filter (where status in ('pending','retry') and next_attempt_at <= now()) as ready,
                  count(*) filter (where status = 'running' and lease_until <= now()) as expired,
                  count(*) filter (where status = 'failed') as failed
             from rank_store.embedding_job
            where status in ('pending','running','retry','failed')`
        )
        return row
      }),
    ])

    const current =
      "data" in boards ? new Map(boards.data.map((r) => [r.source, r])) : null
    const cursors =
      "data" in history ? new Map(history.data.map((r) => [r.source, r])) : null
    const missing = enabled.filter((id) => !current?.has(id))
    const stale = enabled.filter((id) => {
      const board = current?.get(id)
      return board && now - board.captured_at > FRESH_MINUTES * 60
    })
    const future = enabled.filter((id) => {
      const board = current?.get(id)
      return board && board.captured_at > now
    })
    // A late arrival can advance the cursor past the board without changing its
    // capture time. Compare bigint IDs as integers, never as timestamps or floats.
    const behind: string[] = []
    let compared = false
    for (const id of enabled) {
      const board = current?.get(id)
      const cursor = cursors?.get(id)
      if (!board || !cursor) continue
      compared = true
      if (BigInt(cursor.source_row_id) < BigInt(board.source_row_id))
        behind.push(id)
    }
    return {
      boards: "issue" in boards ? boards : { data: { missing, stale, future } },
      history:
        "issue" in history
          ? history
          : {
              data: {
                missing: enabled.filter((id) => !cursors?.has(id)),
                behind: compared ? behind : null,
                latest: history.data.reduce(
                  (max, row) => Math.max(max, row.captured_at),
                  0
                ),
              },
            },
      archive,
      backlog,
      queue,
    }
  }

  async function capacity() {
    return read("capacity_daily", () =>
      query<CapacitySample>(
        `select extract(epoch from sampled_at)::float8 as sampled_at,
                database_bytes, parts, mount_host, mount_path, mount_device,
                total_bytes, free_bytes
           from rank_store.capacity_daily
          order by day_utc desc limit 31`
      )
    )
  }

  // An outage can outlast the console's recent run history. Prefer the
  // last successful time even when it is older than the freshness warning.
  async function lastSaved(ids: string[]) {
    const times = new Map<string, number>()
    for (const table of ["current_board", "board_inbox"] as const) {
      const missing = ids.filter((id) => !times.has(id))
      if (!missing.length) break
      const result = await read(table, () =>
        query<{ source: string; captured_at: number }>(
          `select source, max(captured_at) as captured_at
           from rank_store.${table}
           where source = any($1::text[])
             and captured_at between 0 and floor(extract(epoch from now()))::bigint
           group by source`,
          [missing]
        )
      )
      if ("data" in result)
        for (const row of result.data) times.set(row.source, row.captured_at)
    }
    return times
  }

  return { round, status, capacity, lastSaved }
}
