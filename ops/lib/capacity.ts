export type CapacitySample = {
  sampled_at: number
  database_bytes: number
  parts: Record<string, number>
  mount_host: string | null
  mount_path: string | null
  mount_device: string | null
  total_bytes: number | null
  free_bytes: number | null
}

const day = 86400
const utcDay = (s: CapacitySample) => Math.floor(s.sampled_at / day)
const valid = (value: number | null) =>
  value != null && Number.isSafeInteger(value) && value >= 0

// The reader supplies at most 31 daily samples, newest first. Missing days
// never turn a change between two arbitrary samples into a weekly rate.
export function capacitySummary(
  samples: CapacitySample[],
  now = Date.now() / 1000
) {
  const latest = samples[0]
  if (!latest) return null
  const future = latest.sampled_at > now
  const stale = now - latest.sampled_at > 2 * day
  function window(days: number) {
    const rows = samples.slice(0, days + 1)
    if (
      future ||
      rows.length <= days ||
      rows.some((s, i) => utcDay(s) !== utcDay(latest) - i)
    )
      return null
    const elapsed = (latest.sampled_at - rows[days].sampled_at) / day
    return elapsed >= days - 0.5 ? { rows, elapsed } : null
  }
  const week = window(7)
  const month = window(30)
  type Metric = (s: CapacitySample) => number | null
  function rate(w: ReturnType<typeof window>, read: Metric) {
    if (!w || w.rows.some((s) => !valid(read(s)))) return null
    return (read(latest)! - read(w.rows.at(-1)!)!) / w.elapsed
  }
  function metric(read: Metric) {
    return {
      bytes: read(latest),
      week: rate(week, read),
      month: rate(month, read),
    }
  }
  const database = metric((s) => s.database_bytes)
  function part(name: string) {
    return metric((s) => (valid(s.parts[name]) ? s.parts[name] : null))
  }
  const other = metric((s) => {
    const sizes = Object.values(s.parts)
    const rest = s.database_bytes - sizes.reduce((sum, bytes) => sum + bytes, 0)
    // Concurrent writes can make the sum of measurements exceed the total.
    return sizes.every(valid) && valid(rest) ? rest : null
  })

  const mounted =
    latest.mount_host &&
    latest.mount_path &&
    latest.mount_device &&
    valid(latest.free_bytes) &&
    valid(latest.total_bytes) &&
    latest.total_bytes! > 0 &&
    latest.free_bytes! <= latest.total_bytes!
  const disk = mounted
    ? {
        host: latest.mount_host!,
        path: latest.mount_path!,
        total: latest.total_bytes!,
        free: latest.free_bytes!,
        // The entire filesystem can change independently of the database.
        dailyUse: rate(week, (s) =>
          s.mount_host === latest.mount_host &&
          s.mount_device === latest.mount_device &&
          s.mount_path === latest.mount_path &&
          s.total_bytes === latest.total_bytes &&
          s.free_bytes != null &&
          s.free_bytes <= s.total_bytes!
            ? s.total_bytes! - s.free_bytes
            : null
        ),
      }
    : null
  const daysLeft =
    !stale && disk?.dailyUse != null && disk.dailyUse > 0
      ? Math.floor(disk.free / disk.dailyUse)
      : null
  return { latest, database, part, other, disk, daysLeft, stale, future }
}
