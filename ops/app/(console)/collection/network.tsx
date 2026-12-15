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
import type { SourceNetwork, NetworkResult } from "@/lib/collector"
import type { Translate } from "@/lib/i18n"
import { changeNetwork } from "./actions"

const input = "h-9 w-full rounded-md border bg-background px-2 text-sm"
const label = "grid min-w-0 gap-1.5 text-sm"
const help = "text-sm text-muted-foreground"

function resultColor(row: NetworkResult) {
  return row.outcome === "failed"
    ? "text-amber-700 dark:text-amber-400"
    : row.outcome === "skipped"
      ? "text-muted-foreground"
      : "text-emerald-700 dark:text-emerald-400"
}

function resultLabel(row: NetworkResult, t: Translate) {
  if (row.outcome === "parsed") return t("Parsed", "解析成功")
  if (row.outcome === "reachable") return t("Reachable", "可连接")
  const reasons: Record<string, string> = {
    stopped: t("Stopped after refusal", "遇到访问限制，已停测"),
    subpool_unconfigured: t("Subpool not configured", "未配置代理池"),
    subpool_auth: t("Proxy authentication failed", "代理认证失败"),
    subpool_connect: t("Proxy connection failed", "代理连接失败"),
    non_public_address: t("Non-public address", "非公网地址"),
    no_items: t("No usable items", "未提取到条目"),
    no_request: t("No request sent", "未发出请求"),
    network: t("Connection failed", "连接失败"),
    timeout: t("Timed out", "超时"),
    dns: t("DNS lookup failed", "域名解析失败"),
    dns_temporary: t("Temporary DNS failure", "域名解析暂时失败"),
    maintenance: t("Maintenance", "维护中"),
    login_required: t("Sign-in required", "需要登录"),
    access_denied: t("Access denied", "访问受限"),
    tls_verification: t("Certificate check failed", "证书校验失败"),
    redirect: t("Redirect", "发生跳转"),
    challenge: t("Verification required", "需要验证"),
    parse: t("Parsing failed", "解析失败"),
    content_type: t("Unexpected format", "格式不符"),
    too_large: t("Response too large", "响应过大"),
    route_rejected: t("Outside allowed URLs", "地址未获准"),
  }
  return (
    reasons[row.reason ?? ""] ??
    (row.status && row.status >= 400 ? t("HTTP error", "请求失败") : null) ??
    (row.outcome === "skipped" ? t("Skipped", "已跳过") : t("Failed", "失败"))
  )
}

