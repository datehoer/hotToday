import { RiArrowLeftSLine, RiArrowRightSLine } from "@remixicon/react"
import Link from "next/link"

import { LinkPending } from "@/components/ops-client"
import { Button } from "@/components/ui/button"
import type { Translate } from "@/lib/i18n"
import { pageBounds } from "@/lib/pagination"
import { fmtNum } from "@/lib/utils"

export function Pagination({
  t,
  label,
  page,
  total,
  size,
  href,
}: {
  t: Translate
  label: string
  page: number
  total: number
  size: number
  href: (page: number) => string
}) {
  const { pages, offset } = pageBounds(page, total, size)
  if (!total) return null
  const start = Math.max(1, Math.min(page - 2, pages - 4))
  const numbers = Array.from(
    { length: Math.min(5, pages) },
    (_, i) => start + i
  )
  const control = (n: number, name: string, content: React.ReactNode) =>
    n < 1 || n > pages ? (
      <Button variant="outline" size="icon-sm" disabled aria-label={name}>
        {content}
      </Button>
    ) : (
      <Button
        variant="outline"
        size="icon-sm"
        nativeButton={false}
        render={<Link href={href(n)} prefetch={false} aria-label={name} />}
      >
        {content}
      </Button>
    )

  return (
    <nav
      aria-label={label}
      className="flex flex-wrap items-center justify-between gap-2 border-t px-4 pt-2 text-sm tabular-nums sm:px-6"
    >
      <span className="text-muted-foreground" aria-live="polite">
        {fmtNum(offset + 1)}–{fmtNum(Math.min(offset + size, total))} /{" "}
        {fmtNum(total)}
      </span>
      {pages > 1 && (
        <div className="flex items-center gap-1">
          {control(
            page - 1,
            t("Previous page", "上一页"),
            <RiArrowLeftSLine />
          )}
          <span className="px-1 text-xs sm:hidden">
            {page} / {pages}
          </span>
          <div className="hidden items-center gap-1 sm:flex">
            {[...new Set([1, ...numbers, pages])].map((n, i, all) => (
              <span key={n} className="inline-flex items-center gap-1">
                {i > 0 && n > all[i - 1] + 1 && (
                  <span aria-hidden className="px-1 text-muted-foreground">
                    …
                  </span>
                )}
                {n === page ? (
                  <span
                    aria-current="page"
                    className="inline-grid size-8 place-items-center rounded-full bg-primary font-medium text-primary-foreground"
                  >
                    {n}
                  </span>
                ) : (
                  <Link
                    href={href(n)}
                    prefetch={false}
                    aria-label={t(`Page ${n}`, `第 ${n} 页`)}
                    className="inline-flex h-8 min-w-8 items-center justify-center rounded-full hover:bg-muted"
                  >
                    {n}
                    <LinkPending />
                  </Link>
                )}
              </span>
            ))}
          </div>
          {control(page + 1, t("Next page", "下一页"), <RiArrowRightSLine />)}
        </div>
      )}
    </nav>
  )
}
