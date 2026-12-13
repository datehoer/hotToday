import assert from "node:assert/strict"
import { test } from "node:test"

import { ARCHIVE_DAYS, FRESH_MINUTES, storageReader } from "../lib/storage.ts"

const now = 1_800_000_000
const enabled = ["first", "late", "missing", "new"]

test("last success survives a long outage and probes the inbox only for gaps", async () => {
  const reader = await readerFor({
    current_board: (sql) => {
      assert.doesNotMatch(sql, /payload|5400/)
      return [{ source: "first", captured_at: 41 }]
    },
    board_inbox: (sql, args) => {
      assert.match(sql, /max\(captured_at\)/)
      assert.deepEqual(args, [["late", "missing"]])
      return [{ source: "late", captured_at: 42 }]
    },
  })
  const saved = await reader.lastSaved(["first", "late", "missing"])
  assert.deepEqual([...saved], [["first", 41], ["late", 42]])
  const old = await readerFor({})
  assert.equal((await old.lastSaved(["first"])).size, 0)
})
const position = (source, id, age) => ({
  source,
  source_row_id: String(id),
  captured_at: now - age,
})

const readerFor = (tables, denied = []) =>
  storageReader(async (sql, args) => {
    if (sql.includes("pg_catalog.pg_class")) {
      return Object.keys(tables).map((name) => ({
        name,
        readable: !denied.includes(name),
      }))
    }
    const name = sql.match(/from rank_store\.(\w+)/)?.[1]
    return tables[name](sql, args)
  })

test("an installation with no new tables only needs a catalog query", async () => {
  let calls = 0
  const reader = await storageReader(async () => {
    calls++
    return []
  })
  for (const result of Object.values(await reader.status(enabled)))
    assert.deepEqual(result, { issue: "missing" })
  assert.deepEqual(await reader.round(42), { issue: "missing" })
  assert.equal(calls, 1)
})

test("individual grants and migration errors degrade independently without returning database errors", async () => {
  let deniedReads = 0
  const fail = (code) => {
    throw Object.assign(new Error("private endpoint"), { code })
  }
  const reader = await readerFor(
    {
      current_board: () => {
        deniedReads++
        return []
      },
      history_cursor: () => [position("first", 100, 20)],
      raw_day: () => fail("42703"),
      embedding_job: () => fail("57014"),
      etl_round: () => fail("42501"),
    },
    ["current_board"]
  )
  const data = await reader.status(["first"], now)
  assert.equal(deniedReads, 0)
  assert.deepEqual(data.boards, { issue: "denied" })
  assert.deepEqual(data.history.data, {
    missing: [],
    behind: null,
    latest: now - 20,
  })
  assert.deepEqual(data.archive, { issue: "missing" })
  assert.deepEqual(data.queue, { issue: "unavailable" })
  assert.deepEqual(await reader.round(42), { issue: "denied" })
  assert.doesNotMatch(JSON.stringify(data), /private/)
})

test("a blocked catalog does not report zero coverage or an empty queue", async () => {
  const reader = await storageReader(async () => {
    throw { code: "42501" }
  })
  for (const result of Object.values(await reader.status(enabled)))
    assert.deepEqual(result, { issue: "denied" })
})

test("coverage, exact freshness boundary and history use the right units, even for late arrivals and 64-bit IDs", async () => {
  const argsSeen = []
  const reader = await readerFor({
    current_board: (_, args) => {
      argsSeen.push(args)
      return [
        position("first", "9007199254740993", FRESH_MINUTES * 60),
        position("late", 10, FRESH_MINUTES * 60 + 1),
        position("new", 11, 0),
      ]
    },
    history_cursor: (_, args) => {
      argsSeen.push(args)
      return [
        position("first", "9007199254740992", 5500),
        position("late", 11, 8300),
      ]
    },
  })
  const { boards, history } = await reader.status(enabled, now)
  assert.deepEqual(argsSeen, [[enabled], [enabled]])
  assert.deepEqual(boards.data, {
    missing: ["missing"],
    stale: ["late"],
    future: [],
  })
  assert.deepEqual(history.data, {
    missing: ["missing", "new"],
    behind: ["first"],
    latest: now - 5500,
  })
})

