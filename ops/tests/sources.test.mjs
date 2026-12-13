import assert from "node:assert/strict"
import { test } from "node:test"

import {
  historyPage,
  pageBounds,
  pageNumber,
  RUN_PAGE_SIZE,
} from "../lib/pagination.ts"
import { sourceEvents, statusVersions } from "../lib/source-events.ts"
import { TASKS, taskPrompt } from "../lib/agent-task.ts"

test("old run counts open the containing page, with explicit page taking precedence", () => {
  assert.equal(historyPage({ runs: "192" }), 8)
  assert.equal(historyPage({ runs: "193" }), 9)
  assert.equal(historyPage({ page: "2", runs: "192" }), 2)
  for (const raw of [
    undefined,
    "",
    "2e3",
    "-1",
    "0",
    "1.5",
    "9007199254740992",
    ["5"],
  ])
    assert.equal(pageNumber(raw), 1)
  assert.deepEqual(pageBounds(999, 208, RUN_PAGE_SIZE), {
    page: 9,
    pages: 9,
    offset: 192,
  })
  assert.deepEqual(pageBounds(3, 0, RUN_PAGE_SIZE), {
    page: 1,
    pages: 1,
    offset: 0,
  })
})

test("a source updates for its own run, round phases and repair steps, including same-second changes", () => {
  const base = statusVersions(20, "crawling", [], [])
  const partial = statusVersions(20, "crawling", ["other"], [])
  const ready = statusVersions(20, "crawling", ["other", "freebuf"], [])
  assert.notEqual(base(), partial())
  assert.equal(base("freebuf"), partial("freebuf"))
  assert.notEqual(ready("freebuf"), partial("freebuf"))
  assert.notEqual(
    ready(),
    statusVersions(20, "done", ["freebuf", "other"], [])()
  )
  const change = {
    id: 2,
    source: "freebuf",
    state: "analyzing",
    steps: 1,
    updated_at: 27,
    verify: null,
  }
  const before = statusVersions(20, "done", ["freebuf"], [change])
  const after = statusVersions(
    20,
    "done",
    ["freebuf"],
    [{ ...change, steps: 2 }]
  )
  assert.notEqual(before("freebuf"), after("freebuf"))
  assert.equal(before("other"), after("other"))
  assert.match(before(), /^[0-9a-f]{64}$/)
})

test("the SSE stream suppresses repeats, keeps idle connections alive and stops polling on abort", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] })
  const ctrl = new AbortController()
  let checks = 0
  const reader = sourceEvents(ctrl.signal, async () =>
    ++checks > 6 ? "new" : "old"
  ).getReader()
  const read = async () => new TextDecoder().decode((await reader.read()).value)
  assert.equal(await read(), "retry: 5000\n\n")
  assert.equal(await read(), "data: old\n\n")
  for (let i = 0; i < 5; i++) {
    t.mock.timers.tick(3000)
    await Promise.resolve()
  }
  assert.equal(await read(), ": heartbeat\n\n")
  t.mock.timers.tick(3000)
  assert.equal(await read(), "data: new\n\n")
  ctrl.abort()
  t.mock.timers.tick(30000)
  assert.equal(checks, 7)
  await reader.cancel()
})

test("a failed status check closes the stream without exposing backend errors", async () => {
  const reader = sourceEvents(new AbortController().signal, async () => {
    throw new Error("private database details")
  }).getReader()
  await reader.read()
  assert.equal((await reader.read()).done, true)
})

test("the preview and the submitted task name the same source in both languages", () => {
  for (const t of [(en) => en, (_, zh) => zh]) {
    const prompts = TASKS.map((task) => taskPrompt(t, task, "freebuf"))
    assert.equal(new Set(prompts).size, 3)
    for (const text of prompts) assert.match(text, /freebuf/)
  }
})
