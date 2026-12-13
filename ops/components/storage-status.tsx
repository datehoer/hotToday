import Link from "next/link"

import { Facts } from "@/components/ops"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { count, type Translate } from "@/lib/i18n"
import { getBoard, getStorage, getT } from "@/lib/ops"
import { ARCHIVE_DAYS, FRESH_MINUTES } from "@/lib/storage"
import { fmtBytes, fmtNum } from "@/lib/utils"

export const issues = {
  missing: ["Schema not installed or incomplete", "表或字段尚未就绪"],
  denied: ["Read access required", "缺少读取权限"],
  unavailable: ["Temporarily unavailable", "暂时无法查询"],
} as const

function Section({
  title,
  warning,
  children,
  issue,
  t,
}: {
  title: string
  warning?: boolean
  children: React.ReactNode
  issue?: keyof typeof issues
  t: Translate
}) {
  return (
    <section className="flex min-w-0 flex-col gap-2">
      <h3 className="flex items-center gap-2 font-medium">
        {title}
        {warning && (
          <Badge className="bg-amber-500/15 text-amber-800 dark:text-amber-400">
            {t("Check", "需检查")}
          </Badge>
        )}
      </h3>
      {issue ? (
        <p className="text-sm text-muted-foreground">{t(...issues[issue])}</p>
      ) : (
        children
      )}
    </section>
  )
}

function SourceList({ ids }: { ids: string[] }) {
  if (!ids.length) return 0
  return (
    <details>
      <summary className="cursor-pointer">{fmtNum(ids.length)}</summary>
      <div className="mt-1 flex flex-wrap gap-x-2 gap-y-1">
        {ids.toSorted().map((id) => (
          <Link
            key={id}
            prefetch={false}
            className="font-mono text-xs hover:underline"
            href={`/sources/${encodeURIComponent(id)}`}
          >
            {id}
          </Link>
        ))}
      </div>
    </details>
  )
}

