import Link from "next/link"
import {
  RiArrowRightSLine,
  RiChatAiLine,
  RiRefreshLine,
} from "@remixicon/react"
import { PageHeader, PageTitle } from "@/components/ops"
import { AutoRefresh } from "@/components/ops-client"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { getT } from "@/lib/ops"
import {
  collector,
  validKey,
  type Source,
  type SourceNetwork,
  type Latest,
  type Run,
  type Quality,
  type Job,
  type Article,
} from "@/lib/collector"
import type { Translate } from "@/lib/i18n"
import { changeCollection } from "./actions"
import { NetworkPanel } from "./network"
import { fullTextRate, label, rate, Requests, RunQuality } from "./run-quality"

type Params = {
  source?: string
  view?: string
  q?: string
  job?: string
  notice?: string
  article?: string
}
const field = "h-9 rounded-md border bg-background px-3 text-sm"
const states: Record<string, [string, string]> = {
  healthy: ["Healthy", "正常"],
  ok: ["OK", "成功"],
  unseen: ["Not collected", "未采集"],
  queued: ["Queued", "排队中"],
  running: ["Running", "采集中"],
  failed: ["Failed", "失败"],
  partial: ["Partial", "部分异常"],
  stale: ["Out of date", "待更新"],
  disabled: ["Disabled", "未启用"],
  succeeded: ["Complete", "已完成"],
  partial_success: ["Partial success", "部分成功"],
}
function State({ status, t }: { status: string; t: Translate }) {
  const color =
    (
      {
        healthy: "bg-emerald-500",
        ok: "bg-emerald-500",
        failed: "bg-red-500",
        stale: "bg-amber-500",
        partial: "bg-amber-500",
        running: "bg-blue-500",
        queued: "bg-blue-500",
      } as Record<string, string>
    )[status] ?? "bg-muted-foreground/40"
  return (
    <span className="inline-flex items-center gap-2 text-sm">
      <span className={"size-2 rounded-full " + color} />
      {states[status] ? t(...states[status]) : status}
    </span>
  )
}
function unavailable(t: Translate) {
  return (
    <div className="p-6 text-sm text-muted-foreground" role="status">
      {t(
        "Collection service unavailable. Check the service and its connection settings.",
        "采集服务暂时无法连接，请检查服务状态和内部接口配置。"
      )}
    </div>
  )
}
const when = (t: Translate, date: string | null) =>
  date ? t.time(Date.parse(date) / 1000) : "—"

