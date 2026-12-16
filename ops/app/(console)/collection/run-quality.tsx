import type { Counts, Source } from "@/lib/collector"
import type { Translate } from "@/lib/i18n"

const labels: Record<string, [string, string]> = {
  fresh: ["Current", "最新"],
  stale: ["Stale", "已过期"],
  missing: ["No data", "暂无数据"],
  ok: ["OK", "正常"],
  partial: ["Partial", "部分可用"],
  unknown: ["Unknown", "待确认"],
  failed: ["Failed", "失败"],
  not_requested: ["Not requested", "未请求"],
  article: ["Full text", "全文"],
  abstract: ["Abstract", "论文摘要"],
  dataset: ["Dataset", "数据集"],
  board: ["Board", "热榜"],
  lead: ["Link only", "仅线索"],
  summary: ["Summary", "摘要"],
  empty: ["No data", "无数据"],
  restricted: ["Restricted", "访问受限"],
  challenge: ["Verification required", "需要验证"],
  access_denied: ["Access denied", "拒绝访问"],
  login_required: ["Sign-in required", "需要登录"],
  maintenance: ["Maintenance", "维护中"],
  index: ["Index", "列表"],
  detail: ["Detail", "正文"],
  attachment: ["Attachment", "附件"],
  browser: ["Browser headers", "浏览器请求头"],
  hotday: ["HotDay headers", "HotDay 请求头"],
  custom: ["Custom headers", "自定义请求头"],
  direct: ["Direct", "直连"],
}

export function label(t: Translate, value?: string | null) {
  return value && labels[value] ? t(...labels[value]) : value || "—"
}

export function rate(s: Source, window: "24h" | "7d") {
  const totals = s.reliability
  const runs = totals?.[`runs_${window}`]
  if (!runs || !totals) return "—"
  const ok = totals[`ok_${window}`]
  return `${Math.round((1000 * ok) / runs) / 10}% (${ok}/${runs})`
}

export function fullTextRate(s: Source) {
  const counts = s.full_text_24h
  if (!counts) return "—"
  const total = counts.articles + counts.leads
  return total
    ? `${Math.round((1000 * counts.articles) / total) / 10}% (${counts.articles}/${total})`
    : "—"
}

export function RunQuality({ s, t }: { s: Source; t: Translate }) {
  const q = s.stats.quality
  const metrics = [
    [t("Data freshness", "数据时效"), label(t, s.data_status)],
    [t("24h full text", "24 小时全文率"), fullTextRate(s)],
    [t("Index", "列表"), label(t, q?.index)],
    [t("Detail", "详情"), label(t, q?.detail)],
    [t("Saved content", "入库内容"), label(t, q?.content)],
    [t("24h success", "24 小时成功率"), rate(s, "24h")],
    [t("7d success", "7 天成功率"), rate(s, "7d")],
  ]
  return (
    <section
      className="grid gap-3 rounded-xl border p-4 text-sm"
      aria-label={t("Collection quality", "采集质量")}
    >
      <dl className="grid grid-cols-2 gap-4 sm:grid-cols-3 xl:grid-cols-4">
        {metrics.map(([name, value]) => (
          <div key={name}>
            <dt className="text-xs text-muted-foreground">{name}</dt>
            <dd className="mt-1 font-medium tabular-nums">{value}</dd>
          </div>
        ))}
      </dl>
      {q && (
        <div className="flex flex-wrap gap-x-5 gap-y-1 border-t pt-3 text-sm">
          <span>
            {t("Summaries only", "仅摘要")} {q.summaries}
          </span>
          <span>
            {t("Restricted", "访问受限")} {q.restricted}
          </span>
          {q.latest_publication && (
            <span
              className={
                s.publication_stale ? "text-amber-700 dark:text-amber-400" : ""
              }
            >
              {t("Latest publication", "最新发布日期")} {q.latest_publication}
              {s.publication_stale &&
                t(
                  ` · Over ${q.review_days} days old`,
                  ` · 超过 ${q.review_days} 天未更新`
                )}
            </span>
          )}
          {s.last_error && (
            <span>
              {t("First notice", "首条提示")} · {label(t, s.last_error)}
            </span>
          )}
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        {t(
          "Success counts completed batch runs with saved results, including summaries. Single articles and network tests are excluded.",
          "成功率按已结束的批量采集计算。保存摘要也计为成功，单篇请求与网络测试不计入。"
        )}
      </p>
      <p className="text-xs text-muted-foreground">
        {t(
          "Full text is the share of articles among articles and leads saved by batch detail runs in the last 24 hours. Datasets and paper abstracts are excluded. A dash means no eligible items.",
          "全文率按近 24 小时请求正文的批量任务计算，等于全文篇次除以全文与线索总篇次。仅有摘要的线索计入分母，数据集和论文摘要不计。无样本时显示横线。"
        )}
      </p>
    </section>
  )
}

export function Requests({
  network,
  t,
}: {
  network: Counts["network"]
  t: Translate
}) {
  if (!network?.attempts?.length) return null
  const retries = Object.entries(network.retry_reasons ?? {}).map(
    ([why, n]) => label(t, why) + " × " + n
  )
  return (
    <details className="mt-1 text-xs">
      <summary className="cursor-pointer text-muted-foreground">
        {t("Request details", "请求明细")} · {network.attempts.length}
        {!!retries.length &&
          " · " + t("Retried", "已重试") + " " + retries.join(", ")}
      </summary>
      <ol className="mt-2 divide-y rounded-md bg-muted px-2 tabular-nums">
        {network.attempts.map((a, i) => (
          <li key={i} className="py-2 wrap-anywhere">
            <p>
              {[
                label(t, a.stage),
                a.method + " " + a.host + (a.resource ?? ""),
                a.status && "HTTP " + a.status,
                a.reason && label(t, a.reason),
                a.ms + " ms",
              ]
                .filter(Boolean)
                .join(" · ")}
            </p>
            <p className="mt-1 text-muted-foreground">
              {[
                a.client,
                label(t, a.route),
                a.profile,
                label(t, a.header_mode),
                t(`Timeout ${a.timeout}s`, `超时 ${a.timeout} 秒`),
                t(`Attempt ${a.attempt}`, `第 ${a.attempt} 次`),
              ]
                .filter(Boolean)
                .join(" · ")}
            </p>
          </li>
        ))}
      </ol>
    </details>
  )
}
