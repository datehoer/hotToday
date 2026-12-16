import { readFile } from "node:fs/promises"

import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { getT } from "@/lib/ops"

const reasons = {
  disk1: ["Disk space low", "磁盘预警"],
  disk2: ["Disk space critical", "磁盘危险"],
  disk3: ["Disk space emergency", "磁盘紧急"],
  inodes: ["Low file count limit", "文件节点不足"],
  stale: ["Snapshot overdue", "数据库快照超时"],
  site: ["Site archive overdue", "站点归档超时"],
  lab: ["Recovery drill failed or overdue", "恢复演练失败或逾期"],
  capacity: ["Capacity sampler", "容量采样异常"],
  window: ["Index rotation", "索引轮换异常"],
  backup: ["Backup service", "备份服务异常"],
  forecast: ["Disk risk within 14 days", "预计 14 天内触及空间下限"],
  drive: ["Drive integrity or permissions", "云端完整性或权限异常"],
} as const

type Status = {
  epoch: number
  snapshot: number | null
  verified: number | null
  site: number | null
  lab: number | null
  free: number
  issues: string[]
}

async function readStatus(): Promise<Status | null> {
  try {
    const data = JSON.parse(
      await readFile("/var/lib/hotday-backup/status.json", "utf8")
    ) as Status
    if (!Array.isArray(data.issues) || !Number.isFinite(data.free)) return null
    if (!Number.isFinite(data.epoch)) return null
    return data
  } catch {
    return null
  }
}

export async function BackupStatus() {
  const [t, s] = await Promise.all([getT(), readStatus()])
  // eslint-disable-next-line react-hooks/purity -- server clock for heartbeat freshness
  const now = Date.now() / 1000
  const stale = !s || Math.abs(now - s.epoch) > 900
  const ok = !stale && s.issues.length === 0
  const date = (ts?: number | null) =>
    ts && Number.isFinite(ts)
      ? new Date(ts * 1000).toLocaleString(t.lang === "en" ? "en-GB" : "zh-CN", {
          timeZone: "Asia/Shanghai",
          dateStyle: "medium",
          timeStyle: "short",
        })
      : "—"
  const items = [
    [t("Database snapshot", "数据库快照"), date(s?.snapshot)],
    [t("Drive read-back", "云端回读验证"), date(s?.verified)],
    [t("Site archive", "站点配置归档"), date(s?.site)],
    [t("Full restore drill", "整库恢复演练"), date(s?.lab)],
  ]
  return (
    <Card id="backup" className="scroll-mt-16 gap-3">
      <CardHeader>
        <CardTitle className="flex flex-wrap items-center gap-2">
          {t("Offsite backups", "异地备份与恢复")}
          <Badge variant={ok ? "outline" : "destructive"}>
            {stale
              ? t("No current heartbeat", "缺少最新心跳")
              : ok
                ? t("Healthy", "正常")
                : t("Check alerts", "请查看告警")}
          </Badge>
        </CardTitle>
        <p className="text-muted-foreground text-xs">
          {t("Last check", "最近检查")} {date(s?.epoch)} (UTC+8)
          {s && <> · {t("Disk available", "可用空间")} {s.free.toFixed(2)} GiB</>}
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <dl className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {items.map(([label, value]) => (
            <div key={label}>
              <dt className="text-muted-foreground text-sm">{label}</dt>
              <dd className="font-medium tabular-nums">{value}</dd>
            </div>
          ))}
        </dl>
        {!!s?.issues.length && (
          <p className="text-destructive text-sm">
            {s.issues.map((k) => Object.hasOwn(reasons, k)
              ? t(...reasons[k as keyof typeof reasons])
              : t("Unknown alert", "未知告警")).join(" · ")}
          </p>
        )}
      </CardContent>
    </Card>
  )
}
