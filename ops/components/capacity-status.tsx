import { issues } from "@/components/storage-status"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { capacitySummary } from "@/lib/capacity"
import { count } from "@/lib/i18n"
import { getStorage, getT } from "@/lib/ops"
import { fmtBytes } from "@/lib/utils"

const labels = {
  sources: ["Source snapshots", "来源快照"],
  topics: ["Topics and embeddings", "标题、详情与向量"],
  topic_indexes: ["Topic indexes", "标题与详情普通索引"],
  vector_indexes: ["Vector indexes", "向量索引"],
  current: ["Latest boards and staging", "最新榜单和暂存快照"],
  history: ["Board history", "榜单历史"],
  archives: ["Daily archives", "压缩日包"],
  queue: ["Embedding queue", "向量队列"],
  ops: ["Operations", "运维数据"],
  other: ["Other database files", "其他数据库文件"],
} as const

function change(n: number | null) {
  if (n == null) return "—"
  if (n === 0) return "0 B"
  return (
    (n < 0 ? "−" : "+") + (Math.abs(n) < 1 ? "<1 B" : fmtBytes(Math.abs(n)))
  )
}

export async function CapacityStatus() {
  const [t, reader] = await Promise.all([getT(), getStorage()])
  const result = await reader.capacity()
  const summary = "data" in result ? capacitySummary(result.data) : null
  const title = t("Database capacity", "数据库容量")
  if (!summary) {
    return (
      <Card id="capacity" className="scroll-mt-16 gap-2">
        <CardHeader>
          <CardTitle>{title}</CardTitle>
        </CardHeader>
        <CardContent className="text-muted-foreground">
          {"issue" in result
            ? t(...issues[result.issue])
            : t("No samples yet", "尚无采样记录")}
          {" · "}
          {t(
            "See docs/capacity.md for setup and access.",
            "采样和授权步骤见 docs/capacity.md。"
          )}
        </CardContent>
      </Card>
    )
  }
  const { latest, database, disk, daysLeft, stale, future } = summary
  const rows = Object.entries(labels)
    .flatMap(([name, label]) => {
      const { bytes, week, month } =
        name === "other" ? summary.other : summary.part(name)
      return bytes == null ? [] : [{ label: t(...label), bytes, week, month }]
    })
    .sort((a, b) => b.bytes - a.bytes)
  const stats = [
    [t("Database size", "数据库占用"), fmtBytes(latest.database_bytes)],
    [t("7-day daily change", "近 7 天日均变化"), change(database.week)],
    [t("30-day daily change", "近 30 天日均变化"), change(database.month)],
  ]
  return (
    <Card id="capacity" className="scroll-mt-16 gap-4">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          {title}
          {(stale || future) && (
            <Badge variant="destructive">
              {future
                ? t("Future sample", "采样时间在未来")
                : t("Over 48 h old", "已超过 48 小时未采样")}
            </Badge>
          )}
        </CardTitle>
        <p className="text-xs text-muted-foreground">
          {t("Last sampled", "最近采样")}{" "}
          {new Date(latest.sampled_at * 1000).toLocaleString(
            t.lang === "en" ? "en-GB" : "zh-CN",
            {
              timeZone: "Asia/Shanghai",
              dateStyle: "medium",
              timeStyle: "short",
            }
          )}{" "}
          (UTC+8)
        </p>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          {stats.map(([label, value], i) => (
            <div
              key={label}
              className={i === 0 ? "col-span-2 sm:col-span-1" : ""}
            >
              <dt className="text-muted-foreground">{label}</dt>
              <dd className="text-xl font-semibold tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
        <div className="flex flex-col gap-1 border-t pt-3">
          {disk ? (
            <>
              <div className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
                <span className="font-medium">
                  {t("Filesystem", "文件系统")}
                </span>
                <code className="text-xs break-all">
                  {disk.host} · {disk.path}
                </code>
                <span className="tabular-nums">
                  {t(
                    `${fmtBytes(disk.free)} free of ${fmtBytes(disk.total)}`,
                    `可用 ${fmtBytes(disk.free)}，总量 ${fmtBytes(disk.total)}`
                  )}
                </span>
              </div>
              <p className="text-xs text-muted-foreground">
                {t(
                  "7-day daily change in space used",
                  "整盘近 7 天日均占用变化"
                )}{" "}
                {change(disk.dailyUse)} ·{" "}
                {daysLeft === null
                  ? t("No time-to-full estimate", "暂不估算剩余天数")
                  : daysLeft === 0
                    ? t(
                        "Less than a day left at this rate",
                        "按此速度预计不足 1 天耗尽"
                      )
                    : t(
                        `About ${count(daysLeft, "day")} left at this rate`,
                        `按此速度预计还可用 ${daysLeft} 天`
                      )}
              </p>
            </>
          ) : (
            <p className="text-muted-foreground">
              {t(
                "No filesystem data. Only set --db-mount on the verified database host.",
                "暂无磁盘数据。确认数据库主机和挂载点后才可配置 --db-mount。"
              )}
            </p>
          )}
        </div>
        <details>
          <summary className="cursor-pointer font-medium">
            {t("Storage breakdown", "查看各部分占用和增速")}
          </summary>
          <Table
            aria-label={t("Storage breakdown", "各部分占用和增速")}
            className="mt-2 text-xs tabular-nums sm:text-sm"
          >
            <TableHeader>
              <TableRow>
                <TableHead className="pl-0">{t("Component", "项目")}</TableHead>
                <TableHead className="hidden text-right sm:table-cell">
                  {t("Size", "占用")}
                </TableHead>
                <TableHead className="px-1 text-right sm:px-3">
                  {t("7-day avg/day", "7 天日均")}
                </TableHead>
                <TableHead className="pr-0 text-right">
                  {t("30-day avg/day", "30 天日均")}
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row) => (
                <TableRow key={row.label}>
                  <TableCell className="pl-0 whitespace-normal">
                    {row.label}
                    <span className="block text-muted-foreground sm:hidden">
                      {fmtBytes(row.bytes)}
                    </span>
                  </TableCell>
                  <TableCell className="hidden text-right sm:table-cell">
                    {fmtBytes(row.bytes)}
                  </TableCell>
                  <TableCell className="px-1 text-right sm:px-3">
                    {change(row.week)}
                  </TableCell>
                  <TableCell className="pr-0 text-right">
                    {change(row.month)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </details>
        <p className="text-xs text-muted-foreground">
          {t(
            "7-day and 30-day averages need 8 and 31 consecutive daily samples respectively. A dash means there is no reliable comparison.",
            "计算 7 天和 30 天日均变化分别需要连续 8 天和 31 天的采样。无法可靠比较时显示横线。"
          )}
        </p>
      </CardContent>
    </Card>
  )
}
