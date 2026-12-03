import type { WorkflowRun } from "./types"

export interface WorkflowStreamEvent {
  type: string
  seq?: number
  run_id?: string
  node_id?: string
  status?: string
  error?: string | null
  approved?: boolean
  run?: WorkflowRun
  [key: string]: unknown
}

export interface SseParseState {
  buffer: string
  lastEventId: number | null
  lastSeq: number
}

export function createSseParseState(initialSeq = 0): SseParseState {
  return {
    buffer: "",
    lastEventId: null,
    lastSeq: initialSeq,
  }
}

/**
 * Incrementally parses text chunks from an authenticated fetch-SSE stream.
 * Tracks `id:` sequence cursors and skips duplicate/stale sequence numbers.
 */
export function feedSseChunk(
  state: SseParseState,
  chunkText: string,
): WorkflowStreamEvent[] {
  state.buffer += chunkText.replace(/\r\n/g, "\n")
  const emitted: WorkflowStreamEvent[] = []

  while (true) {
    const boundary = state.buffer.indexOf("\n\n")
    if (boundary === -1) break
    const rawEvent = state.buffer.slice(0, boundary)
    state.buffer = state.buffer.slice(boundary + 2)

    let eventId: number | null = state.lastEventId
    const dataLines: string[] = []
    for (const line of rawEvent.split("\n")) {
      if (line.startsWith("id:")) {
        const parsed = Number.parseInt(line.slice(3).trim(), 10)
        if (Number.isFinite(parsed) && parsed >= 0) eventId = parsed
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart())
      }
    }
    state.lastEventId = null
    const payload = dataLines.join("\n").trim()
    if (!payload || payload === "[DONE]") continue

    let parsed: WorkflowStreamEvent
    try {
      parsed = JSON.parse(payload) as WorkflowStreamEvent
    } catch {
      continue
    }
    if (typeof parsed.seq !== "number" && eventId !== null) {
      parsed.seq = eventId
    }
    if (typeof parsed.seq === "number" && parsed.seq > 0) {
      if (parsed.type !== "workflow_snapshot" && parsed.seq <= state.lastSeq) {
        continue
      }
      state.lastSeq = Math.max(state.lastSeq, parsed.seq)
    }
    emitted.push(parsed)
  }

  return emitted
}

export async function consumeSseStream(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: WorkflowStreamEvent) => void,
  initialSeq = 0,
): Promise<number> {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  const state = createSseParseState(initialSeq)

  try {
    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      const text = decoder.decode(value, { stream: true })
      for (const evt of feedSseChunk(state, text)) {
        onEvent(evt)
      }
    }
    const tail = decoder.decode()
    if (tail) {
      for (const evt of feedSseChunk(state, `${tail}\n\n`)) {
        onEvent(evt)
      }
    }
  } finally {
    reader.releaseLock()
  }
  return state.lastSeq
}
