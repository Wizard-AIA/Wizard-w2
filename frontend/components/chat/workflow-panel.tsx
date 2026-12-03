"use client"

import {
  Check,
  CheckCircle2,
  CircleDot,
  Database,
  GitBranch,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  ShieldAlert,
  Square,
  X,
  XCircle,
} from "lucide-react"
import { useCallback, useEffect, useRef, useState } from "react"

import { api } from "@/lib/api"
import type { SQLQueryResponse, SwarmTreeResponse, WorkflowNodeSpec, WorkflowRun } from "@/lib/types"
import { cn } from "@/lib/utils"

interface GatePauseInfo {
  category?: string
  subject?: string
  detail?: string
  pending_plan?: string
}

function readGateInfo(node: WorkflowNodeSpec): GatePauseInfo | null {
  if (node.status !== "paused") return null
  if (node.result && typeof node.result === "object") {
    return node.result as GatePauseInfo
  }
  return { detail: `Approval required for step "${node.name}".` }
}

function nodeIcon(status: WorkflowNodeSpec["status"]) {
  switch (status) {
    case "completed":
      return <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-500" />
    case "running":
      return <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-primary" />
    case "paused":
      return <Pause className="h-3.5 w-3.5 shrink-0 text-amber-500" />
    case "failed":
      return <XCircle className="h-3.5 w-3.5 shrink-0 text-destructive" />
    default:
      return <CircleDot className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
  }
}