export default async function Collection({
  searchParams,
}: {
  searchParams: Promise<Params>
}) {
  const query = await searchParams
  const t = await getT()
  const key = query.source && validKey(query.source) ? query.source : null
  return (
    <>
      <PageHeader
        crumbs={
          key
            ? [
                [t("Ops", "运维"), "/"],
                [t("Collection", "采集中心"), "/collection"],
                [key],
              ]
            : [[t("Ops", "运维"), "/"], [t("Collection", "采集中心")]]
        }
      />
      {key ? <Detail source={key} query={query} /> : <Overview query={query} />}
    </>
  )
}
async function Overview({ query }: { query: Params }) {
  const t = await getT()
  const data = await collector<{ items: Source[] }>("sources")
  if (!data) return unavailable(t)
  const all = data.items
  const views = [
    ["all", t("All sources", "全部来源"), all],
    ["press", t("Editorial", "杂志"), all.filter((s) => s.type !== "board")],
    ["board", t("Boards", "热榜"), all.filter((s) => s.public_board)],
    [
      "attention",
      t("Needs review", "需检查"),
      all.filter((s) => ["failed", "stale", "partial"].includes(s.status)),
    ],
    [
      "active",
      t("In progress", "进行中"),
      all.filter((s) => ["queued", "running"].includes(s.status)),
    ],
  ] as const
  const [view, , items] = views.find(([v]) => v === query.view) ?? views[0]
  const q = (query.q ?? "").trim().slice(0, 80).toLowerCase()
  const rows = items.filter((s) =>
    (s.name + " " + s.source + " " + s.category).toLowerCase().includes(q)
  )
  return (
    <div className="flex min-w-0 flex-col gap-5 p-4 md:p-6">
      <PageTitle title={t("Collection", "采集中心")}>
        {t(
          "The most recent run and last successful data for each source.",
          "按来源检查最近一次运行和上一次成功取得的数据。"
        )}
      </PageTitle>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        {views.map(([v, label, set]) => (
          <Link
            key={v}
            aria-current={view === v ? "page" : undefined}
            className={
              "flex flex-col gap-2 rounded-xl border p-4 hover:bg-accent " +
              (view === v ? "border-foreground bg-muted/60" : "")
            }
            href={"/collection?" + new URLSearchParams({ view: v, q })}
          >
            <span className="text-sm text-muted-foreground">{label}</span>
            <strong className="text-2xl font-semibold tabular-nums">
              {set.length}
            </strong>
          </Link>
        ))}
      </div>
      <form className="flex flex-wrap items-center gap-2">
        <input name="view" value={view} type="hidden" />
        <input
          name="q"
          className={field + " w-full sm:max-w-80"}
          aria-label={t("Search sources", "搜索来源")}
          placeholder={t("Name, key or category", "来源名称、标识或分类")}
          defaultValue={q}
        />
        <Button type="submit">{t("Search", "搜索")}</Button>
        {q && (
          <Link className="text-sm underline" href={"/collection?view=" + view}>
            {t("Clear", "清除")}
          </Link>
        )}
      </form>
      <Table aria-label={t("Collection results", "采集结果")}>
        <TableHeader>
          <TableRow>
            {[
              t("Source", "来源"),
              t("Status", "状态"),
              t("Last success", "上次成功"),
              t("24h success", "24 小时成功率"),
              t("24h full text", "24 小时全文率"),
              t("7d success", "7 天成功率"),
              t("Board items", "热榜条目"),
              t("Articles", "正文"),
              t("Summaries only", "仅摘要"),
              t("Datasets", "数据集"),
              t("Links only", "仅线索"),
              t("Errors", "异常"),
              t("Interval (min)", "间隔（分）"),
            ].map((label, i) => (
              <TableHead className={i > 2 ? "text-right" : ""} key={label}>
                {label}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((s) => (
            <TableRow key={s.source}>
              <TableCell>
                <Link
                  href={"/collection?source=" + s.source}
                  className="flex items-center gap-1 font-medium hover:underline"
                >
                  {s.name}
                  <RiArrowRightSLine className="size-4 text-muted-foreground" />
                </Link>
                <p className="text-xs text-muted-foreground">{s.source}</p>
              </TableCell>
              <TableCell>
                <State status={s.status} t={t} />
                {s.stats.quality && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {label(t, s.stats.quality.content)}
                    {s.last_error && " · " + label(t, s.last_error)}
                  </p>
                )}
              </TableCell>
              <TableCell>
                {when(t, s.last_success_at)}
                {s.enabled && (
                  <p
                    className={
                      s.data_status === "fresh"
                        ? "text-xs text-muted-foreground"
                        : "text-xs text-amber-700 dark:text-amber-400"
                    }
                  >
                    {label(t, s.data_status)}
                  </p>
                )}
              </TableCell>
              {[
                rate(s, "24h"),
                fullTextRate(s),
                rate(s, "7d"),
                s.stats.board_items,
                s.stats.article,
                s.stats.quality?.summaries,
                s.stats.dataset,
                s.stats.lead == null
                  ? null
                  : Math.max(
                      0,
                      s.stats.lead - (s.stats.quality?.summaries ?? 0)
                    ),
                s.stats.quality?.issues ?? s.error_count,
                s.interval_seconds / 60,
              ].map((v, i) => (
                <TableCell className="text-right tabular-nums" key={i}>
                  {v ?? "—"}
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {!rows.length && (
        <p className="p-4 text-center text-sm text-muted-foreground">
          {t("No matching sources", "没有匹配的来源")}
        </p>
      )}
    </div>
  )
}

async function Detail({ source, query }: { source: string; query: Params }) {
  const t = await getT()
  const path = "/collection?source=" + source
  const [s, history, quality, network, job] = await Promise.all([
    collector<Latest>("sources/" + source + "/latest?include=metadata"),
    collector<{ items: Run[] }>("sources/" + source + "/history"),
    collector<{ items: Quality[] }>("quality?sources=" + source + "&days=14"),
    collector<SourceNetwork>("sources/" + source + "/network"),
    query.job && /^[a-f0-9-]{36}$/.test(query.job)
      ? collector<Job>("collections/" + query.job + "/results?include=metadata")
      : null,
  ])
  if (!s || !history || !quality) return unavailable(t)
  const active = job?.runs.some((r) => r.source === source) ? job : null
  const busy = !!active && ["queued", "running"].includes(active.status)
  const items = [...s.items]
  for (const item of active?.runs.find((r) => r.source === source)?.result
    ?.items ?? []) {
    if (!items.some((i) => i.id === item.id)) items.unshift(item)
  }
  const selected = items.find((i) => String(i.id) === query.article)
  const versions = selected
    ? await collector<{ items: Article[] }>(
        "articles/" + selected.id + "/versions?limit=10"
      )
    : null
  const title = t("Collection history", "最近采集")
  return (
    <div className="flex min-w-0 flex-col gap-5 p-4 md:p-6">
      {(busy ||
        ["running", "queued"].includes(network?.test?.state ?? "") ||
        ["running", "queued"].includes(s.status)) && (
        <AutoRefresh seconds={4} />
      )}
      <PageTitle
        title={
          <>
            {s.name}
            <State t={t} status={s.status} />
          </>
        }
        aside={
          <div className="flex flex-wrap items-center gap-2">
            <Button
              variant="outline"
              nativeButton={false}
              render={
                <Link
                  href={
                    s.public_board
                      ? "/agent?source=" + source
                      : "/agent?collection=" + source
                  }
                />
              }
            >
              <RiChatAiLine />
              {t("Ask AI", "交给 AI 助手")}
            </Button>
            {s.enabled && (
              <form action={changeCollection}>
                <input type="hidden" name="source" value={source} />
                <Button
                  type="submit"
                  name="action"
                  value="refresh"
                  disabled={busy}
                >
                  <RiRefreshLine />
                  {t("Collect now", "立即采集")}
                </Button>
              </form>
            )}
          </div>
        }
      >
        {source} · {t("Last success", "上次成功")} {when(t, s.last_success_at)}{" "}
        ·{" "}
        {s.public_board
          ? t("Public board", "热榜来源")
          : t("Internal use", "仅供内部使用")}
      </PageTitle>
      {s.disabled_reason && !s.enabled && (
        <p className="text-sm text-muted-foreground">{s.disabled_reason}</p>
      )}
      <RunQuality s={s} t={t} />
      {s.data_status === "stale" && (
        <p role="status" className="text-sm text-amber-700 dark:text-amber-400">
          {t(
            "Showing the last successful result. The data may be out of date.",
            "正在展示上次成功的结果，数据可能已过期。"
          )}
        </p>
      )}
      {active && (
        <div role="status" className="rounded-md bg-muted p-3 text-sm">
          {t("Requested collection", "本次采集")} ·{" "}
          <State t={t} status={active.status} />
        </div>
      )}
      {query.notice && ["saved", "failed"].includes(query.notice) && (
        <p role="status" className="text-sm">
          {query.notice === "saved"
            ? t("Schedule saved.", "采集间隔已保存。")
            : t(
                "Action failed. Check the service, route and permissions.",
                "操作未完成，请核对服务、链接和权限。"
              )}
        </p>
      )}
      {s.enabled && (
        <form
          action={changeCollection}
          className="flex flex-wrap items-center gap-2 text-sm"
        >
          <input type="hidden" name="source" value={source} />
          <label htmlFor="minutes">
            {t("Interval in minutes", "采集间隔（分钟）")}
          </label>
          <input
            id="minutes"
            type="number"
            name="minutes"
            min={5}
            max={43200}
            required
            defaultValue={s.interval_seconds / 60}
            className={field + " w-28"}
          />
          <Button
            variant="outline"
            type="submit"
            name="action"
            value="schedule"
          >
            {t("Save", "保存")}
          </Button>
          {s.schedule_overridden && (
            <Button type="submit" variant="ghost" name="action" value="default">
              {t("Restore default", "恢复默认间隔")}
            </Button>
          )}
        </form>
      )}
      {s.enabled && (
        <NetworkPanel
          source={source}
          t={t}
          data={network}
          notice={query.notice}
        />
      )}
      <Card>
        <CardHeader>
          <CardTitle>
            {t("Daily quality · 14 days, UTC", "近 14 天采集质量 · UTC")}
          </CardTitle>
        </CardHeader>
        <CardContent>
          {!quality.items.length ? (
            <p className="text-sm text-muted-foreground">
              {t("No completed runs yet.", "暂无已结束的采集。")}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  {[
                    t("Date", "日期"),
                    t("Runs", "运行"),
                    t("Failed", "失败"),
                    t("Attempted", "尝试"),
                    t("New", "新增"),
                    t("Articles", "正文"),
                    t("Article rate", "正文占比"),
                    t("Datasets", "数据集"),
                    t("Summaries only", "仅摘要"),
                    t("Links only", "仅线索"),
                    t("Errors", "异常"),
                  ].map((label) => (
                    <TableHead key={label}>{label}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {quality.items.map((d) => (
                  <TableRow key={d.day}>
                    {[
                      d.day,
                      d.runs,
                      d.failures,
                      d.attempted,
                      d.new_articles,
                      d.articles,
                      d.attempted && (d.articles || d.leads)
                        ? Math.round((100 * d.articles) / d.attempted) + "%"
                        : "—",
                      d.datasets,
                      d.summaries ?? "—",
                      Math.max(0, d.leads - (d.summaries ?? 0)),
                      d.errors,
                    ].map((v, i) => (
                      <TableCell className="tabular-nums" key={i}>
                        {v}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>{title}</CardTitle>
        </CardHeader>
        <CardContent className="max-h-96 overflow-auto">
          {!history.items.length && (
            <p className="text-sm text-muted-foreground">
              {t("No runs yet.", "暂无记录。")}
            </p>
          )}
          {history.items.map((r) => (
            <div key={r.id} className="border-b py-2 last:border-b-0">
              <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
                <span className="tabular-nums">
                  {when(t, r.queued_at)} · #{r.id}
                </span>
                <State t={t} status={r.state} />
                <span>
                  {t("Errors", "异常")}{" "}
                  {r.stats.quality?.issues ?? r.stats.errors?.length ?? 0}
                  {!!r.stats.quality?.restricted &&
                    " · " +
                      t("Restricted", "访问受限") +
                      " " +
                      r.stats.quality.restricted}
                </span>
              </div>
              {r.stats.network && r.stats.network.requests > 0 && (
                <div className="mt-1 text-xs text-muted-foreground">
                  {r.stats.network.paths.join(" · ")} ·{" "}
                  {r.stats.network.requests} {t("requests", "次请求")} ·{" "}
                  {r.stats.network.elapsed_ms} ms
                  {r.stats.network.status &&
                    " · " +
                      t("Last HTTP", "最后响应") +
                      " " +
                      r.stats.network.status}
                </div>
              )}
              <Requests network={r.stats.network} t={t} />
              {r.stats.errors?.map((e, i) => (
                <form
                  action={changeCollection}
                  key={i}
                  className="mt-2 flex flex-wrap items-center gap-2 rounded-md bg-muted p-2 text-xs"
                >
                  <span className="min-w-0 flex-1 basis-48 wrap-anywhere">
                    {[label(t, e.stage), label(t, e.reason), e.status, e.url]
                      .filter(Boolean)
                      .join(" · ")}
                  </span>
                  {s.enabled &&
                    e.url &&
                    ![
                      "restricted",
                      "challenge",
                      "access_denied",
                      "login_required",
                      "http_403",
                      "http_429",
                    ].includes(e.reason) &&
                    ["detail", "parse", "detail_parse"].includes(e.stage) && (
                      <>
                        <input type="hidden" name="source" value={source} />
                        <input type="hidden" name="run" value={r.id} />
                        <input type="hidden" name="error" value={i} />
                        <Button
                          size="sm"
                          type="submit"
                          name="action"
                          value="retry"
                          variant="outline"
                        >
                          {t("Retry article", "重试文章")}
                        </Button>
                      </>
                    )}
                </form>
              ))}
            </div>
          ))}
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>
            {t("Last successful results", "最近成功的数据")}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          {!items.length && !s.board?.length && (
            <p className="text-muted-foreground">
              {t("No saved data yet.", "暂无已保存的数据。")}
            </p>
          )}
          {s.board?.length ? (
            <details>
              <summary className="cursor-pointer">
                {t("Board entries", "热榜条目")} · {s.board.length}
              </summary>
              <div className="max-h-72 overflow-y-auto py-2">
                {s.board.map((b, i) => (
                  <p key={i} className="py-1 wrap-anywhere">
                    {b.board_rank}. {b.hot_label}
                  </p>
                ))}
              </div>
            </details>
          ) : null}
          <ul className="max-h-96 divide-y overflow-auto">
            {items.map((a) => (
              <li key={a.version_id} className="flex items-start gap-3 py-2">
                <span className="text-xs leading-5 text-muted-foreground">
                  {label(
                    t,
                    a.article_kind === "lead" && a.summary
                      ? "summary"
                      : a.article_kind
                  )}
                </span>
                <Link
                  className="flex-1 wrap-anywhere hover:underline"
                  href={
                    path +
                    (active ? "&job=" + active.collection_id : "") +
                    "&article=" +
                    a.id +
                    "#versions"
                  }
                >
                  {a.hot_label}
                </Link>
              </li>
            ))}
          </ul>
          {selected && (
            <div id="versions" className="scroll-mt-4 space-y-3">
              <h2 className="font-semibold">{selected.hot_label}</h2>
              {selected.summary && (
                <div className="space-y-1 rounded-md bg-muted p-3">
                  <h3 className="font-medium">
                    {t("Feed summary", "订阅摘要")}
                  </h3>
                  <p className="leading-6 wrap-anywhere">{selected.summary}</p>
                </div>
              )}
              <p>{t("Latest 10 versions", "最近 10 个版本")}</p>
              {versions?.items.map((v, i) => (
                <details key={v.version_id} open={!i}>
                  <summary className="cursor-pointer text-muted-foreground">
                    #{v.version_id} · {when(t, v.fetched_at)}
                  </summary>
                  <div className="mt-3 grid min-w-0 gap-4 lg:grid-cols-2">
                    <div className="min-w-0">
                      <h3 className="mb-2 font-medium">
                        {v.source_record
                          ? t("Publisher index", "来源索引记录")
                          : t("Saved record", "入库记录")}
                      </h3>
                      <pre className="max-h-96 overflow-auto rounded-md bg-muted p-3 text-xs break-all whitespace-pre-wrap">
                        {JSON.stringify(v.source_record ?? v, null, 2)}
                      </pre>
                    </div>
                    <div className="min-w-0">
                      <h3 className="mb-2 font-medium">
                        {t("Extracted text", "提取的正文")}
                      </h3>
                      <p className="max-h-96 overflow-auto leading-6 wrap-anywhere whitespace-pre-wrap">
                        {v.content ||
                          (v.summary &&
                            t("Feed summary · ", "订阅摘要 · ") + v.summary) ||
                          t("No verified text.", "未取得可核实的正文。")}
                      </p>
                    </div>
                  </div>
                </details>
              ))}
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  )
}
