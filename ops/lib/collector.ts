import "server-only"
import { requireUser } from "@/lib/auth"

export type Failure = {
  stage: string
  reason: string
  status?: number
  url?: string
  host?: string
}
export type Counts = {
  attempted?: number
  board_items?: number
  article?: number
  lead?: number
  dataset?: number
  abstract?: number
  new_articles?: number
  updated_articles?: number
  errors?: Failure[]
  network?: {
    requests: number
    paths: string[]
    elapsed_ms: number
    status?: number | null
  }
}
export type Source = {
  type: string
  source: string
  name: string
  category: string
  enabled: boolean
  disabled_reason?: string
  interval_seconds: number
  schedule_overridden: boolean
  public_board: boolean
  status: string
  data_status: string
  last_success_at: string | null
  last_attempt_at: string | null
  stats: Counts
  error_count: number
}
export type Run = {
  id: number
  state: string
  queued_at: string
  finished_at: string | null
  stats: Counts
  url: string
}
export type Article = {
  id: number
  version_id: number
  hot_label: string
  hot_url: string
  content?: string
  article_kind: string
  fetched_at: string
  article_credit?: string
  source_record?: Record<string, unknown>
}
export type Latest = Source & {
  items: Article[]
  board: { hot_label: string; hot_url: string; board_rank: number }[] | null
}
export type Quality = {
  day: string
  articles: number
  datasets: number
  attempted: number
  leads: number
  errors: number
  new_articles: number
  runs: number
  failures: number
}
export type Job = {
  collection_id: string
  status: string
  runs: {
    source: string
    state: string
    stats: Counts
    result?: { items: Article[] }
  }[]
}

export const validKey = (key: string) => /^[a-z0-9_]{1,80}$/.test(key)

export async function collector<T>(
  path: string,
  method: "GET" | "POST" | "PATCH" = "GET",
  body?: unknown
): Promise<T | null> {
  await requireUser()
  const token =
    method === "GET"
      ? process.env.HOTDAY_READ_TOKEN
      : process.env.HOTDAY_WRITE_TOKEN
  const url = process.env.HOTDAY_API_URL
  if (!url || !token) return null
  try {
    const origin = new URL(url)
    if (
      origin.username ||
      origin.password ||
      origin.search ||
      origin.hash ||
      origin.pathname !== "/"
    )
      return null
    if (
      origin.protocol !== "https:" &&
      !(
        origin.protocol === "http:" &&
        ["localhost", "127.0.0.1", "[::1]"].includes(origin.hostname)
      )
    )
      return null
    const response = await fetch(origin.origin + "/internal/v1/" + path, {
      cache: "no-store",
      redirect: "error",
      method,
      signal: AbortSignal.timeout(12000),
      headers: {
        Authorization: "Bearer " + token,
        "Content-Type": "application/json",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    return response.ok ? ((await response.json()) as T) : null
  } catch {
    return null
  }
}

export type NetworkResult = {
  client: string
  route: string
  outcome: "skipped" | "failed" | "parsed" | "reachable"
  reason?: string | null
  host?: string
  status?: number
  ms?: number
  bytes?: number
  items?: number | null
}

export type SourceNetwork = {
  policy: {
    client: string
    route: string
    retries: number | null
    timeout_seconds: number | null
  }
  scope: "index" | "board" | "homepage" | "unavailable"
  default_client: string
  default_route: string
  switchable: boolean
  subpool_configured: boolean
  test_timeout: number
  test: {
    state: "queued" | "running" | "done" | "failed"
    queued_at: string
    finished_at: string | null
    results: NetworkResult[]
  } | null
}