export function WorkflowPanel() {
  const [goal, setGoal] = useState("")
  const [runs, setRuns] = useState<WorkflowRun[]>([])
  const [swarm, setSwarm] = useState<SwarmTreeResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [decidingNode, setDecidingNode] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const seqByRun = useRef<Record<string, number>>({})

  const [sqlOpen, setSqlOpen] = useState(false)
  const [sqlQuery, setSqlQuery] = useState("SELECT * FROM df LIMIT 20")
  const [sqlLoading, setSqlLoading] = useState(false)
  const [sqlError, setSqlError] = useState<string | null>(null)
  const [sqlResult, setSqlResult] = useState<SQLQueryResponse | null>(null)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      const [wfRes, swarmRes] = await Promise.all([api.listWorkflows(), api.swarmTree()])
      setRuns(wfRes.runs || [])
      setSwarm(swarmRes)
      setError(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load workflows.")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  const activeRunId = runs.find((r) => r.status === "running" || r.status === "pending")?.id ?? null

  useEffect(() => {
    if (!activeRunId) return
    const controller = new AbortController()
    let cancelled = false
    let terminated = false

    const waitRetry = (ms: number) =>
      new Promise<void>((resolve) => {
        if (cancelled || controller.signal.aborted) {
          resolve()
          return
        }
        const timer = setTimeout(() => {
          controller.signal.removeEventListener("abort", onAbort)
          resolve()
        }, ms)
        const onAbort = () => {
          clearTimeout(timer)
          resolve()
        }
        controller.signal.addEventListener("abort", onAbort, { once: true })
      })

    const connect = async () => {
      let attempt = 0
      while (!cancelled && !controller.signal.aborted && !terminated) {
        try {
          const nextSeq = await api.streamWorkflowEvents(activeRunId, {
            afterSeq: seqByRun.current[activeRunId] ?? 0,
            signal: controller.signal,
            onEvent: (evt) => {
              if (typeof evt.seq === "number" && evt.seq > 0) {
                seqByRun.current[activeRunId] = Math.max(seqByRun.current[activeRunId] ?? 0, evt.seq)
              }
              if (evt.type === "workflow_snapshot" && evt.run) {
                const snap = evt.run
                if (snap.status === "completed" || snap.status === "failed" || snap.status === "cancelled") {
                  terminated = true
                }
                setRuns((prev) => {
                  const idx = prev.findIndex((item) => item.id === snap.id)
                  if (idx === -1) return [snap, ...prev]
                  const updated = [...prev]
                  updated[idx] = snap
                  return updated
                })
                return
              }
              if (evt.type === "workflow_completed" || evt.type === "workflow_cancelled") {
                terminated = true
              }
              if (
                evt.type === "workflow_node_started" ||
                evt.type === "workflow_node_completed" ||
                evt.type === "workflow_node_failed" ||
                evt.type === "workflow_paused" ||
                evt.type === "workflow_completed" ||
                evt.type === "workflow_cancelled" ||
                evt.type === "workflow_gate_decided"
              ) {
                void refresh()
              }
            },
          })
          seqByRun.current[activeRunId] = nextSeq
          attempt = 0
        } catch {
          attempt += 1
        }
        if (cancelled || controller.signal.aborted || terminated) {
          break
        }
        try {
          const wfRes = await api.listWorkflows()
          if (cancelled || controller.signal.aborted) break
          const updatedRuns = wfRes.runs || []
          setRuns(updatedRuns)
          const current = updatedRuns.find((item) => item.id === activeRunId)
          if (!current || (current.status !== "running" && current.status !== "pending")) {
            terminated = true
            break
          }
        } catch {
          // Transient refresh failure; retry stream with bounded backoff.
        }
        await waitRetry(Math.min(5000, 1000 * Math.max(1, attempt)))
      }
    }

    void connect()
    return () => {
      cancelled = true
      controller.abort()
    }
  }, [activeRunId, refresh])

  const launch = async (event: React.FormEvent) => {
    event.preventDefault()
    const trimmed = goal.trim()
    if (!trimmed) return
    setSubmitting(true)
    try {
      await api.createWorkflow({ name: "Autonomous Analysis", goal: trimmed, background: true })
      setGoal("")
      await refresh()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start workflow.")
    } finally {
      setSubmitting(false)
    }
  }

  const control = async (runId: string, action: "pause" | "resume" | "cancel") => {
    try {
      if (action === "pause") await api.pauseWorkflow(runId)
      else if (action === "resume") await api.resumeWorkflow(runId, true)
      else await api.cancelWorkflow(runId)
      await refresh()
    } catch (err) {
      setError(err instanceof Error ? err.message : `Could not ${action} workflow.`)
    }
  }

  const decideGate = async (runId: string, nodeId: string, approved: boolean) => {
    const key = `${runId}:${nodeId}`
    setDecidingNode(key)
    try {
      await api.decideWorkflowGate(runId, nodeId, { approved, resume: approved, background: true })
      await refresh()
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not submit gate decision.")
    } finally {
      setDecidingNode(null)
    }
  }

  const executeSqlPreview = async (event: React.FormEvent) => {
    event.preventDefault()
    const trimmed = sqlQuery.trim()
    if (!trimmed) return
    setSqlLoading(true)
    setSqlError(null)
    try {
      const res = await api.runSql({ query: trimmed, limit: 50 })
      setSqlResult(res)
    } catch (err) {
      setSqlError(err instanceof Error ? err.message : "SQL preview failed.")
    } finally {
      setSqlLoading(false)
    }
  }

  return (
    <div className="flex h-full flex-col gap-3 overflow-y-auto p-3 text-[12.5px]">
      <form onSubmit={(e) => void launch(e)} className="flex gap-1.5">
        <input
          type="text"
          value={goal}
          onChange={(e) => setGoal(e.target.value)}
          placeholder="Launch autonomous DAG goal..."
          className="min-w-0 flex-1 rounded-lg border border-border bg-background px-2.5 py-1.5 text-[12px] focus:outline-none focus:ring-1 focus:ring-ring"
        />
        <button
          type="submit"
          disabled={submitting || !goal.trim()}
          className="rounded-lg bg-primary px-2.5 py-1.5 text-[12px] font-medium text-primary-foreground disabled:opacity-50"
        >
          {submitting ? "Starting..." : "Run"}
        </button>
        <button
          type="button"
          onClick={() => setSqlOpen((open) => !open)}
          aria-label="Toggle SQL Preview"
          title="Bounded read-only SQL preview"
          className={cn(
            "flex h-8 w-8 items-center justify-center rounded-lg border border-border text-muted-foreground hover:bg-muted",
            sqlOpen && "bg-muted text-foreground",
          )}
        >
          <Database className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          onClick={() => void refresh()}
          aria-label="Refresh workflows"
          className="flex h-8 w-8 items-center justify-center rounded-lg border border-border text-muted-foreground hover:bg-muted"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
        </button>
      </form>

      {error && <p className="rounded-md bg-destructive/10 px-2.5 py-1.5 text-[11.5px] text-destructive">{error}</p>}

      {sqlOpen && (
        <div className="space-y-2 rounded-xl border border-border bg-card p-2.5 shadow-xs">
          <div className="flex items-center justify-between">
            <span className="font-mono text-[10.5px] uppercase tracking-[0.14em] text-muted-foreground">
              Bounded SQL Preview (JSON)
            </span>
            {sqlResult && (
              <span className="font-mono text-[10px] text-muted-foreground">
                {sqlResult.source} · {sqlResult.row_count} row(s){sqlResult.truncated ? " · truncated" : ""}
              </span>
            )}
          </div>
          <form onSubmit={(e) => void executeSqlPreview(e)} className="flex flex-col gap-1.5">
            <textarea
              value={sqlQuery}
              onChange={(e) => setSqlQuery(e.target.value)}
              rows={2}
              placeholder="SELECT * FROM df LIMIT 20"
              className="w-full rounded-lg border border-border bg-background px-2 py-1.5 font-mono text-[11px] focus:outline-none focus:ring-1 focus:ring-ring"
            />
            <div className="flex justify-end">
              <button
                type="submit"
                disabled={sqlLoading || !sqlQuery.trim()}
                className="rounded-md bg-primary px-2.5 py-1 text-[11px] font-medium text-primary-foreground disabled:opacity-50"
              >
                {sqlLoading ? "Running..." : "Run Preview"}
              </button>
            </div>
          </form>
          {sqlError && <p className="rounded bg-destructive/10 px-2 py-1 text-[11px] text-destructive">{sqlError}</p>}
          {sqlResult && sqlResult.columns.length > 0 && (
            <div className="max-h-48 overflow-auto rounded-md border border-border/70">
              <table className="w-full border-collapse text-left font-mono text-[10.5px]">
                <thead className="sticky top-0 bg-muted">
                  <tr>
                    {sqlResult.columns.map((col) => (
                      <th key={col} className="border-b border-border px-2 py-1 font-medium text-foreground">
                        {col}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {sqlResult.rows.slice(0, 50).map((row, idx) => (
                    <tr key={idx} className="border-b border-border/40 last:border-0">
                      {sqlResult.columns.map((col) => (
                        <td key={col} className="max-w-[160px] truncate px-2 py-1 text-foreground/90">
                          {row[col] === null || row[col] === undefined ? "null" : String(row[col])}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      <div className="space-y-2.5">
        {runs.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border p-4 text-center text-muted-foreground">
            <GitBranch className="mx-auto mb-1.5 h-4 w-4 opacity-60" />
            <p className="text-[12px]">No workflows yet. Enter a goal above to run a multi-agent DAG.</p>
          </div>
        ) : (
          runs.map((run) => {
            const nodes = Object.values(run.dag?.nodes || {})
            return (
              <div key={run.id} className="rounded-xl border border-border bg-card p-2.5 shadow-xs">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="truncate font-medium text-foreground">{run.goal}</p>
                    <p className="font-mono text-[10.5px] text-muted-foreground">
                      {run.id} · {run.status} · {run.data_mode}
                    </p>
                  </div>
                  <div className="flex shrink-0 items-center gap-1">
                    {run.status === "running" && (
                      <button
                        type="button"
                        onClick={() => void control(run.id, "pause")}
                        title="Pause workflow"
                        className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <Pause className="h-3.5 w-3.5" />
                      </button>
                    )}
                    {run.status === "paused" && (
                      <button
                        type="button"
                        onClick={() => void control(run.id, "resume")}
                        title="Resume workflow"
                        className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
                      >
                        <Play className="h-3.5 w-3.5" />
                      </button>
                    )}
                    {(run.status === "running" || run.status === "paused" || run.status === "pending") && (
                      <button
                        type="button"
                        onClick={() => void control(run.id, "cancel")}
                        title="Cancel workflow"
                        className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-destructive"
                      >
                        <Square className="h-3.5 w-3.5" />
                      </button>
                    )}
                  </div>
                </div>

                {nodes.length > 0 && (
                  <ul className="mt-2 space-y-1.5 border-t border-border/60 pt-2">
                    {nodes.map((node) => {
                      const gate = readGateInfo(node)
                      const deciding = decidingNode === `${run.id}:${node.id}`
                      return (
                        <li key={node.id} className="space-y-1 text-[11.5px]">
                          <div className="flex items-center gap-2">
                            {nodeIcon(node.status)}
                            <span className="min-w-0 flex-1 truncate">{node.name}</span>
                            <span className="font-mono text-[10px] uppercase text-muted-foreground">{node.action}</span>
                          </div>
                          {gate && (
                            <div className="ml-5 space-y-1.5 rounded-lg border border-warning/30 bg-warning/10 p-2 text-[11px]">
                              <div className="flex items-start gap-1.5 text-warning">
                                <ShieldAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                                <div className="min-w-0">
                                  <p className="font-medium">
                                    Gate paused{gate.subject ? `: ${gate.subject}` : ""}
                                  </p>
                                  {gate.detail && <p className="text-[10.5px] text-muted-foreground">{gate.detail}</p>}
                                  {gate.pending_plan && (
                                    <pre className="mt-1 max-h-20 overflow-y-auto whitespace-pre-wrap rounded bg-background/70 p-1.5 font-mono text-[10px] text-foreground/85">
                                      {gate.pending_plan}
                                    </pre>
                                  )}
                                </div>
                              </div>
                              <div className="flex items-center gap-1.5">
                                <button
                                  type="button"
                                  disabled={deciding}
                                  onClick={() => void decideGate(run.id, node.id, true)}
                                  className="inline-flex items-center gap-1 rounded bg-success px-2 py-1 text-[10.5px] font-medium text-primary-foreground hover:bg-success/90 disabled:opacity-50"
                                >
                                  <Check className="h-3 w-3" />
                                  Approve & Resume
                                </button>
                                <button
                                  type="button"
                                  disabled={deciding}
                                  onClick={() => void decideGate(run.id, node.id, false)}
                                  className="inline-flex items-center gap-1 rounded border border-destructive/40 px-2 py-1 text-[10.5px] font-medium text-destructive hover:bg-destructive/10 disabled:opacity-50"
                                >
                                  <X className="h-3 w-3" />
                                  Deny
                                </button>
                              </div>
                            </div>
                          )}
                        </li>
                      )
                    })}
                  </ul>
                )}

                {run.error && <p className="mt-1.5 text-[11px] text-destructive">{run.error}</p>}
              </div>
            )
          })
        )}
      </div>

      {swarm && (swarm.agents.length > 0 || swarm.mailbox.length > 0) && (
        <div className="space-y-2 border-t border-border pt-2.5">
          <p className="font-mono text-[10.5px] uppercase tracking-[0.14em] text-muted-foreground">
            Swarm Agents ({swarm.agents.length})
          </p>
          <ul className="space-y-1">
            {swarm.agents.map((agent) => (
              <li key={agent.id} className="rounded-lg border border-border bg-card/60 px-2.5 py-1.5 text-[11.5px]">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-medium">{agent.role}</span>
                  <span className="font-mono text-[10px] text-muted-foreground">{agent.status}</span>
                </div>
                <p className="truncate text-[11px] text-muted-foreground">{agent.goal}</p>
              </li>
            ))}
          </ul>
          {swarm.mailbox.length > 0 && (
            <>
              <p className="font-mono text-[10.5px] uppercase tracking-[0.14em] text-muted-foreground">
                Shared Mailbox ({swarm.mailbox.length})
              </p>
              <ul className="space-y-1">
                {swarm.mailbox.slice(-6).map((msg) => (
                  <li key={msg.id} className="rounded-lg bg-muted/50 px-2.5 py-1.5 text-[11px]">
                    <span className="font-mono text-[10px] text-primary">[{msg.sender_role}]</span>{" "}
                    <span className="text-foreground/90">{msg.content}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}
    </div>
  )
}
