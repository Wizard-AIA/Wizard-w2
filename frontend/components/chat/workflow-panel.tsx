"use client"

import { CheckCircle2, CircleDot, GitBranch, Loader2, Pause, Play, RefreshCw, Square, XCircle } from "lucide-react"
import { useCallback, useEffect, useState } from "react"

import { api } from "@/lib/api"
import type { SwarmTreeResponse, WorkflowNodeSpec, WorkflowRun } from "@/lib/types"
import { cn } from "@/lib/utils"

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
  const [error, setError] = useState<string | null>(null)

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

  useEffect(() => {
    const hasActive = runs.some((r) => r.status === "running" || r.status === "pending")
    if (!hasActive) return
    const timer = setInterval(() => void refresh(), 2500)
    return () => clearInterval(timer)
  }, [runs, refresh])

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
          onClick={() => void refresh()}
          aria-label="Refresh workflows"
          className="flex h-8 w-8 items-center justify-center rounded-lg border border-border text-muted-foreground hover:bg-muted"
        >
          <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
        </button>
      </form>

      {error && <p className="rounded-md bg-destructive/10 px-2.5 py-1.5 text-[11.5px] text-destructive">{error}</p>}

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
                  <ul className="mt-2 space-y-1 border-t border-border/60 pt-2">
                    {nodes.map((node) => (
                      <li key={node.id} className="flex items-center gap-2 text-[11.5px]">
                        {nodeIcon(node.status)}
                        <span className="min-w-0 flex-1 truncate">{node.name}</span>
                        <span className="font-mono text-[10px] uppercase text-muted-foreground">{node.action}</span>
                      </li>
                    ))}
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
