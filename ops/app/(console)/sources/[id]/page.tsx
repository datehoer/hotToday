import {
  RiArrowRightUpLine,
  RiChatAiLine,
  RiCheckLine,
  RiCloseLine,
  RiErrorWarningLine,
  RiInbox2Line,
  RiPauseCircleLine,
} from "@remixicon/react"
import type { Metadata } from "next"
import Link from "next/link"
import { notFound } from "next/navigation"

import {
  LoadMore,
  PageJump,
  RepairButtons,
  RoundBars,
  type RepairOp,
} from "@/components/ops-client"
import {
  Checks,
  DryRun,
  modelLine,
  PageHeader,
  PageTitle,
  PatchDiff,
  RepairBadge,
  RepairTimeline,
  SourceStatus,
  STATUS,
  Stat,
  StatusBadge,
} from "@/components/ops"
import { LiveSources } from "@/components/live-sources"
import { Pagination } from "@/components/pagination"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { count } from "@/lib/i18n"
import {
  cause,
  CAUSE,
  failing,
  fixed,
  getRepairs,
  getRunsAfter,
  getSource,
  getSourceFiles,
  getSourceItems,
  getSourceRuns,
  getT,
  isLow,
  OPEN_REPAIR,
  type Repair,
  type Run,
} from "@/lib/ops"
import { historyPage, RUN_PAGE_SIZE } from "@/lib/pagination"
import { cn, daysSince, fmtHour, fmtNum, listSize } from "@/lib/utils"

type Props = {
  params: Promise<{ id: string }>
  searchParams: Promise<{ page?: string; runs?: string; items?: string }>
}

const ITEMS = 20 // fills the card, so more load only when you scroll inside it

export async function generateMetadata({
  params,
}: Pick<Props, "params">): Promise<Metadata> {
  const data = await getSource((await params).id)
  const t = await getT()
  return { title: data?.source.name ?? t("Source", "源") }
}

const failed = (r: Run | null) => r?.status === "empty" || r?.status === "error"

