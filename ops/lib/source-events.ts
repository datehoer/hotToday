import { createHash } from "node:crypto"

type StatusChange = {
  id: number
  source: string
  state: string
  updated_at: number
  steps: number
  verify: { ts: number } | null
}

// ops.run is append-only within a round. The stream and the initial page use
// the same version so a change between rendering and connecting is not lost.
export function statusVersions(
  start: number | undefined,
  state: string | null,
  reported: string[],
  repairs: StatusChange[]
) {
  // A source detail need not fetch its code and history for every other run.
  return (source?: string) =>
    createHash("sha256")
      .update(
        JSON.stringify([
          start,
          state,
          source ? reported.includes(source) : reported.length,
          repairs
            .filter((r) => !source || r.source === source)
            .map((r) => [r.id, r.state, r.updated_at, r.steps, r.verify?.ts]),
        ])
      )
      .digest("hex")
}

export function sourceEvents(
  signal: AbortSignal,
  getVersion: () => Promise<string>
) {
  const encoder = new TextEncoder()
  let timer: ReturnType<typeof setTimeout>
  let stopped = false
  function stop() {
    stopped = true
    clearTimeout(timer)
    signal.removeEventListener("abort", stop)
  }
  return new ReadableStream<Uint8Array>({
    start(controller) {
      let version = ""
      let heartbeat = 0
      const write = (message: string) =>
        controller.enqueue(encoder.encode(message))
      const check = async () => {
        try {
          const next = await getVersion()
          if (stopped) return
          if (next !== version) {
            write(`data: ${next}\n\n`)
            version = next
            heartbeat = 0
          } else if (++heartbeat >= 5) {
            write(": heartbeat\n\n")
            heartbeat = 0
          }
          timer = setTimeout(check, 3000)
        } catch {
          // EventSource will reconnect. Do not expose database errors.
          if (!stopped) controller.close()
          stop()
        }
      }
      if (signal.aborted) {
        controller.close()
        return
      }
      signal.addEventListener("abort", stop, { once: true })
      write("retry: 5000\n\n")
      void check()
    },
    cancel: stop,
  })
}
