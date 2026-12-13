"use client"

import { useRouter } from "next/navigation"
import { useEffect, useRef, useState } from "react"

import { useT } from "@/components/ops-client"
import { cn } from "@/lib/utils"

export function LiveSources({
  version,
  source,
}: {
  version: string
  source?: string
}) {
  const t = useT()
  const router = useRouter()
  const [state, setState] = useState<"connecting" | "live" | "fallback">(
    "connecting"
  )
  const seen = useRef(version)

  useEffect(() => {
    seen.current = version
  }, [version])

  useEffect(() => {
    let stream: EventSource | undefined
    let fallback: ReturnType<typeof setInterval> | undefined
    function disconnect() {
      stream?.close()
      clearInterval(fallback)
      fallback = undefined
    }
    function retry() {
      setState("fallback")
      fallback ??= setInterval(() => {
        router.refresh()
        if (stream && stream.readyState === EventSource.CLOSED) connect()
      }, 30_000)
    }
    function connect() {
      disconnect()
      if (document.hidden) return
      if (!window.EventSource) return retry()
      const query = source ? `?source=${encodeURIComponent(source)}` : ""
      stream = new EventSource(`/api/source-events${query}`)
      stream.onerror = retry
      stream.onmessage = ({ data }) => {
        clearInterval(fallback)
        fallback = undefined
        setState("live")
        if (data !== seen.current) {
          seen.current = data
          router.refresh()
        }
      }
    }
    connect()
    document.addEventListener("visibilitychange", connect)
    return () => {
      disconnect()
      document.removeEventListener("visibilitychange", connect)
    }
  }, [router, source])

  return (
    <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
      <span
        className={cn(
          "size-2 rounded-full",
          state === "live" ? "bg-emerald-500" : "bg-amber-500"
        )}
      />
      {state === "live"
        ? t("Live", "实时更新中")
        : state === "fallback"
          ? t("Checking every 30s", "每 30 秒检查一次")
          : t("Connecting…", "连接中…")}
    </span>
  )
}
