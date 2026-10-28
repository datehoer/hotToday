export { cn } from "cn"

// hotToday runs on Asia/Shanghai time; every time on the site is shown in it. Formatters with words
// (days, durations) are in lib/i18n.ts.
export const clock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Shanghai",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
})

export function fmtHour(epoch: number) {
  return clock.format(epoch * 1000).slice(0, 2)
}

export const daysSince = (epoch: number, now = Date.now() / 1000) =>
  Math.floor((now - epoch) / 86400)

export const fmtNum = (n: number | null | undefined) =>
  n == null ? "—" : n.toLocaleString("en-US")

/** "14.2 GB", "530 MB". */
export function fmtBytes(n: number) {
  const units = ["B", "KB", "MB", "GB", "TB"]
  let i = 0
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024
    i++
  }
  return `${n.toFixed(n < 10 && i ? 1 : 0)} ${units[i]}`
}

/** "28 / 188 GB": both in the unit of the whole. */
export function fmtBytesOf(part: number, whole: number) {
  const unit = fmtBytes(whole).split(" ")[1]
  const i = ["B", "KB", "MB", "GB", "TB"].indexOf(unit)
  const num = (n: number) => {
    const v = n / 1024 ** i
    return v.toFixed(v < 10 && i ? 1 : 0)
  }
  return `${num(part)} / ${num(whole)} ${unit}`
}

/** What a subscription's panel reports, against the marks the pages flag: traffic from 80 % used
 * (95 % is bad), expiry within 14 days (past is bad). */
export function quotaLevel(
  q: { upload: number; download: number; total: number; expire?: number },
  now: number
) {
  const used = q.upload + q.download
  const share = q.total > 0 ? used / q.total : null
  const days = q.expire ? Math.floor((q.expire - now) / 86400) : null
  const level = (bad: boolean, warn: boolean) =>
    bad ? ("bad" as const) : warn ? ("warn" as const) : null
  return {
    used,
    share,
    days,
    traffic: share == null ? null : level(share >= 0.95, share >= 0.8),
    expiry: days == null ? null : level(days < 0, days < 14),
  }
}

/** List length from a ?n= style param: `step` by default, at most `max`. */
export const listSize = (raw: string | undefined, step: number, max: number) =>
  Math.min(max, Math.max(step, Math.floor(Number(raw)) || step))