export async function StorageStatus() {
  const [t, reader, { latest, sources }] = await Promise.all([
    getT(),
    getStorage(),
    getBoard(),
  ])
  const enabled = sources
    .filter((s) => s.run.status !== "disabled")
    .map((s) => s.id)
  const { boards, history, archive, backlog, queue } =
    await reader.status(enabled)
  const probes = [boards, history, archive, backlog, queue]
  const commonIssue =
    "issue" in boards &&
    probes.every((probe) => "issue" in probe && probe.issue === boards.issue)
      ? boards.issue
      : null
  const b = "data" in boards ? boards.data : null
  const h = "data" in history ? history.data : null
  const a = "data" in archive ? archive.data : null
  const q = "data" in queue ? queue.data : null
  const noRound = (
    <p className="text-muted-foreground">
      {t("No enabled sources recorded", "还没有启用源的运行记录")}
    </p>
  )

  return (
    <Card id="storage" className="scroll-mt-16">
      <CardHeader>
        <CardTitle>{t("Collection storage", "采集存储")}</CardTitle>
      </CardHeader>
      {commonIssue ? (
        <CardContent className="text-sm text-muted-foreground">
          {t(...issues[commonIssue])}
        </CardContent>
      ) : (
        <CardContent className="grid gap-x-6 gap-y-5 lg:grid-cols-2">
          {latest && latest.sources !== enabled.length && (
            <p className="text-muted-foreground lg:col-span-2">
              {t(
                `Only ${enabled.length} of ${latest.sources} sources have run records. Coverage uses recorded sources.`,
                `本轮 ${latest.sources} 个源中有 ${enabled.length} 个有运行记录。覆盖率只统计这些源。`
              )}
            </p>
          )}
          <Section
            t={t}
            title={t("Latest boards", "最新榜单")}
            issue={"issue" in boards ? boards.issue : undefined}
            warning={
              !!b && b.stale.length + b.future.length + b.missing.length > 0
            }
          >
            {b && enabled.length ? (
              <Facts
                rows={[
                  [
                    t("Enabled sources covered", "已覆盖的启用源"),
                    `${enabled.length - b.missing.length} / ${enabled.length}`,
                  ],
                  [
                    t(
                      `Older than ${FRESH_MINUTES} min`,
                      `超过 ${FRESH_MINUTES} 分钟`
                    ),
                    <SourceList key="stale" ids={b.stale} />,
                  ],
                  [
                    t("Future timestamps", "采集时间在未来"),
                    <SourceList key="future" ids={b.future} />,
                  ],
                  [
                    t("Missing boards", "缺少榜单"),
                    <SourceList key="missing" ids={b.missing} />,
                  ],
                ]}
              />
            ) : (
              noRound
            )}
          </Section>
          <Section
            t={t}
            title={t("Board history", "历史入库")}
            issue={"issue" in history ? history.issue : undefined}
            warning={!!h && (h.missing.length > 0 || !!h.behind?.length)}
          >
            {h && enabled.length ? (
              <Facts
                rows={[
                  [
                    t("Sources with history", "已有进度的源"),
                    `${enabled.length - h.missing.length} / ${enabled.length}`,
                  ],
                  [
                    t("Behind latest board", "落后于最新榜单"),
                    h.behind ? <SourceList key="behind" ids={h.behind} /> : "—",
                  ],
                  [
                    t("No progress recorded", "没有进度记录"),
                    <SourceList key="missing" ids={h.missing} />,
                  ],
                  [
                    t("Newest capture", "最近采集时间"),
                    h.latest ? t.time(h.latest) : "—",
                  ],
                ]}
              />
            ) : (
              noRound
            )}
          </Section>
          <Section
            t={t}
            title={t("Daily archives", "压缩日包")}
            warning={
              (!!a && a.verified < a.blocks) ||
              ("data" in backlog && backlog.data.retry > 0)
            }
          >
            <p className="text-xs text-muted-foreground">
              {t(
                `Last ${ARCHIVE_DAYS} full UTC days`,
                `最近 ${ARCHIVE_DAYS} 个完整 UTC 日`
              )}
            </p>
            {"issue" in archive && (
              <p className="text-sm text-muted-foreground">
                {t(...issues[archive.issue])}
              </p>
            )}
            {a && (
              <Facts
                rows={[
                  [
                    t("Blocks / snapshots", "日包数 / 快照数"),
                    `${fmtNum(a.blocks)} / ${fmtNum(a.snapshots)}`,
                  ],
                  [
                    t("Raw → compressed", "原文 → 压缩后"),
                    `${fmtBytes(a.raw_bytes)} → ${fmtBytes(a.compressed_bytes)}`,
                  ],
                  [
                    t("SHA-256 checks logged", "有 SHA-256 校验记录"),
                    `${fmtNum(a.verified)} / ${fmtNum(a.blocks)}`,
                  ],
                  [
                    t("Last verified", "最近校验"),
                    a.last_verified ? t.time(a.last_verified) : "—",
                  ],
                  [
                    t("Newest day (UTC)", "最新日期（UTC）"),
                    a.latest_day
                      ? t(
                          `${a.latest_day} · ${count(a.latest_sources, "source")}`,
                          `${a.latest_day} · ${a.latest_sources} 个源`
                        )
                      : "—",
                  ],
                  [
                    t("Gap from yesterday", "距昨天"),
                    a.days_behind == null
                      ? "—"
                      : t(count(a.days_behind, "day"), `${a.days_behind} 天`),
                  ],
                ]}
              />
            )}
            <p className="mt-1 text-xs text-muted-foreground">
              {t("All completed UTC days", "所有已结束的 UTC 日期")}
            </p>
            {"data" in backlog ? (
              <Facts
                rows={[
                  [
                    t("Awaiting archive", "待封存日包"),
                    fmtNum(backlog.data.pending),
                  ],
                  [
                    t("Of these, awaiting retry", "其中失败待重试"),
                    fmtNum(backlog.data.retry),
                  ],
                ]}
              />
            ) : (
              <p className="text-sm text-muted-foreground">
                {t("Archive backlog", "封存待办")} ·{" "}
                {t(...issues[backlog.issue])}
              </p>
            )}
          </Section>
          <Section
            t={t}
            title={t("Embedding queue", "向量队列")}
            issue={"issue" in queue ? queue.issue : undefined}
            warning={!!q && q.expired + q.failed > 0}
          >
            {q && (
              <Facts
                rows={[
                  [
                    t("Pending / retrying", "待生成 / 待重试"),
                    `${fmtNum(q.pending)} / ${fmtNum(q.retry)}`,
                  ],
                  [t("Ready now", "已可执行"), fmtNum(q.ready)],
                  [t("Running", "处理中"), fmtNum(q.running)],
                  [t("Expired leases", "超时未释放"), fmtNum(q.expired)],
                  [t("Failed", "失败"), fmtNum(q.failed)],
                ]}
              />
            )}
          </Section>
        </CardContent>
      )}
    </Card>
  )
}
