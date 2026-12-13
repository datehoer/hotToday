import { getUser } from "@/lib/auth"
import { getStatusVersion } from "@/lib/ops"
import { sourceEvents } from "@/lib/source-events"

export async function GET(request: Request) {
  if (!(await getUser())) return new Response(null, { status: 401 })

  const source = new URL(request.url).searchParams.get("source") ?? undefined
  if (source !== undefined && !/^[a-z0-9_]+$/.test(source))
    return new Response(null, { status: 400 })
  // getStatusVersion checks the session on every tick, including shared reads.
  const body = sourceEvents(request.signal, () => getStatusVersion(source))
  return new Response(body, {
    headers: {
      "Content-Type": "text/event-stream; charset=utf-8",
      "Cache-Control": "private, no-store, no-transform",
      "X-Accel-Buffering": "no",
    },
  })
}
