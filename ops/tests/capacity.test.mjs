import assert from "node:assert/strict"
import { test } from "node:test"
import { capacitySummary } from "../lib/capacity.ts"
import { storageReader } from "../lib/storage.ts"

const day = 86400
const now = Date.UTC(2026, 7, 18, 12) / 1000
function samples(n) {
  return Array.from({ length: n }, (_, i) => ({
    sampled_at: now - day * i,
    database_bytes: 10000 - 10 * i,
    parts: { sources: 100 + 2 * i, topics: 1000, history: 500 - i },
    mount_host: "db",
    mount_path: "/data",
    mount_device: "1",
    total_bytes: 200000,
    free_bytes: 50000 + i * 100,
  }))
}

test("the capacity probe only reads 31 stored samples and never measures live objects", async () => {
  const rows = samples(31)
  const reader = await storageReader(async (sql) => {
    if (sql.includes("pg_catalog.pg_class"))
      return [{ name: "capacity_daily", readable: true }]
    assert.match(
      sql,
      /from rank_store\.capacity_daily\s+order by day_utc desc limit 31/i
    )
    assert.doesNotMatch(sql, /select\s+\*|pg_\w+_size|insert|update|delete/i)
    return rows
  })
  assert.deepEqual(await reader.capacity(), { data: rows })
})

test("missing, inaccessible and failed samples stay isolated from other storage probes", async () => {
  for (const [issue, code] of [
    ["missing", "42P01"],
    ["denied", "42501"],
    ["unavailable", "57014"],
  ]) {
    const reader = await storageReader(async (sql) => {
      if (sql.includes("pg_catalog.pg_class"))
        return ["capacity_daily", "etl_round"].map((name) => ({
          name,
          readable: true,
        }))
      if (sql.includes("rank_store.etl_round")) return [{ captures: 2 }]
      throw Object.assign(new Error("private endpoint"), { code })
    })
    assert.deepEqual(await reader.capacity(), { issue })
    assert.deepEqual(await reader.round(1), { data: { captures: 2 } })
  }
  const missing = await storageReader(async () => [])
  assert.deepEqual(await missing.capacity(), { issue: "missing" })
})

test("rates handle decreases, flat series and the database remainder without double counting", () => {
  const s = capacitySummary(samples(31), now)
  assert.deepEqual(s.database, { bytes: 10000, week: 10, month: 10 })
  assert.deepEqual(s.part("sources"), { bytes: 100, week: -2, month: -2 })
  assert.deepEqual(s.part("topics"), { bytes: 1000, week: 0, month: 0 })
  assert.deepEqual(s.part("history"), { bytes: 500, week: 1, month: 1 })
  assert.deepEqual(s.other, { bytes: 8400, week: 11, month: 11 })
  assert.equal(s.disk.dailyUse, 100)
  assert.equal(s.daysLeft, 500)
  assert.equal(s.part("uninstalled").bytes, null)
})

test("insufficient, skipped or future samples do not create rates or projections", () => {
  assert.equal(capacitySummary([], now), null)
  const gap = samples(31)
  gap.splice(4, 1)
  for (const rows of [
    samples(1),
    samples(7),
    gap,
    samples(31).map((s) => ({ ...s, sampled_at: s.sampled_at + 1 })),
  ]) {
    const s = capacitySummary(rows, now)
    assert.equal(s.database.week, null)
    assert.equal(s.database.month, null)
    assert.equal(s.daysLeft, null)
  }
  assert.equal(capacitySummary(samples(8), now).database.week, 10)
  assert.equal(capacitySummary(samples(30), now).database.month, null)
  const changed = samples(31)
  delete changed[4].parts.history
  const s = capacitySummary(changed, now)
  assert.deepEqual(s.part("history"), { bytes: 500, week: null, month: null })
  assert.equal(s.part("topics").month, 0)
})

test("the denominator uses real elapsed time and rejects windows substantially shorter than a week", () => {
  const rows = samples(8)
  rows[7].sampled_at += day / 4
  assert.equal(capacitySummary(rows, now).database.week, 70 / 6.75)
  rows[0].sampled_at -= day / 3
  assert.equal(capacitySummary(rows, now).database.week, null)
})

test("no disk estimate for stale readings, free-space recovery, resize or a different filesystem", () => {
  for (const [key, value] of [
    ["mount_host", "other"],
    ["mount_device", "2"],
    ["mount_path", "/other"],
    ["total_bytes", 201000],
    ["free_bytes", null],
  ]) {
    const rows = samples(8)
    rows[3][key] = value
    const s = capacitySummary(rows, now)
    assert.equal(s.daysLeft, null)
    assert.equal(s.disk.dailyUse, null)
    assert.equal(s.database.week, 10)
  }
  for (const free of [49999, 50000]) {
    const rows = samples(8)
    rows[7].free_bytes = free
    assert.equal(capacitySummary(rows, now).daysLeft, null)
  }
  const stale = capacitySummary(samples(8), now + 2 * day + 1)
  assert.equal(stale.stale, true)
  assert.equal(stale.daysLeft, null)
  const rows = samples(8)
  rows[0].free_bytes = null
  rows[0].database_bytes = 1
  const s = capacitySummary(rows, now)
  assert.equal(s.disk, null)
  assert.equal(s.other.bytes, null)
})