export function NetworkPanel({
  source,
  data,
  t,
  notice,
}: {
  source: string
  data: SourceNetwork | null
  t: Translate
  notice?: string
}) {
  if (!data)
    return (
      <div id="network" className={help}>
        {t(
          "Network settings unavailable. Check the internal service version.",
          "网络配置暂不可用，请检查内部服务版本。"
        )}
      </div>
    )
  const { policy, test } = data
  const pending = test?.state === "queued" || test?.state === "running"
  const modified =
    policy.client !== "default" ||
    policy.route !== "default" ||
    policy.timeout_seconds !== null ||
    policy.retries !== null
  const route = (value: string) =>
    value === "direct" ? t("Direct", "直连") : value
  const defaults = t("Default", "默认")
  const feedback: Record<string, string> = {
    "network-reset": t("Restored source defaults.", "已恢复来源默认设置。"),
    "network-saved": t(
      "Saved for the next collection.",
      "已保存，下次采集时生效。"
    ),
    "network-error": t(
      "Action failed. Check the service, settings and permissions.",
      "操作失败，请检查服务、配置和权限。"
    ),
    recent: t(
      "Showing the latest test. Allow 30 seconds between tests.",
      "已显示最近一次测试，两次测试需间隔 30 秒。"
    ),
  }
  return (
    <Card id="network" className="min-w-0 scroll-mt-20">
      <CardHeader>
        <CardTitle>{t("Network settings", "采集网络")}</CardTitle>
      </CardHeader>
      <CardContent className="grid min-w-0 gap-4">
        {feedback[notice ?? ""] && (
          <p role="status" className="text-sm">
            {feedback[notice ?? ""]}
          </p>
        )}
        <form
          key={JSON.stringify(policy)}
          action={changeNetwork}
          className="grid gap-3"
        >
          <input type="hidden" name="source" value={source} />
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <label className={label}>
              {t("HTTP client", "请求客户端")}
              <select
                name="client"
                disabled={!data.switchable}
                defaultValue={policy.client}
                className={input}
              >
                <option value="default">
                  {defaults} ·{" "}
                  {data.default_client === "plugin"
                    ? t("Plugin", "原插件")
                    : data.default_client}
                </option>
                <option value="aiohttp">aiohttp</option>
                <option value="curl_cffi">curl_cffi</option>
              </select>
            </label>
            <label className={label}>
              {t("Network route", "网络出口")}
              <select
                name="route"
                disabled={!data.switchable}
                defaultValue={policy.route}
                className={input}
              >
                <option value="default">
                  {defaults} · {route(data.default_route)}
                </option>
                <option value="direct">{t("Direct", "直连")}</option>
                <option value="subpool" disabled={!data.subpool_configured}>
                  subpool
                </option>
              </select>
            </label>
            <label className={label}>
              {t("Timeout (seconds)", "超时（秒）")}
              <input
                className={input}
                type="number"
                min={3}
                max={60}
                name="timeout_seconds"
                placeholder={defaults + " · 3–60"}
                defaultValue={policy.timeout_seconds ?? ""}
              />
            </label>
            <label className={label}>
              {t("Retries", "重试次数")}
              <input
                className={input}
                type="number"
                min={0}
                max={2}
                name="retries"
                placeholder={defaults + " · 0–2"}
                defaultValue={policy.retries ?? ""}
              />
            </label>
          </div>
          {data.scope === "board" && (
            <p className={help}>
              {t(
                "With both defaults, the original plugin runs. Choosing just a route uses curl_cffi for JSON and aiohttp for other boards.",
                "两项都留默认时沿用原插件。只指定出口时，JSON 榜单使用 curl_cffi，其他榜单使用 aiohttp。"
              )}
            </p>
          )}
          {!data.switchable && (
            <p className={help}>
              {t(
                "This source keeps its own client and route. Only timeout and retries can change.",
                "该来源保留专用客户端和出口，可调整超时和重试次数。"
              )}
            </p>
          )}
          {data.switchable && !data.subpool_configured && (
            <p className={help}>
              {t(
                "Subpool is not configured. Only direct connections are available.",
                "服务器尚未配置 subpool，只可使用直连。"
              )}
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            <Button
              type="submit"
              name="action"
              value="save-network"
              variant="outline"
            >
              {t("Save settings", "保存网络配置")}
            </Button>
            {modified && (
              <Button
                type="submit"
                name="action"
                value="reset-network"
                formNoValidate
                variant="ghost"
              >
                {t("Restore defaults", "恢复网络默认值")}
              </Button>
            )}
          </div>
        </form>
        {!!data.routes_7d?.length && (
          <div className="space-y-2 border-t pt-4 text-sm">
            <h3 className="font-medium">
              {t("Batch requests by route · 7 days", "近 7 天各出口批量请求")}
            </h3>
            {data.routes_7d.map((r) => (
              <div
                key={r.route}
                className="flex flex-wrap gap-x-4 gap-y-1 tabular-nums"
              >
                <span>{route(r.route)}</span>
                <span>
                  {t("Successful responses", "成功响应")} {r.ok}/{r.requests}
                </span>
                <span>
                  {t("Connection errors", "连接异常")} {r.connection_errors}
                </span>
                <span>
                  {t("Average", "平均")} {r.avg_ms} ms
                </span>
              </div>
            ))}
            <p className={help}>
              {t(
                "Includes retries and revalidated responses. Excludes test traffic and redirects.",
                "包含重试与缓存复核，排除网络测试和跳转。"
              )}
            </p>
          </div>
        )}
        {data.scope !== "unavailable" && (
          <div className="grid min-w-0 gap-3 border-t pt-4">
            <form
              action={changeNetwork}
              className="flex flex-wrap items-center justify-between gap-2"
            >
              <input type="hidden" name="source" value={source} />
              <h3 className="text-sm font-medium">
                {t("Connection comparison", "网络对照测试")}
              </h3>
              <Button
                type="submit"
                name="action"
                value="compare"
                disabled={pending}
              >
                {pending
                  ? test?.state === "queued"
                    ? t("Queued", "排队中")
                    : t("Testing…", "测试中…")
                  : t("Compare routes", "开始对照测试")}
              </Button>
            </form>
            <p className={help}>
              {data.scope === "homepage"
                ? t(
                    "Tests only the public homepage. This does not verify the plugin.",
                    "只测试公开首页连通性，无法验证插件的完整采集流程。"
                  )
                : data.scope === "board"
                  ? t(
                      "Tests the first ranking request and counts parsed entries.",
                      "测试榜单的首个请求并统计解析条数。"
                    )
                  : t(
                      "Tests the first index request and shows up to five parsed items.",
                      "测试首个列表请求，最多统计 5 条解析结果。"
                    )}{" "}
              {t(
                "Each combination gets one request with a",
                "每组仅请求一次，超时"
              )}{" "}
              {data.test_timeout}{" "}
              {t(
                "second timeout. No settings or collected data are changed.",
                "秒。测试不会修改配置或采集数据。"
              )}
            </p>
            {test && (
              <div role="status" className={help}>
                {t.time(Date.parse(test.finished_at ?? test.queued_at) / 1000)}{" "}
                ·{" "}
                {test.state === "queued"
                  ? t("Waiting for a worker", "等待采集进程")
                  : test.state === "running"
                    ? t("Testing…", "正在测试")
                    : test.state === "failed"
                      ? t(
                          "Test interrupted. Please retry.",
                          "测试中断，请重试。"
                        )
                      : t("Completed", "测试完成")}
                {test.results[0]?.host && " · " + test.results[0].host}
              </div>
            )}
            {!!test?.results.length && (
              <>
                <ul className="min-w-0 divide-y text-sm md:hidden">
                  {test.results.map((row) => (
                    <li className="py-2" key={row.client + row.route}>
                      <div className="flex flex-wrap items-baseline justify-between gap-1">
                        <span className="font-medium">
                          {row.client} · {route(row.route)}
                        </span>
                        <span className={resultColor(row)}>
                          {resultLabel(row, t)}
                        </span>
                      </div>
                      {row.ms != null && (
                        <div className="mt-1 text-xs text-muted-foreground tabular-nums">
                          {[
                            row.status && "HTTP " + row.status,
                            row.ms + " ms",
                            row.bytes != null && row.bytes + " B",
                            row.items != null &&
                              row.items + " " + t("items", "条"),
                          ]
                            .filter(Boolean)
                            .join(" · ")}
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
                <div className="hidden min-w-0 md:block">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        {[
                          t("Client", "客户端"),
                          t("Route", "出口"),
                          "HTTP",
                          t("Time", "耗时"),
                          t("Bytes", "字节"),
                          t("Items", "条数"),
                          t("Result", "结果"),
                        ].map((h) => (
                          <TableHead key={h}>{h}</TableHead>
                        ))}
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {test.results.map((row) => (
                        <TableRow
                          key={row.client + row.route}
                          className="tabular-nums"
                        >
                          <TableCell>{row.client}</TableCell>
                          <TableCell>{route(row.route)}</TableCell>
                          <TableCell>{row.status ?? "—"}</TableCell>
                          <TableCell>
                            {row.ms != null ? row.ms + " ms" : "—"}
                          </TableCell>
                          <TableCell>{row.bytes ?? "—"}</TableCell>
                          <TableCell>{row.items ?? "—"}</TableCell>
                          <TableCell className={resultColor(row)}>
                            {resultLabel(row, t)}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              </>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  )
}
