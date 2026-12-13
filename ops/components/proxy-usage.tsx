"use client"

import Link from "next/link"
import { useState, useTransition } from "react"

import { loadProxyUsage } from "@/app/(console)/config/actions"
import { useT } from "@/components/ops-client"
import { Button } from "@/components/ui/button"
import { count } from "@/lib/i18n"
import type { ProxyUsage } from "@/lib/ops"

export function ProxyUsageList() {
  const t = useT()
  const [usage, setUsage] = useState<ProxyUsage>()
  const [pending, start] = useTransition()
  const [failed, setFailed] = useState(false)
  if (!usage)
    return (
      <Button
        variant="outline"
        size="sm"
        className="self-start"
        disabled={pending}
        onClick={() =>
          start(async () => {
            try {
              setUsage(await loadProxyUsage())
            } catch {
              setFailed(true)
            }
          })
        }
      >
        {pending
          ? t("Loading…", "加载中…")
          : failed
            ? t("Retry loading proxy usage", "重试加载代理使用情况")
            : t("Show sources using proxies", "查看使用代理的源")}
      </Button>
    )
  return Object.entries(usage).map(([name, users]) => (
    <p key={name} className="text-muted-foreground">
      {name} · {t(count(users.length, "source"), `${users.length} 个源`)}
      {users.map((s, i) => (
        <span key={s.key}>
          {i === 0 ? " · " : t(", ", "、")}
          <Link href={`/sources/${s.key}`} className="hover:underline">
            {s.name}
          </Link>
          {!s.enabled && t(" (disabled)", "（停用）")}
        </span>
      ))}
    </p>
  ))
}
