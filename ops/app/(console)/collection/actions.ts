"use server"
import { redirect } from "next/navigation"
import { requireUser } from "@/lib/auth"
import { collector, validKey, type Job, type Run } from "@/lib/collector"

export async function changeCollection(form: FormData) {
  await requireUser()
  const source = String(form.get("source") ?? "")
  if (!validKey(source)) throw new Error("Invalid source")
  const path = "/collection?source=" + source
  const action = form.get("action")
  if (action === "schedule" || action === "default") {
    const minutes = action === "default" ? 0 : Number(form.get("minutes"))
    if (
      !Number.isInteger(minutes) ||
      (minutes !== 0 && (minutes < 5 || minutes > 43200))
    )
      redirect(path + "&notice=failed")
    const result = await collector("sources/" + source + "/schedule", "PATCH", {
      interval_seconds: minutes * 60 || null,
    })
    redirect(path + "&notice=" + (result ? "saved" : "failed"))
  }
  let job: Job | null = null
  if (action === "refresh") {
    job = await collector<Job>("collections", "POST", {
      sources: [source],
      mode: "force",
      priority: "high",
    })
  } else if (action === "retry") {
    const history = await collector<{ items: Run[] }>(
      "sources/" + source + "/history"
    )
    const failure = history?.items.find((r) => String(r.id) === form.get("run"))
      ?.stats.errors?.[Number(form.get("error"))]
    if (
      failure?.url &&
      ["detail", "parse", "detail_parse"].includes(failure.stage)
    ) {
      job = await collector<Job>("articles/resolve", "POST", {
        source,
        url: failure.url,
        mode: "force",
        priority: "high",
      })
    }
  }
  redirect(path + (job ? "&job=" + job.collection_id : "&notice=failed"))
}

export async function changeNetwork(form: FormData) {
  await requireUser()
  const source = String(form.get("source") ?? "")
  if (!validKey(source)) throw new Error("Invalid source")
  const path = "sources/" + source + "/network"
  const back = (notice: string) =>
    "/collection?source=" + source + "&notice=" + notice + "#network"
  const action = form.get("action")
  if (action === "compare") {
    const result = await collector<{ accepted: boolean }>(
      path + "/compare",
      "POST",
      {}
    )
    redirect(
      back(!result ? "network-error" : result.accepted ? "testing" : "recent")
    )
  }
  if (action !== "save-network" && action !== "reset-network")
    redirect(back("network-error"))
  const reset = action === "reset-network"
  function numeric(name: string, min: number, max: number) {
    const value = String(form.get(name) ?? "")
    if (!value || reset) return null
    if (!/^\d+$/.test(value) || Number(value) < min || Number(value) > max)
      redirect(back("network-error"))
    return Number(value)
  }
  const client = reset ? "default" : String(form.get("client") ?? "default")
  const route = reset ? "default" : String(form.get("route") ?? "default")
  if (
    !["default", "aiohttp", "curl_cffi"].includes(client) ||
    !["default", "direct", "subpool"].includes(route)
  )
    redirect(back("network-error"))
  const result = await collector(path, "PATCH", {
    client,
    route,
    timeout_seconds: numeric("timeout_seconds", 3, 60),
    retries: numeric("retries", 0, 2),
  })
  redirect(
    back(!result ? "network-error" : reset ? "network-reset" : "network-saved")
  )
}