test("future captures are separate from stale boards and current timestamps are valid", async () => {
  const reader = await readerFor({
    current_board: () => [
      position("first", 1, -1),
      position("late", 2, FRESH_MINUTES * 60 + 1),
      position("new", 3, 0),
    ],
  })
  const { boards } = await reader.status(enabled, now)
  assert.deepEqual(boards.data, {
    missing: ["missing"],
    stale: ["late"],
    future: ["first"],
  })
})

test("archive counts survive absent and inaccessible backlog tables", async () => {
  const totals = { blocks: 2, verified: 2, snapshots: 24 }
  const tables = { raw_day: () => [totals] }
  for (const expected of ["missing", "denied"]) {
    if (expected === "denied") tables.raw_pending = () => []
    const reader = await readerFor(tables, ["raw_pending"])
    const { archive, backlog } = await reader.status(enabled)
    assert.deepEqual(archive.data, totals)
    assert.deepEqual(backlog, { issue: expected })
  }
})

test("an archive backlog counts retries even when a retry is scheduled for later", async () => {
  const row = { pending: 5, retry: 2 }
  const reader = await readerFor({ raw_pending: () => [row] })
  const { archive, backlog } = await reader.status([])
  assert.deepEqual(archive, { issue: "missing" })
  assert.deepEqual(backlog, { data: row })
})

test("unmatched boards and cursors have no comparable history lag", async () => {
  const reader = await readerFor({
    current_board: () => [position("first", 1, 0)],
    history_cursor: () => [position("late", 1, 0)],
  })
  const result = await reader.status(["first", "late"], now)
  assert.deepEqual(result.boards.data.missing, ["late"])
  assert.deepEqual(result.history.data.missing, ["first"])
  assert.equal(result.history.data.behind, null)
})

test("zero ETL activity stays distinct from an unrecorded round", async () => {
  const empty = {
    inserted_titles: 0,
    updated_titles: 0,
    captures: 0,
    failed_sources: 1,
  }
  const reader = await readerFor({
    etl_round: (_, [round]) => (round === 24 ? [empty] : []),
  })
  assert.deepEqual(await reader.round(24), { data: empty })
  assert.deepEqual(await reader.round(23), { data: null })
})

test("probes only request metadata, a bounded UTC window and unfinished or failed jobs", async () => {
  const statements = []
  const record = (sql, args) => {
    statements.push({ sql, args })
    return []
  }
  const reader = await readerFor({
    current_board: record,
    history_cursor: record,
    raw_day: record,
    raw_pending: record,
    embedding_job: record,
    etl_round: record,
  })
  await reader.status(enabled)
  await reader.round(42)
  assert.equal(statements.length, 6)
  for (const { sql } of statements) {
    assert.doesNotMatch(
      sql,
      /select\s+\*|payload|last_error|input_sha256|lease_token|hot_topic|rank_store\.capture\b/i
    )
  }
  const archive = statements.find(({ sql }) =>
    sql.includes("rank_store.raw_day")
  )
  assert.deepEqual(archive.args, [ARCHIVE_DAYS])
  assert.match(archive.sql, /day_utc >= .*time zone 'UTC'.*- \$1/i)
  assert.match(archive.sql, /day_utc < .*time zone 'UTC'/i)
  const backlog = statements.find(({ sql }) =>
    sql.includes("rank_store.raw_pending")
  )
  assert.match(backlog.sql, /day_utc < .*time zone 'UTC'/i)
  assert.match(backlog.sql, /count\(\*\) filter \(where attempts > 0\)/i)
  assert.doesNotMatch(backlog.sql, /day_utc >=|next_attempt_at/)
  const queue = statements.find(({ sql }) =>
    sql.includes("rank_store.embedding_job")
  )
  assert.match(
    queue.sql,
    /where status in \('pending','running','retry','failed'\)/
  )
  assert.match(queue.sql, /lease_until <= now\(\)/)
})
