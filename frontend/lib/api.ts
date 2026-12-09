/**
 * Backend client.
 *
 * The session id is carried in the `X-Session-Id` header on every call and
 * persisted to localStorage, so a page reload rejoins the same server-side
 * session (and therefore the same loaded dataset and sandbox).
 */

import type { components } from "./api-types.generated"
import type {
  ConnectionSummary,
  ConnectionTarget,
  ConnectorKind,
  DataMode,
  DataModeInfo,
  DatasetSummary,
  DocumentSummary,
  ModelDownloadState,
  ModelDownloadsResponse,
  ModelListResponse,
  PermissionProfile,
  PermissionRuling,
  PendingSkill,
  PermissionsInfo,
  ProvidersResponse,
  SandboxSelfTest,
  ServerConfig,
  SessionExportResponse,
  SessionInfo,
  SessionListResponse,
  SkillCandidate,
  SkillDetail,
  SkillDraft,
  SkillInstallPreview,
  SkillListResponse,
  SkillUpdateResult,
  SQLQueryRequest,
  SQLQueryResponse,
  SwarmTreeResponse,
  UsageTotals,
  WorkflowGateDecisionRequest,
  WorkflowRun,
  WorkspaceFileEntry,
} from "./types"
import { createSessionRecovery, isReplayable, isSessionGone } from "./session-recovery"
import { consumeSseStream, type WorkflowStreamEvent } from "./workflow-sse"

type ApiSchemas = components["schemas"]
export type { ApiSchemas, WorkflowStreamEvent }

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "") || "http://localhost:8000"

const SESSION_STORAGE_KEY = "wizard.session-id"
const SESSION_TOKEN_STORAGE_KEY = "wizard.session-token"
const API_KEY_STORAGE_KEY = "wizard.api-key"

/** Fired after the model picks or the data mode change, so other panels re-read them. */
export const SETTINGS_CHANGED = "wizard:settings-changed"
/** Fired when a hosted Cloud Mode turn requires a visitor BYOK API key. */
export const BYOK_REQUIRED_EVENT = "wizard:byok-required"

async function announcingChange<T>(change: Promise<T>): Promise<T> {
  const result = await change
  if (typeof window !== "undefined") window.dispatchEvent(new Event(SETTINGS_CHANGED))
  return result
}

export function getStoredApiKey(): string | null {
  if (typeof window !== "undefined") {
    const stored = window.localStorage.getItem(API_KEY_STORAGE_KEY)
    if (stored) return stored
  }
  return process.env.NEXT_PUBLIC_API_KEY || null
}

export function storeApiKey(key: string): void {
  if (typeof window === "undefined") return
  if (key) window.localStorage.setItem(API_KEY_STORAGE_KEY, key)
  else window.localStorage.removeItem(API_KEY_STORAGE_KEY)
}

export function getStoredSessionId(): string | null {
  if (typeof window === "undefined") return null
  return window.localStorage.getItem(SESSION_STORAGE_KEY)
}

export function getStoredSessionToken(): string | null {
  if (typeof window === "undefined") return null
  return window.localStorage.getItem(SESSION_TOKEN_STORAGE_KEY)
}

export function storeSessionToken(token: string): void {
  if (typeof window === "undefined") return
  if (token) window.localStorage.setItem(SESSION_TOKEN_STORAGE_KEY, token)
  else window.localStorage.removeItem(SESSION_TOKEN_STORAGE_KEY)
}

type SessionIdListener = (id: string | null) => void
const sessionIdListeners = new Set<SessionIdListener>()

/**
 * Calls `listener` whenever the stored session id changes, whoever changed it.
 * The chat socket is bound to one session when it connects, and every REST call
 * uses whatever is stored, so the socket has to hear about a change or the two
 * end up in different sessions. Returns the unsubscribe.
 *
 * Another tab writes the same key, and this tab's REST calls pick that id up on their next
 * request, so a write from another tab is a change here too (the `storage` event, which the
 * browser only sends to the tabs that did not make the write).
 */
