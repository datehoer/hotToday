import { RiErrorWarningLine } from "@remixicon/react"
import type { Metadata } from "next"
import Link from "next/link"
import { Fragment } from "react"

import { AutoRefresh, Meter, ProbeBars } from "@/components/ops-client"
import { Facts, PageHeader, PageTitle, Stat } from "@/components/ops"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import {
  Card,
  CardAction,
  CardContent,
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
import { BackupStatus } from "@/components/backup-status"
import { CapacityStatus } from "@/components/capacity-status"
import { StorageStatus } from "@/components/storage-status"
import { count, type Translate } from "@/lib/i18n"
import {
  getPgStatus,
  getProxyStats,
  getRedisInfo,
  getT,
  type Probe,
  type ProxyStats,
} from "@/lib/ops"
import { cn, fmtBytes, fmtBytesOf, fmtNum, quotaLevel } from "@/lib/utils"

export async function generateMetadata(): Promise<Metadata> {
  const t = await getT()
  return { title: t("Status", "状态") }
}

const pct = (part: number, whole: number) =>
  whole ? `${((part / whole) * 100).toFixed(1)}%` : "—"
const ms = (n: number) => `${Math.round(n)} ms`

function Health({
  tone,
  children,
}: {
  tone: "ok" | "warn" | "bad"
  children: string
}) {
  if (tone === "ok") return <Badge variant="outline">{children}</Badge>
  if (tone === "bad") return <Badge variant="destructive">{children}</Badge>
  return (
    <Badge className="bg-amber-500/15 text-amber-800 dark:text-amber-400">
      {children}
    </Badge>
  )
}

export default async function Status() {
  const t = await getT()
  const [proxy, pg, redis] = await Promise.all([
    getProxyStats(),
    getPgStatus(),
    getRedisInfo(),
  ])
  const p = "stats" in proxy ? proxy.stats : null
  // eslint-disable-next-line react-hooks/purity -- a server component, rendered once per request
  const now = Date.now() / 1000
  const lastHour = p?.watchdog.probes.filter((x) => x.t > now - 3600) ?? []
  const okHour = lastHour.filter((x) => x.ms >= 0)
  const proxyTone = !p
    ? "bad"
    : !p.pool.available_nodes
      ? "bad"
      : p.watchdog.fails_in_a_row
        ? "warn"
        : "ok"
  const info = "info" in redis ? redis.info : null
  const up = t("OK", "正常")
  const down = t("Can't connect", "连不上")

  return (
    <>
      <PageHeader crumbs={[[t("Ops", "运维"), "/"], [t("Status", "状态")]]} />
      <AutoRefresh seconds={30} />
      <div className="flex flex-col gap-5 p-4 md:p-6">
        <PageTitle title={t("Status", "状态")} />
        <StorageStatus />
        <BackupStatus />
        <CapacityStatus />

        <div className="grid gap-3 sm:grid-cols-3 md:gap-4">
          <Stat
            label={
              <span className="flex items-center justify-between">
                {t("Proxy subpool", "代理 subpool")}
                <Health tone={proxyTone}>
                  {!p
                    ? t("Not running", "没在运行")
                    : !p.pool.available_nodes
                      ? t("No available node", "没有可用节点")
                      : p.watchdog.fails_in_a_row
                        ? t("Probe failing", "探测失败")
                        : up}
                </Health>
              </span>
            }
            value={p ? p.pool.available_nodes : "—"}
            unit={
              p
                ? t(
                    `/ ${p.pool.total_nodes} nodes available`,
                    `/ ${p.pool.total_nodes} 个节点可用`
                  )
                : undefined
            }
            note={
              p
                ? lastHour.length
                  ? t(
                      `${okHour.length}/${lastHour.length} probes OK in the last hour`,
                      `最近 1 小时探测 ${okHour.length}/${lastHour.length} 次成功`
                    )
                  : p.watchdog.interval_sec
                    ? t("No watchdog probes yet", "看门狗还没有探测结果")
                    : t("Watchdog off", "看门狗没开")
                : t("The stats endpoint doesn't answer", "统计接口连不上")
            }
          />
          <Stat
            label={
              <span className="flex items-center justify-between">
                PostgreSQL
                <Health tone={"error" in pg ? "bad" : "ok"}>
                  {"error" in pg ? down : up}
                </Health>
              </span>
            }
            value={"error" in pg ? "—" : pg.conns}
            unit={
              "error" in pg
                ? undefined
                : t(`/ ${pg.max_conn} connections`, `/ ${pg.max_conn} 个连接`)
            }
            note={
              "error" in pg
                ? pg.error
                : t(
                    `query ${ms(pg.ms)} · hotday database ${fmtBytes(pg.size)}`,
                    `查询 ${ms(pg.ms)} · hotday 库 ${fmtBytes(pg.size)}`
                  )
            }
          />
          <Stat
            label={
              <span className="flex items-center justify-between">
                Redis
                <Health tone={info ? "ok" : "bad"}>{info ? up : down}</Health>
              </span>
            }
            value={info ? info.used_memory_human : "—"}
            unit={info ? t("memory", "内存") : undefined}
            note={
              info && "ms" in redis
                ? t(
                    `query ${ms(redis.ms!)} · ${count(Number(info.connected_clients), "client")}`,
                    `查询 ${ms(redis.ms!)} · ${info.connected_clients} 个客户端`
                  )
                : "error" in redis
                  ? redis.error
                  : undefined
            }
          />
        </div>

        {p ? (
          <Proxy t={t} p={p} lastHour={lastHour} now={now} />
        ) : (
          <Alert className="border-destructive/15 bg-destructive/5 text-destructive">
            <RiErrorWarningLine />
            <AlertTitle>
              {t("The proxy isn't running", "代理没在运行")}
            </AlertTitle>
            <AlertDescription>
              <span className="font-mono break-all">
                {"error" in proxy && proxy.error}
              </span>
              <br />
              {t(
                "Sources that use the subpool proxy fail this round. On the server: sudo systemctl status subpool; logs are in /srv/projects/subpool/logs/.",
                "用 subpool 代理的源这一轮会失败。在服务器上看 sudo systemctl status subpool，日志在 /srv/projects/subpool/logs/。"
              )}
            </AlertDescription>
          </Alert>
        )}

        <div className="grid gap-4 lg:grid-cols-2">
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                PostgreSQL
                <Health tone={"error" in pg ? "bad" : "ok"}>
                  {"error" in pg ? down : up}
                </Health>
              </CardTitle>
            </CardHeader>
            <CardContent>
              {"error" in pg ? (
                <span className="font-mono text-sm break-all text-destructive">
                  {pg.error}
                </span>
              ) : (
                <Facts
                  rows={[
                    [t("Version", "版本"), pg.version],
                    [
                      t("Up for", "已运行"),
                      t(
                        `${t.uptime(now - pg.started)} (since ${t.day(pg.started)})`,
                        `${t.uptime(now - pg.started)}（${t.day(pg.started)}起）`
                      ),
                    ],
                    [
                      t("Connections", "连接"),
                      t(
                        `${pg.conns} / ${pg.max_conn}, ${pg.active} active`,
                        `${pg.conns} / ${pg.max_conn}，${pg.active} 个在执行`
                      ),
                    ],
                    [t("hotday database", "hotday 库"), fmtBytes(pg.size)],
                    [
                      t("Cache hit rate", "缓存命中率"),
                      pg.hit == null ? "—" : pct(pg.hit, 1),
                    ],
                    [
                      t("Deadlocks", "死锁"),
                      t(
                        `${fmtNum(pg.deadlocks)} since the stats were reset`,
                        `${fmtNum(pg.deadlocks)} 次（统计重置以来）`
                      ),
                    ],
                    [t("This query", "这次查询"), ms(pg.ms)],
                  ]}
                />
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2">
                Redis
                <Health tone={info ? "ok" : "bad"}>{info ? up : down}</Health>
              </CardTitle>
            </CardHeader>
            <CardContent>
              {!info ? (
                <span className="font-mono text-sm break-all text-destructive">
                  {"error" in redis && redis.error}
                </span>
              ) : (
                <Facts
                  rows={[
                    [t("Version", "版本"), info.redis_version],
                    [
                      t("Up for", "已运行"),
                      t.uptime(Number(info.uptime_in_seconds)),
                    ],
                    [
                      t("Memory", "内存"),
                      t(
                        `${info.used_memory_human}, peak ${info.used_memory_peak_human}, limit ${info.maxmemory_human === "0B" ? "none" : info.maxmemory_human}`,
                        `${info.used_memory_human}，峰值 ${info.used_memory_peak_human}，上限 ${info.maxmemory_human === "0B" ? "不限" : info.maxmemory_human}`
                      ),
                    ],
                    [t("Clients", "客户端"), info.connected_clients],
                    [
                      t("Ops per second", "每秒操作"),
                      info.instantaneous_ops_per_sec,
                    ],
                    [
                      t("Hit rate", "命中率"),
                      pct(
                        Number(info.keyspace_hits),
                        Number(info.keyspace_hits) +
                          Number(info.keyspace_misses)
                      ),
                    ],
                    [
                      t("Keys", "键"),
                      Object.keys(info)
                        .filter((k) => /^db\d+$/.test(k))
                        .map((k) => {
                          const n = info[k].match(/keys=(\d+)/)?.[1]
                          return t(`${k} ${n}`, `${k} ${n} 个`)
                        })
                        .join(t(", ", "，")) || t("none", "没有"),
                    ],
                    [
                      t("Last save", "上次落盘"),
                      t(
                        `${t.time(Number(info.rdb_last_save_time))}, ${info.rdb_last_bgsave_status}`,
                        `${t.time(Number(info.rdb_last_save_time))}，${info.rdb_last_bgsave_status === "ok" ? "成功" : info.rdb_last_bgsave_status}`
                      ),
                    ],
                    [
                      t("This query", "这次查询"),
                      "ms" in redis ? ms(redis.ms!) : "—",
                    ],
                  ]}
                />
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </>
  )
}

/** subpool's /stats as the sections of its old dashboard: the pool in three numbers, each
 * subscription and the watchdog's probes. */
function Proxy({
  t,
  p,
  lastHour,
  now,
}: {
  t: Translate
  p: ProxyStats
  lastHour: Probe[]
  now: number
}) {
  const { pool, watchdog, subscribe } = p
  const dials = pool.dial_ok + pool.dial_fail
  // A pool always loses some dials to dead nodes; only a high share is worth flagging.
  const failShare = dials ? pool.dial_fail / dials : 0
  const okHour = lastHour.filter((x) => x.ms >= 0)
  const probes = watchdog.probes
  const last = probes.at(-1)
  const lastFail = probes.findLast((x) => x.ms < 0)
  const loaded = t.time(Date.parse(subscribe.at) / 1000)

  return (
    <>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 pt-2">
        <h2 className="text-lg font-semibold">
          {t("Proxy subpool", "代理 subpool")}
        </h2>
        <span className="text-sm text-muted-foreground">
          {[
            p.version,
            t(
              `up ${t.uptime(pool.uptime_sec)}`,
              `已运行 ${t.uptime(pool.uptime_sec)}`
            ),
            pool.strategy,
            t(
              `nodes checked every ${pool.check_interval_sec} s`,
              `每 ${pool.check_interval_sec} 秒检测节点`
            ),
          ].join(" · ")}
        </span>
      </div>

      <div className="grid gap-3 sm:grid-cols-3 md:gap-4">
        <Stat
          label={t("Available nodes", "可用节点")}
          value={fmtNum(pool.available_nodes)}
          unit={`/ ${fmtNum(pool.total_nodes)}`}
          note={
            <Meter
              value={pool.available_nodes}
              max={pool.total_nodes}
              className="mt-1.5"
            />
          }
        />
        <Stat
          label={t("Dials", "拨号")}
          value={fmtNum(dials)}
          note={
            <span className={cn(failShare > 0.1 && "text-destructive")}>
              {failShare > 0.1 && "✕ "}
              {t(
                `${fmtNum(pool.dial_fail)} failed`,
                `失败 ${fmtNum(pool.dial_fail)} 次`
              )}
              {pool.dial_fail > 0 && ` · ${pct(pool.dial_fail, dials)}`}
            </span>
          }
        />
        <Stat
          label={t("Watchdog, last hour", "看门狗（近一小时）")}
          value={watchdog.interval_sec ? okHour.length : t("Off", "没开")}
          unit={watchdog.interval_sec ? `/ ${lastHour.length}` : undefined}
          note={
            !watchdog.interval_sec ? undefined : watchdog.fails_in_a_row ? (
              <span className="text-destructive">
                {t(
                  `✕ failed ${watchdog.fails_in_a_row} in a row`,
                  `✕ 连续失败 ${watchdog.fails_in_a_row} 次`
                )}
              </span>
            ) : okHour.length ? (
              t(
                `${ms(okHour.reduce((a, x) => a + x.ms, 0) / okHour.length)} on average`,
                `平均 ${ms(okHour.reduce((a, x) => a + x.ms, 0) / okHour.length)}`
              )
            ) : last ? undefined : (
              t("No probes yet", "还没有探测")
            )
          }
        />
      </div>

      <Card className="gap-3 py-2">
        <CardHeader className="pt-4">
          <CardTitle className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            {t("Subscriptions", "订阅")}
            <span
              className={cn(
                "text-sm font-normal",
                subscribe.error ? "text-destructive" : "text-muted-foreground"
              )}
            >
              {subscribe.error
                ? `✕ ${subscribe.error}`
                : t(`loaded ${loaded}`, `${loaded} 加载`)}
            </span>
          </CardTitle>
          <CardAction>
            <Link
              href="/config?tab=subpool"
              className="text-sm underline-offset-4 hover:underline"
            >
              {t("Edit", "编辑")}
            </Link>
          </CardAction>
        </CardHeader>
        <Table aria-label={t("Subscriptions", "订阅")}>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead className="pl-4 sm:pl-6">
                {t("Subscription", "订阅")}
              </TableHead>
              <TableHead className="hidden sm:table-cell">
                {t("Nodes", "节点")}
              </TableHead>
              <TableHead>{t("Traffic", "流量")}</TableHead>
              <TableHead className="pr-4 sm:pr-3">
                {t("Expires", "到期")}
              </TableHead>
              <TableHead className="hidden pr-4 sm:table-cell sm:pr-6">
                {t("Load", "加载")}
              </TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {(subscribe.sources ?? []).map((s, i) => {
              const q = s.quota && quotaLevel(s.quota, now)
              const day = s.quota?.expire ? t.day(s.quota.expire) : ""
              return (
                <Fragment key={`${i}-${s.name}`}>
                  <TableRow className={cn(s.error && "border-b-0")}>
                    <TableCell className="w-full max-w-0 pl-4 sm:pl-6">
                      <span className="block truncate" title={s.name}>
                        {s.kind === "file"
                          ? t(`File ${s.name}`, `文件 ${s.name}`)
                          : s.name.replace(/^https?:\/\//, "")}
                      </span>
                    </TableCell>
                    <TableCell className="hidden sm:table-cell">
                      <span className="flex items-center gap-3 tabular-nums">
                        <Meter
                          value={s.available}
                          max={s.nodes}
                          className="w-20"
                        />
                        {s.available} / {s.nodes}
                      </span>
                    </TableCell>
                    <TableCell>
                      {q && q.share != null ? (
                        // phones: the meter goes under the numbers, where it costs no width
                        <span className="flex flex-col-reverse gap-1 tabular-nums sm:flex-row sm:items-center sm:gap-3">
                          <Meter
                            value={q.used}
                            max={s.quota!.total}
                            level={q.traffic}
                            className="sm:w-20"
                          />
                          {fmtBytesOf(q.used, s.quota!.total)}
                        </span>
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell className="pr-4 tabular-nums sm:pr-3">
                      {!q ? (
                        "—"
                      ) : q.days == null ? (
                        <span className="text-muted-foreground">
                          {t("never", "不过期")}
                        </span>
                      ) : q.days < 0 ? (
                        <span className="text-destructive">
                          {t(`✕ expired ${day}`, `✕ ${day}已过期`)}
                        </span>
                      ) : (
                        <>
                          {q.expiry && (
                            <span className="text-amber-500">▲ </span>
                          )}
                          {day}
                          <span className="hidden text-muted-foreground sm:inline">
                            {t(` · ${q.days} d`, ` · ${q.days} 天`)}
                          </span>
                        </>
                      )}
                    </TableCell>
                    <TableCell className="hidden pr-4 text-muted-foreground tabular-nums sm:table-cell sm:pr-6">
                      {t.ms(s.ms)}
                    </TableCell>
                  </TableRow>
                  {s.error && (
                    <TableRow className="hover:bg-transparent">
                      <TableCell
                        colSpan={5}
                        className="pt-0 pr-4 pl-4 font-mono text-xs [overflow-wrap:anywhere] whitespace-normal text-destructive sm:pr-6 sm:pl-6"
                      >
                        ✕ {s.error}
                      </TableCell>
                    </TableRow>
                  )}
                </Fragment>
              )
            })}
          </TableBody>
        </Table>
      </Card>

      {watchdog.interval_sec > 0 && (
        <Card>
          <CardHeader>
            <CardTitle className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
              {t("Watchdog", "看门狗")}
              <span className="text-sm font-normal text-muted-foreground">
                {[
                  watchdog.target,
                  t(
                    `every ${watchdog.interval_sec} s`,
                    `每 ${watchdog.interval_sec} 秒`
                  ),
                  watchdog.fail_limit &&
                    t(
                      `restarts after ${watchdog.fail_limit} failures in a row`,
                      `连续失败 ${watchdog.fail_limit} 次就重启`
                    ),
                  probes.length > lastHour.length &&
                    t(
                      `${pct(probes.filter((x) => x.ms >= 0).length, probes.length)} OK over ${t.uptime(probes.length * watchdog.interval_sec)}`,
                      `最近 ${t.uptime(probes.length * watchdog.interval_sec)} 成功 ${pct(probes.filter((x) => x.ms >= 0).length, probes.length)}`
                    ),
                ]
                  .filter(Boolean)
                  .join(" · ")}
              </span>
            </CardTitle>
          </CardHeader>
          <CardContent className="flex flex-col gap-2">
            {probes.length ? (
              <ProbeBars probes={probes} />
            ) : (
              <span className="text-muted-foreground">
                {t("No probes yet", "还没有探测")}
              </span>
            )}
            {lastFail && (
              <span className="font-mono text-xs break-all text-muted-foreground">
                {t(
                  `Last failure ${t.time(lastFail.t)}: ${lastFail.err}`,
                  `上次失败 ${t.time(lastFail.t)}：${lastFail.err}`
                )}
              </span>
            )}
          </CardContent>
        </Card>
      )}
    </>
  )
}