export default async function SourceDetail({ params, searchParams }: Props) {
  const data = await getSource((await params).id)
  if (!data) notFound()
  const { board, source: s } = data
  const inProgress =
    board.running && s.run.round_at === board.running.started_at
  const pending = board.running && !inProgress
  const t = await getT()
  const query = await searchParams
  const nItems = listSize(query.items, ITEMS, 200)
  const [runPage, itemPage, repairs, files] = await Promise.all([
    getSourceRuns(s.id, historyPage(query), s.lastOk),
    getSourceItems(s.id, nItems + 1),
    getRepairs(s.id),
    getSourceFiles(s.id),
  ])
  const after = (await getRunsAfter(repairs.slice(0, 1))).get(repairs[0]?.id)
  const { runs, page, total } = runPage
  const lastItems = fixed(s)?.items ?? runPage.lastItems
  const items = itemPage.slice(0, nItems)
  const href = (p: number, limit = nItems) =>
    `/sources/${s.id}?${new URLSearchParams({
      page: String(p),
      ...(limit > ITEMS && { items: String(limit) }),
    })}`
  const historyHref = (n: number) => `${href(n)}#history`
  const seen = s.history.filter(
    (h): h is Run => h != null && h.status !== "disabled"
  )
  const times = seen.map((h) => h.ms).filter((n): n is number => n != null)
  const avg = times.length
    ? times.reduce((a, b) => a + b, 0) / times.length
    : null
  const host = items.map((i) => URL.parse(i.url ?? "")?.host).find(Boolean)
  // Consecutive rounds that wrote nothing, counting back from this one.
  const streak =
    s.history.length - 1 - s.history.findLastIndex((h) => !failed(h))

  return (
    <>
      <PageHeader
        crumbs={[
          [t("Ops", "运维"), "/"],
          [t("Sources", "源"), "/sources"],
          [s.name],
        ]}
        updated={inProgress ? s.run.finished_at : board.latest?.finished_at}
      />
      <div className="flex flex-col gap-5 p-4 md:p-6">
        <PageTitle
          title={
            <>
              {s.name}
              <SourceStatus source={s} />
            </>
          }
          aside={
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                nativeButton={false}
                render={<Link href={`/agent?source=${s.id}`} />}
              >
                <RiChatAiLine data-icon="inline-start" />
                {t("Ask AI", "交给 AI 助手")}
              </Button>
              <Button
                variant="outline"
                nativeButton={false}
                render={<Link href={`/collection?source=${s.id}`} />}
              >
                {t("Collection & refresh", "采集与刷新")}
              </Button>
              {host && (
                <Button
                  variant="outline"
                  nativeButton={false}
                  render={
                    <a
                      href={`https://${host}`}
                      target="_blank"
                      rel="noreferrer"
                    />
                  }
                >
                  {t("Open", "打开")} {host.replace(/^www\./, "")}
                  <RiArrowRightUpLine data-icon="inline-end" />
                </Button>
              )}
            </div>
          }
        >
          <span className="mr-3 font-mono">{s.id}</span>
          <LiveSources version={board.versionFor(s.id)} source={s.id} />
          {pending &&
            t(
              " · Previous result, awaiting this round",
              " · 等待本轮采集，当前显示上次结果"
            )}
        </PageTitle>

        {failing(s) && (
          <Alert className="border-destructive/15 bg-destructive/5 text-destructive">
            {s.run.status === "empty" ? (
              <RiInbox2Line />
            ) : (
              <RiErrorWarningLine />
            )}
            <AlertTitle>
              {t(
                `${pending ? "Last round" : "This round"}: ${CAUSE[cause(s.run)!][0].toLowerCase()}, nothing written`,
                `${pending ? "上一轮" : "这一轮"}${CAUSE[cause(s.run)!][1]}，没写入`
              )}
            </AlertTitle>
            <AlertDescription>
              {s.run.status !== "empty" && (
                <>
                  <span className="font-mono break-all">{s.run.error}</span>
                  <br />
                </>
              )}
              {lastItems != null && s.lastOk
                ? t(
                    `Last write ${t.time(s.lastOk)}, ${count(lastItems, "item")}. `,
                    `上一次写入是 ${t.time(s.lastOk)}，${lastItems} 条。`
                  )
                : s.lastOk
                  ? t(
                      `Last write ${t.time(s.lastOk)} (${count(daysSince(s.lastOk), "day")} ago). `,
                      `上一次写入是 ${t.time(s.lastOk)}（${daysSince(s.lastOk)} 天前）。`
                    )
                  : t("No writes on record. ", "没有写入记录。")}
              {streak >= s.history.length
                ? t(
                    `Nothing written in any of the last ${count(s.history.length, "round")}.`,
                    `最近 ${s.history.length} 轮都没写入。`
                  )
                : streak > 1
                  ? t(
                      `Nothing written ${streak} rounds in a row.`,
                      `已经连续 ${streak} 轮没写入。`
                    )
                  : seen.length > 1 &&
                    t(
                      `${seen.filter((h) => h.status === "ok").length} of the ${count(seen.length - 1, "round")} before were OK.`,
                      `之前 ${seen.length - 1} 轮里 ${seen.filter((h) => h.status === "ok").length} 轮正常。`
                    )}
            </AlertDescription>
          </Alert>
        )}
        {s.low && (
          <Alert className="border-amber-600/15 bg-amber-500/5 text-amber-800 dark:text-amber-400">
            <RiInbox2Line />
            <AlertTitle>
              {t(
                `Only ${count(s.run.items ?? 0, "item")} ${pending ? "last round" : "this round"}, usually ${s.usual}`,
                `${pending ? "上一轮" : "这一轮"}只有 ${s.run.items} 条，平时 ${s.usual} 条`
              )}
            </AlertTitle>
          </Alert>
        )}
        {s.run.status === "disabled" && (
          <Alert className="bg-muted/50">
            <RiPauseCircleLine />
            <AlertTitle>{t("Disabled", "已停用")}</AlertTitle>
            <AlertDescription>
              {s.run.error ??
                t(
                  "task.py doesn't enable this source.",
                  "task.py 里没有启用这个源。"
                )}
            </AlertDescription>
          </Alert>
        )}

        {(repairs.length > 0 || failing(s) || s.low) && (
          <RepairCard
            source={s.id}
            repairs={repairs}
            after={after}
            broken={failing(s) || s.low}
          />
        )}

        <div className="grid grid-cols-2 gap-3 md:gap-4 xl:grid-cols-4">
          <Stat
            label={t("Last write", "最近写入")}
            value={s.lastOk ? t.time(s.lastOk) : "—"}
            note={
              lastItems != null
                ? t(count(lastItems, "item"), `${lastItems} 条`)
                : s.lastOk
                  ? t("before the run records", "早于运行记录")
                  : t("no writes on record", "没有写入记录")
            }
          />
          <Stat
            label={t("Usual count", "平时条数")}
            value={fmtNum(s.usual)}
            note={
              s.usual == null &&
              t(
                "fewer than 5 successes, can't tell yet",
                "成功不到 5 次，算不出"
              )
            }
          />
          <Stat
            label={t("Succeeded", "成功")}
            value={seen.filter((h) => h.status === "ok").length}
            unit={`/ ${seen.length}`}
          />
          <Stat
            label={t("Average time", "平均耗时")}
            value={t.ms(avg)}
            note={!times.length && t("no timings on record", "没有耗时记录")}
          />
        </div>

        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_400px] 2xl:grid-cols-[minmax(0,1fr)_452px]">
          <Card>
            <CardHeader>
              <CardTitle>{t("Items per round", "每轮条数")}</CardTitle>
            </CardHeader>
            <CardContent className="flex-1">
              <RoundBars
                label={t("Items", "条数")}
                data={(inProgress ? board.liveRounds : board.rounds).map(
                  (r, i) => {
                    const h = s.history[i]
                    return {
                      key: String(r.started_at),
                      hour: fmtHour(r.started_at),
                      title: `${t.time(r.started_at)} · ${h ? t(...STATUS[h.status]) : t("no record", "没有记录")}`,
                      value: h?.items ?? 0,
                      href: `/runs/${r.started_at}`,
                      tone:
                        !h || h.status === "disabled"
                          ? "muted"
                          : failed(h)
                            ? "bad"
                            : isLow(h, s.usual)
                              ? "low"
                              : undefined,
                    }
                  }
                )}
              />
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle>{t("Latest items", "最近写入的条目")}</CardTitle>
            </CardHeader>
            <CardContent className="max-h-[480px] overflow-y-auto">
              {!items.length && (
                <p className="text-muted-foreground">
                  {t("No titles from this source yet", "这个源还没有标题")}
                </p>
              )}
              <ol className="flex flex-col gap-2.5">
                {items.map((it, i) => (
                  <li key={i} className="flex gap-2.5 text-sm">
                    <span className="w-4 shrink-0 text-right font-medium text-muted-foreground tabular-nums">
                      {i + 1}
                    </span>
                    {it.url ? (
                      <a
                        href={it.url}
                        target="_blank"
                        rel="noreferrer"
                        className="line-clamp-2 hover:underline"
                      >
                        {it.title}
                      </a>
                    ) : (
                      <span className="line-clamp-2">{it.title}</span>
                    )}
                  </li>
                ))}
              </ol>
              {itemPage.length > nItems && (
                <LoadMore href={href(page, nItems + ITEMS)}>
                  {t("20 more", "再看 20 条")}
                </LoadMore>
              )}
            </CardContent>
          </Card>
        </div>

        <Card id="history" className="scroll-mt-4 py-2">
          <CardHeader className="pt-4">
            <CardTitle>{t("Run history", "运行记录")}</CardTitle>
            <CardAction>
              <PageJump
                page={page}
                links={Array.from(
                  { length: Math.ceil(total / RUN_PAGE_SIZE) },
                  (_, i) => historyHref(i + 1)
                )}
              />
            </CardAction>
          </CardHeader>
          <Table aria-label={t("Run history", "运行记录")}>
            <TableHeader>
              <TableRow className="hover:bg-transparent">
                <TableHead className="pl-4 sm:pl-6">
                  {t("Time", "时间")}
                </TableHead>
                <TableHead>{t("Status", "状态")}</TableHead>
                <TableHead>{t("Items", "条数")}</TableHead>
                <TableHead className="hidden sm:table-cell">
                  {t("Took", "耗时")}
                </TableHead>
                <TableHead className="hidden pr-4 sm:pr-6 md:table-cell">
                  {t("Details", "说明")}
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {runs.map((r) => (
                <TableRow key={r.round_at}>
                  <TableCell className="pl-4 tabular-nums sm:pl-6">
                    <Link
                      href={`/runs/${r.round_at}`}
                      className="hover:underline"
                    >
                      {t.time(r.round_at)}
                    </Link>
                  </TableCell>
                  <TableCell>
                    <StatusBadge run={r} low={isLow(r, s.usual)} />
                  </TableCell>
                  <TableCell className="font-medium tabular-nums">
                    {fmtNum(r.items)}
                  </TableCell>
                  <TableCell className="hidden text-muted-foreground tabular-nums sm:table-cell">
                    {t.ms(r.ms)}
                  </TableCell>
                  <TableCell className="hidden w-full max-w-0 pr-4 sm:pr-6 md:table-cell">
                    <span
                      title={r.error ?? undefined}
                      className={cn(
                        "block truncate text-xs text-muted-foreground",
                        r.error && "font-mono"
                      )}
                    >
                      {r.error ?? "—"}
                    </span>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <Pagination
            t={t}
            label={t("Run history", "运行记录")}
            page={page}
            total={total}
            size={RUN_PAGE_SIZE}
            href={historyHref}
          />
        </Card>

        {files.length > 0 && (
          <Card id="config">
            <CardHeader>
              <CardTitle>{t("Config", "配置")}</CardTitle>
              <CardAction>
                <Link
                  href="/config"
                  className="text-sm text-muted-foreground underline-offset-4 hover:underline"
                >
                  {t("All sources' config", "所有源的配置")}
                </Link>
              </CardAction>
            </CardHeader>
            <CardContent className="flex flex-col gap-3">
              {files.map((f, i) => (
                <details key={f.name} open={i === 0}>
                  <summary className="cursor-pointer font-mono text-sm font-medium">
                    {f.name}
                    <span className="ml-2 font-sans text-xs font-normal text-muted-foreground">
                      {t(
                        count(f.text.split("\n").length, "line"),
                        `${f.text.split("\n").length} 行`
                      )}
                    </span>
                  </summary>
                  <pre
                    tabIndex={0}
                    role="region"
                    aria-label={f.name}
                    className="mt-2 max-h-[560px] w-0 min-w-full overflow-auto rounded-in-card bg-muted/50 p-3 font-mono text-xs leading-5"
                  >
                    {f.text}
                  </pre>
                </details>
              ))}
            </CardContent>
          </Card>
        )}
      </div>
    </>
  )
}

/** The latest AI repair task for this source: diagnosis, checks, the sandbox run, the diff and what to
 * do next. Diagnosis, notes and checks are written by repair.py and the model, in Chinese. */
async function RepairCard({
  source,
  repairs,
  after,
  broken,
}: {
  source: string
  repairs: Repair[]
  after?: Run[]
  broken: boolean
}) {
  const t = await getT()
  const [r, ...older] = repairs
  const ops: RepairOp[] = []
  if (r?.state === "awaiting_review")
    ops.push(
      {
        op: "approve",
        label: t("Approve and apply", "批准并应用"),
        variant: "default",
        confirm: {
          title: t("Approve and apply this patch?", "批准并应用这个补丁？"),
          text: t(
            `The patch goes into sources/${source}/ and the source runs once with the new code right away; if that works it writes to the source table, like the hourly round. You can revert it later.`,
            `补丁会写进 sources/${source}/，并立即用新代码跑一次：成功就写进源表，和整点那轮一样。之后可以撤销。`
          ),
        },
      },
      {
        op: "reject",
        label: t("Reject", "驳回"),
        confirm: {
          title: t("Reject this patch?", "驳回这个补丁？"),
          text: t(
            "The task closes; the files in sources/ stay as they are.",
            "任务会关闭，sources/ 里的文件不变。"
          ),
        },
      }
    )
  if (
    r?.applied_at &&
    ["observing", "resolved", "needs_human"].includes(r.state)
  )
    ops.push({
      op: "revert",
      label: t("Revert the patch", "撤销补丁"),
      variant: "destructive",
      confirm: {
        title: t("Revert this patch?", "撤销这个补丁？"),
        text: t(
          `The files in sources/${source}/ go back to how they were before the patch.`,
          `sources/${source}/ 里的文件会改回应用补丁之前的样子。`
        ),
      },
    })
  if (broken && !(r && OPEN_REPAIR.includes(r.state)))
    ops.push({
      op: "run",
      label: r
        ? t("Analyze again", "再让 AI 分析")
        : t("Let AI analyze", "让 AI 分析"),
      confirm: {
        title: t("Let AI analyze this source?", "让 AI 分析这个源？"),
        text: t(
          "The model reads this source's files and its last rounds, test-crawls in a sandbox and may propose a patch (it only goes in once you approve it). It counts toward the tasks per day; results come within a few minutes.",
          "模型读这个源的文件和最近几轮的结果，在沙箱里试抓，可能提交补丁（要你批准才写进去）。算进「每天最多几个任务」，几分钟内出结果。"
        ),
      },
    })
  const by = r?.log[0]?.by

  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-2">
          {t("AI repair", "AI 修复")}
          {r && <RepairBadge state={r.state} />}
        </CardTitle>
        {r && (
          <CardDescription>
            {[
              `#${r.id}`,
              by === "system"
                ? t(
                    `started automatically ${t.time(r.created_at)}`,
                    `${t.time(r.created_at)} 自动开始`
                  )
                : t(
                    `started by ${by} ${t.time(r.created_at)}`,
                    `${t.time(r.created_at)} ${by} 手动开始`
                  ),
              r.model && modelLine(t, r),
            ]
              .filter(Boolean)
              .join(" · ")}
          </CardDescription>
        )}
      </CardHeader>
      <CardContent className="flex flex-col gap-4 text-sm">
        {r && (
          <p className="leading-relaxed">
            {r.state === "analyzing" ? (
              <>
                <Spinner className="mr-2 inline align-[-3px]" />
                {t(
                  `Analyzing: ${r.steps.at(-1)?.note ?? "test crawl"}`,
                  `正在分析：${r.steps.at(-1)?.note ?? "试抓中"}`
                )}
              </>
            ) : (
              (r.summary ?? r.log.at(-1)?.note)
            )}
          </p>
        )}
        {r?.verify && <VerifyRun verify={r.verify} />}
        {r && (
          <div className="flex flex-col gap-1.5">
            <span className="font-medium">{t("Log", "记录")}</span>
            <RepairTimeline repair={r} after={after} />
          </div>
        )}
        {!!r?.evidence?.length && (
          <ul className="flex list-disc flex-col gap-1 pl-5 break-all text-muted-foreground">
            {r.evidence.map((e, i) => (
              <li key={i}>{e}</li>
            ))}
          </ul>
        )}
        {!!r?.checks?.length && <Checks checks={r.checks} />}
        {r?.dry_run && <DryRun run={r.dry_run} />}
        {r?.diff && (
          <PatchDiff diff={r.diff} open={r.state === "awaiting_review"} />
        )}
        {!!r?.steps.length && (
          // open while the model works, so each step shows up as it happens
          <details open={r.state === "analyzing"}>
            <summary className="cursor-pointer text-muted-foreground">
              {t(`Steps (${r.steps.length})`, `过程（${r.steps.length} 步）`)}
            </summary>
            <ol className="mt-2 flex flex-col gap-1 text-xs text-muted-foreground">
              {r.steps.map((st, i) => (
                <li key={i} className="flex gap-2">
                  <span className="shrink-0 font-mono">{st.tool}</span>
                  <span className="break-all">{st.note}</span>
                </li>
              ))}
            </ol>
          </details>
        )}
        {ops.length > 0 && (
          <RepairButtons id={r?.id} source={source} ops={ops} />
        )}
        {older.length > 0 && (
          <div className="flex flex-col gap-1.5 border-t pt-3">
            <span className="text-xs font-medium text-muted-foreground">
              {t("Earlier repairs", "之前的修复")}
            </span>
            {older.slice(0, 5).map((o) => (
              <div key={o.id} className="flex items-center gap-2 text-xs">
                <RepairBadge state={o.state} />
                <span className="shrink-0 text-muted-foreground tabular-nums">
                  {t.time(o.created_at)}
                </span>
                <span className="min-w-0 truncate">
                  {o.summary ?? o.log.at(-1)?.note}
                </span>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  )
}

/** The run right after approval: the new code, the real write path, one try within verify.limit seconds. */
async function VerifyRun({
  verify: v,
}: {
  verify: NonNullable<Repair["verify"]>
}) {
  const t = await getT()
  const ok = v.status === "ok"
  // repair.py's timeout error says "超过 N 秒"
  const timedOut = !ok && /超过 \d+ 秒/.test(v.error ?? "")
  return (
    <div
      className={cn(
        "flex items-start gap-2 rounded-in-card px-3 py-2",
        ok ? "bg-emerald-500/10" : "bg-destructive/5 text-destructive"
      )}
    >
      {ok ? (
        <RiCheckLine className="mt-0.5 size-4 shrink-0 text-emerald-600" />
      ) : (
        <RiCloseLine className="mt-0.5 size-4 shrink-0" />
      )}
      <span className="min-w-0 [overflow-wrap:anywhere]">
        {t(
          `After approval at ${t.time(v.ts)} the new code ran once: ${
            ok
              ? `${count(v.items ?? 0, "item")}, ${t.ms(v.ms)}, written to the source table${v.cleaned ? " and cleaned" : `; cleaning failed: ${v.etl_error}`}.`
              : v.status === "empty"
                ? "empty response, nothing written."
                : `error, nothing written: ${v.error}.`
          }${timedOut ? ` Approval waits ${v.limit} s at most; the hourly round runs it again with the source's own timeout.` : ""}`,
          `${t.time(v.ts)} 批准后用新代码跑了一次：${
            ok
              ? `${v.items} 条，${t.ms(v.ms)}，已写入源表${v.cleaned ? "并清洗" : `，清洗出错：${v.etl_error}`}。`
              : v.status === "empty"
                ? "返回空数据，没写入。"
                : `出错，没写入：${v.error}。`
          }${timedOut ? ` 批准时最多等 ${v.limit} 秒，整点那轮按源自己的超时再跑。` : ""}`
        )}
      </span>
    </div>
  )
}