export function onSessionIdChange(listener: SessionIdListener): () => void {
  sessionIdListeners.add(listener)
  const fromOtherTab = (event: StorageEvent) => {
    // `key` is null when the whole storage was cleared.
    if (event.key !== null && event.key !== SESSION_STORAGE_KEY) return
    if (event.oldValue === event.newValue && event.key !== null) return
    listener(getStoredSessionId())
  }
  if (typeof window !== "undefined") window.addEventListener("storage", fromOtherTab)
  return () => {
    sessionIdListeners.delete(listener)
    if (typeof window !== "undefined") window.removeEventListener("storage", fromOtherTab)
  }
}

function notifySessionIdChange(previous: string | null, next: string | null): void {
  if (previous === next) return
  for (const listener of sessionIdListeners) listener(next)
}

export function storeSessionId(id: string): void {
  if (typeof window === "undefined") return
  const previous = window.localStorage.getItem(SESSION_STORAGE_KEY)
  window.localStorage.setItem(SESSION_STORAGE_KEY, id)
  notifySessionIdChange(previous, id)
}

export function clearStoredSessionId(): void {
  if (typeof window === "undefined") return
  const previous = window.localStorage.getItem(SESSION_STORAGE_KEY)
  window.localStorage.removeItem(SESSION_STORAGE_KEY)
  window.localStorage.removeItem(SESSION_TOKEN_STORAGE_KEY)
  notifySessionIdChange(previous, null)
}

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code?: string,
  ) {
    super(message)
    this.name = "ApiError"
  }
}

/** Normalises FastAPI's several error shapes into a readable sentence. */
async function extractError(response: Response): Promise<{ message: string; code?: string }> {
  try {
    const body = await response.json()
    const detail = body?.detail
    if (typeof detail === "string") return { message: detail }
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      return { message: detail.message ?? JSON.stringify(detail), code: detail.code }
    }
    if (Array.isArray(detail)) {
      return {
        message: detail
          .map((item) =>
            typeof item === "string" ? item : (item?.msg ?? JSON.stringify(item)),
          )
          .join("; "),
      }
    }
    return { message: body?.message ?? JSON.stringify(body) }
  } catch {
    return { message: response.statusText || "Unknown error" }
  }
}

/**
 * Replaces a session id the backend no longer knows (it restarted). Mints with
 * a header-less POST, which the backend answers with a new session, and stores
 * the id. See session-recovery.ts for why this is single-flight.
 */
const recoverSession = createSessionRecovery(
  {
    get: getStoredSessionId,
    set: storeSessionId,
    clear: clearStoredSessionId,
  },
  async () => {
    const headers = new Headers()
    const apiKey = getStoredApiKey()
    if (apiKey) headers.set("X-API-Key", apiKey)
    const response = await fetch(`${API_BASE_URL}/api/session`, { method: "POST", headers })
    if (!response.ok) {
      const error = await extractError(response)
      throw new ApiError(error.message, response.status, error.code)
    }
    const token = response.headers.get("X-Session-Token")
    if (token) storeSessionToken(token)
    return ((await response.json()) as SessionInfo).session_id
  },
)

export async function requestRaw(path: string, init: RequestInit = {}, replayed = false): Promise<Response> {
  const headers = new Headers(init.headers)
  const sessionId = getStoredSessionId()
  if (sessionId) headers.set("X-Session-Id", sessionId)
  const sessionToken = getStoredSessionToken()
  if (sessionToken) headers.set("X-Session-Token", sessionToken)
  const apiKey = getStoredApiKey()
  if (apiKey) headers.set("X-API-Key", apiKey)
  if (init.body && !(init.body instanceof FormData)) {
    headers.set("Content-Type", "application/json")
  }

  const response = await fetch(`${API_BASE_URL}${path}`, { ...init, headers })

  // The server may mint a session on any request; adopt whatever it returns.
  const returned = response.headers.get("X-Session-Id")
  if (returned) storeSessionId(returned)
  const returnedToken = response.headers.get("X-Session-Token")
  if (returnedToken) storeSessionToken(returnedToken)

  if (!response.ok) {
    const error = await extractError(response)
    if (sessionId && isSessionGone(response.status, error)) {
      if (!replayed && isReplayable(init.method)) {
        let recovered = false
        try {
          await recoverSession(sessionId)
          recovered = true
        } catch {
          // fall through and report the original error
        }
        if (recovered) return requestRaw(path, init, true)
      }
      if (getStoredSessionId() === sessionId) clearStoredSessionId()
    }
    throw new ApiError(error.message, response.status, error.code)
  }
  return response
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await requestRaw(path, init)
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export const api = {
  config: () => request<ServerConfig>("/api/config"),

  updateConfig: (payload: import("./types").UpdateConfigPayload) =>
    request<ServerConfig>("/api/config", {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),

  session: () => request<SessionInfo>("/api/session"),

  createSession: () => request<SessionInfo>("/api/session", { method: "POST" }),

  deleteSession: () => request<{ message: string }>("/api/session", { method: "DELETE" }),

  resetNamespace: () => request<SessionInfo>("/api/session/reset", { method: "POST" }),

  setHostedLlmKey: (provider: string, apiKey: string) =>
    announcingChange(
      request<SessionInfo>("/api/session/llm-keys", {
        method: "PUT",
        body: JSON.stringify({ provider, api_key: apiKey }),
      }),
    ),

  deleteHostedLlmKey: (provider: string) =>
    announcingChange(
      request<SessionInfo>(`/api/session/llm-keys/${encodeURIComponent(provider)}`, {
        method: "DELETE",
      }),
    ),

  preloadDemo: () =>
    announcingChange(request<SessionInfo>("/api/session/preload-demo", { method: "POST" })),

  models: (refresh = false, provider?: string) => {
    const query = new URLSearchParams()
    if (refresh) query.set("refresh", "true")
    if (provider) query.set("provider", provider)
    const suffix = query.toString()
    return request<ModelListResponse>(`/api/models${suffix ? `?${suffix}` : ""}`)
  },

  selectModels: (selection: Record<string, string | number | null>) =>
    announcingChange(
      request<SessionInfo>("/api/models", {
        method: "POST",
        body: JSON.stringify(selection),
      }),
    ),

  /**
   * What this session will and will not send anywhere.
   *
   * Switching the mode can clear a role's provider assignment — one the new mode
   * forbids — so callers must re-read the session afterwards rather than assume
   * their local copy is still accurate.
   */
  dataMode: () => request<DataModeInfo>("/api/data-mode"),

  setDataMode: (body: { mode?: DataMode; schema_only?: boolean }) =>
    announcingChange(request<DataModeInfo>("/api/data-mode", { method: "POST", body: JSON.stringify(body) })),

  /** Override the session default for one source; delete to follow it again. */
  setDatasetPolicy: (dataset: string, schemaOnly: boolean) =>
    request<DataModeInfo>(`/api/data-mode/dataset/${encodeURIComponent(dataset)}`, {
      method: "PUT",
      body: JSON.stringify({ schema_only: schemaOnly }),
    }),

  clearDatasetPolicy: (dataset: string) =>
    request<DataModeInfo>(`/api/data-mode/dataset/${encodeURIComponent(dataset)}`, {
      method: "DELETE",
    }),

  /**
   * How much this session asks before acting.
   *
   * A separate axis from the data mode: that one decides what is possible at
   * all, this one decides what is asked about among what already is.
   */
  permissions: () => request<PermissionsInfo>("/api/permissions"),

  setPermissions: (body: { profile?: PermissionProfile; categories?: Record<string, PermissionRuling> }) =>
    request<PermissionsInfo>("/api/permissions", { method: "POST", body: JSON.stringify(body) }),

  providers: () => request<ProvidersResponse>("/api/providers"),

  /** The key is written to local disk by the backend and never read back. */
  setProviderKey: (provider: string, apiKey: string) =>
    request<{ status: string; provider: string; key_hint: string }>(
      `/api/providers/${encodeURIComponent(provider)}/credentials`,
      { method: "PUT", body: JSON.stringify({ api_key: apiKey }) },
    ),

  deleteProviderKey: (provider: string) =>
    request<{ status: string; provider: string }>(
      `/api/providers/${encodeURIComponent(provider)}/credentials`,
      { method: "DELETE" },
    ),

  usage: () => request<UsageTotals>("/api/usage"),

  /**
   * Installing a model without leaving the app.
   *
   * Downloads are polled rather than streamed: a pull runs for minutes and
   * survives a reload, so a socket held open for the duration would be the
   * fragile choice.
   */
  modelDownloads: (provider?: string) =>
    request<ModelDownloadsResponse>(
      `/api/models/downloads${provider ? `?provider=${encodeURIComponent(provider)}` : ""}`,
    ),

  downloadModel: (model: string, provider?: string) =>
    request<ModelDownloadState>("/api/models/download", {
      method: "POST",
      body: JSON.stringify({ model, provider: provider ?? null }),
    }),

  cancelModelDownload: (model: string, provider?: string) =>
    request<{ status: string }>("/api/models/download/cancel", {
      method: "POST",
      body: JSON.stringify({ model, provider: provider ?? null }),
    }),

  deleteModel: (model: string, provider?: string) => {
    const query = new URLSearchParams({ model })
    if (provider) query.set("provider", provider)
    return request<{ status: string; model: string }>(
      `/api/models/installed?${query.toString()}`,
      { method: "DELETE" },
    )
  },

  upload: (file: File, clean = false) => {
    const form = new FormData()
    form.append("file", file)
    return request<{
      message: string
      dataset: SessionInfo["datasets"][number]
      cleaning_result: string
      warnings: string[]
      session_id: string
    }>(`/api/datasets?clean=${clean}`, { method: "POST", body: form })
  },

  datasets: () => request<SessionInfo>("/api/datasets"),

  /**
   * Attaches a reference document — a data dictionary, a rules page, a set of
   * metric definitions. These are not data: the agent retrieves from them
   * during a run rather than having them pasted into every prompt.
   */
  uploadDocument: (file: File) => {
    const form = new FormData()
    form.append("file", file)
    return request<{
      message: string
      document: DocumentSummary
      session_id: string
      warnings?: string[]
    }>("/api/documents", { method: "POST", body: form })
  },

  deleteDocument: (name: string) =>
    request<{ message: string }>(`/api/documents/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),

  activateDataset: (name: string) =>
    request<SessionInfo>(`/api/datasets/${encodeURIComponent(name)}/activate`, {
      method: "POST",
    }),

  deleteDataset: (name: string) =>
    request<{ message: string }>(`/api/datasets/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),

  /**
   * Connections are ingest sources parallel to file upload — a table imported
   * from one lands in `datasets` exactly as an uploaded CSV does. Listing is
   * network-free: it reports what is configured and which drivers are present,
   * and probes nothing, because it renders on every page load.
   */
  connections: () =>
    request<{ connections: ConnectionSummary[]; kinds: ConnectorKind[] }>(
      "/api/connections",
    ),

  createConnection: (body: {
    name: string
    kind: string
    options: Record<string, string>
    secret?: string
  }) =>
    request<ConnectionSummary>("/api/connections", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /**
   * Edits in place rather than delete-and-recreate: recreating would drop the
   * stored secret, every table imported from it, the per-source data policy and
   * the write-back opt-in. Omitting `secret` leaves the stored one alone.
   */
  updateConnection: (
    id: string,
    body: { name: string; kind: string; options: Record<string, string>; secret?: string },
  ) =>
    request<ConnectionSummary>(`/api/connections/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),

  deleteConnection: (id: string) =>
    request<{ message: string }>(`/api/connections/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),

  testConnection: (id: string) =>
    request<{ ok: boolean; detail: string }>(
      `/api/connections/${encodeURIComponent(id)}/test`,
      { method: "POST" },
    ),

  /**
   * A POST because it opens a connection to the source. As a GET it slipped past
   * the rate limiter, which only covers mutating methods — and the reason that
   * limiter covers connections at all is that the cost lands on someone else's
   * database.
   */
  connectionSchema: (id: string) =>
    request<{ targets: ConnectionTarget[] }>(
      `/api/connections/${encodeURIComponent(id)}/schema`,
      { method: "POST" },
    ),

  importFromConnection: (id: string, target: string, makeActive = true) =>
    request<{
      message: string
      dataset: DatasetSummary
      truncated: boolean
      session_id: string
    }>(`/api/connections/${encodeURIComponent(id)}/import`, {
      method: "POST",
      body: JSON.stringify({ target, make_active: makeActive }),
    }),

  /**
   * Writes a session table back to the source. Separate from `setWriteBack`:
   * that one says this connection *may* be written to at all, this one is a
   * write. Every session is still asked the first time.
   */
  writeToConnection: (id: string, dataset: string, target: string) =>
    request<{ ok: boolean; detail: string }>(
      `/api/connections/${encodeURIComponent(id)}/write`,
      { method: "POST", body: JSON.stringify({ dataset, target }) },
    ),

  /**
   * Enabling requires the connection's own name typed back. Write-back is the
   * one decision here whose consequences land outside this machine.
   */
  setWriteBack: (id: string, enable: boolean, confirm: string) =>
    request<ConnectionSummary>(
      `/api/connections/${encodeURIComponent(id)}/write-back`,
      { method: "POST", body: JSON.stringify({ enable, confirm }) },
    ),

  preview: (params: {
    page?: number
    perPage?: number
    sortBy?: string | null
    sortOrder?: "asc" | "desc"
    dataset?: string | null
  }) => {
    const query = new URLSearchParams()
    query.set("page", String(params.page ?? 1))
    query.set("per_page", String(params.perPage ?? 50))
    if (params.sortBy) query.set("sort_by", params.sortBy)
    if (params.sortOrder) query.set("sort_order", params.sortOrder)
    if (params.dataset) query.set("dataset", params.dataset)
    return request<{
      page: number
      per_page: number
      total_rows: number
      total_pages: number
      columns: string[]
      data: Record<string, unknown>[]
    }>(`/api/data/preview?${query.toString()}`)
  },

  workspaceFiles: () => request<{ files: WorkspaceFileEntry[] }>("/api/workspace/files"),

  deleteWorkspaceFile: (path: string) =>
    request<{ message: string }>(`/api/workspace/file/${path}`, { method: "DELETE" }),

  variables: () =>
    request<{ variables: Record<string, unknown>; sandbox_available: boolean }>(
      "/api/sandbox/variables",
    ),

  interrupt: () => request<{ status: string }>("/api/sandbox/interrupt", { method: "POST" }),

  /** Spawns a probe that tries to escape. Seconds, not milliseconds — it starts a process. */
  sandboxSelfTest: () => request<SandboxSelfTest>("/api/sandbox/selftest"),

  report: (hours = 24) => request<{ report: string; interaction_count: number }>(`/api/report?hours=${hours}`),

  // ------------------------------------------------------------------ //
  // Skills
  // ------------------------------------------------------------------ //
  skills: () => request<SkillListResponse>("/api/skills"),

  skill: (name: string) => request<SkillDetail>(`/api/skills/${encodeURIComponent(name)}`),

  createSkill: (body: {
    name: string
    description: string
    body: string
    tags?: string[]
    /** Null when this is a hand-written skill or an analysis with nothing
     *  recorded — the backend settles a candidate only when given one. */
    candidate_id?: number | null
  }) => request<SkillDetail>("/api/skills", { method: "POST", body: JSON.stringify(body) }),

  updateSkill: (name: string, body: { description: string; body: string; tags?: string[] }) =>
    request<SkillDetail>(`/api/skills/${encodeURIComponent(name)}`, {
      method: "PUT",
      body: JSON.stringify({ name, ...body }),
    }),

  deleteSkill: (name: string) =>
    request<{ message: string }>(`/api/skills/${encodeURIComponent(name)}`, { method: "DELETE" }),

  /**
   * Re-scans the skill directories. The point of skills being plain files is
   * that a text editor is a valid way to change one, and the backend caches —
   * without this the answer to "I edited the file" would be "restart".
   */
  reloadSkills: () => request<{ message: string; count: number }>("/api/skills/reload", { method: "POST" }),

  skillCandidates: () =>
    request<{ candidates: SkillCandidate[]; threshold: number }>("/api/skills/candidates"),

  /**
   * A draft built from the plan and code that actually ran, so promotion is a
   * confirmation rather than a writing task.
   */
  skillDraft: (id: number) => request<SkillDraft>(`/api/skills/candidates/${id}/draft`),

  /**
   * The other way into promotion: a draft for an analysis the user picked,
   * rather than one that recurred enough for the agent to offer. No threshold —
   * the answer is on screen and they want it saved.
   */
  skillDraftFor: (instruction: string) =>
    request<SkillDraft>("/api/skills/draft", {
      method: "POST",
      body: JSON.stringify({ instruction }),
    }),

  dismissSkillCandidate: (id: number) =>
    request<{ message: string }>(`/api/skills/candidates/${id}/dismiss`, { method: "POST" }),

  // ------------------------------------------------------------------ //
  // Installing from GitHub
  // ------------------------------------------------------------------ //
  /**
   * Fetches a repository or gist, pins it to a commit, and stages it.
   *
   * Installs nothing. What comes back is what the review panel renders: the full
   * body of each skill and the exact commit it came from. Gated by the `network`
   * permission category, so a `deny` ruling returns 403 with its reason.
   */
  previewSkillInstall: (url: string) =>
    request<SkillInstallPreview>("/api/skills/install/preview", {
      method: "POST",
      body: JSON.stringify({ url }),
    }),

  pendingSkills: () => request<{ pending: PendingSkill[]; root: string }>("/api/skills/pending"),

  approvePendingSkill: (id: string) =>
    request<SkillDetail>(`/api/skills/pending/${encodeURIComponent(id)}/approve`, { method: "POST" }),

  discardPendingSkill: (id: string) =>
    request<{ message: string }>(`/api/skills/pending/${encodeURIComponent(id)}`, { method: "DELETE" }),

  /**
   * Re-resolves the pinned ref and reports what changed.
   *
   * `apply` defaults to false: pin-don't-track means an installed skill changes
   * only when someone says so, and applying by default would make the diff a
   * courtesy rather than a step.
   */
  updateSkillFromSource: (name: string, apply = false) =>
    request<SkillUpdateResult>(`/api/skills/${encodeURIComponent(name)}/update`, {
      method: "POST",
      body: JSON.stringify({ apply }),
    }),

  /** Saves or clears the GitHub token. Never read back — only whether one exists. */
  setGitHubToken: (token: string) =>
    request<{ message: string; token_saved: boolean }>("/api/skills/token", {
      method: "POST",
      body: JSON.stringify({ token }),
    }),

  // ------------------------------------------------------------------ //
  // Durable Sessions
  // ------------------------------------------------------------------ //
  listSessions: (limit = 50) =>
    request<SessionListResponse>(`/api/sessions?limit=${encodeURIComponent(String(limit))}`),

  resumeSession: (sessionId: string) =>
    request<ApiSchemas["SessionResponse"]>(`/api/sessions/${encodeURIComponent(sessionId)}/resume`, {
      method: "POST",
    }),

  exportSession: (sessionId: string) =>
    request<SessionExportResponse>(`/api/sessions/${encodeURIComponent(sessionId)}/export`),

  // ------------------------------------------------------------------ //
  // Autonomous Workflows, Sub-Agent Swarm & Read-Only SQL
  // ------------------------------------------------------------------ //
  listWorkflows: () => request<{ runs: WorkflowRun[] }>("/api/workflows"),

  createWorkflow: (body: { name?: string; goal: string; require_approval?: boolean; background?: boolean }) =>
    request<WorkflowRun>("/api/workflows", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  getWorkflow: (runId: string) => request<WorkflowRun>(`/api/workflows/${encodeURIComponent(runId)}`),

  pauseWorkflow: (runId: string) =>
    request<WorkflowRun>(`/api/workflows/${encodeURIComponent(runId)}/pause`, { method: "POST" }),

  resumeWorkflow: (runId: string, background = true) =>
    request<WorkflowRun>(`/api/workflows/${encodeURIComponent(runId)}/resume?background=${background}`, {
      method: "POST",
    }),

  cancelWorkflow: (runId: string) =>
    request<WorkflowRun>(`/api/workflows/${encodeURIComponent(runId)}/cancel`, { method: "POST" }),

  decideWorkflowGate: (
    runId: string,
    nodeId: string,
    body: WorkflowGateDecisionRequest,
  ) =>
    request<WorkflowRun>(
      `/api/workflows/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}/decide`,
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),

  /**
   * Streams durable workflow updates via authenticated fetch-SSE (`X-Session-Id` / `X-API-Key`
   * + `Last-Event-ID` sequence cursor replay), returning the last seen sequence id.
   */
  streamWorkflowEvents: async (
    runId: string,
    options: {
      afterSeq?: number
      onEvent: (event: WorkflowStreamEvent) => void
      signal?: AbortSignal
    },
  ): Promise<number> => {
    const afterSeq = Math.max(0, options.afterSeq ?? 0)
    const headers: Record<string, string> = { Accept: "text/event-stream" }
    if (afterSeq > 0) headers["Last-Event-ID"] = String(afterSeq)
    const response = await requestRaw(
      `/api/workflows/${encodeURIComponent(runId)}/events?after_seq=${afterSeq}`,
      { headers, signal: options.signal },
    )
    if (!response.body) return afterSeq
    return consumeSseStream(response.body, options.onEvent, afterSeq)
  },

  swarmTree: () => request<SwarmTreeResponse>("/api/workflows/swarm/tree"),

  runSql: (body: Omit<SQLQueryRequest, "limit"> & { limit?: number }) =>
    request<SQLQueryResponse>("/api/workflows/sql", {
      method: "POST",
      body: JSON.stringify({ limit: 50, ...body }),
    }),
}

/** Absolute URL for a file in the current session's workspace. */
export function workspaceFileUrl(path: string, bustCache = false): string {
  const encodedPath = path
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/")
  const suffix = bustCache ? `?t=${Date.now()}` : ""
  const session = getStoredSessionId()
  const token = getStoredSessionToken()
  const sessionParam = session ? `${bustCache ? "&" : "?"}session=${encodeURIComponent(session)}` : ""
  const tokenParam = token ? `${session || bustCache ? "&" : "?"}token=${encodeURIComponent(token)}` : ""
  return `${API_BASE_URL}/api/workspace/file/${encodedPath}${suffix}${sessionParam}${tokenParam}`
}

/**
 * Absolute URL to re-export one finished turn as a script or notebook.
 *
 * A plain `<a href download>` can't set the `X-Session-Id` header, so the
 * session travels as a query param -- same pattern as `workspaceFileUrl` and
 * `websocketUrl`.
 */
export function exportUrl(messageId: number, format: "script" | "notebook"): string {
  const session = getStoredSessionId()
  const token = getStoredSessionToken()
  const sessionParam = session ? `&session=${encodeURIComponent(session)}` : ""
  const tokenParam = token ? `&token=${encodeURIComponent(token)}` : ""
  return `${API_BASE_URL}/api/export/${messageId}?format=${format}${sessionParam}${tokenParam}`
}

export function websocketUrl(): string {
  const base = API_BASE_URL.replace(/^http/, "ws")
  const session = getStoredSessionId()
  return `${base}/ws/chat${session ? `?session=${encodeURIComponent(session)}` : ""}`
}
