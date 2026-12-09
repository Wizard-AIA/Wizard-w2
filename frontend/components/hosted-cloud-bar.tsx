"use client"

import { Cloud, KeyRound, Terminal, X } from "lucide-react"
import { useEffect, useState } from "react"

import { api, BYOK_REQUIRED_EVENT } from "@/lib/api"
import { useWorkspace } from "@/lib/workspace-context"

const PROVIDERS = [
  { id: "gemini", label: "Google Gemini", placeholder: "AIza..." },
  { id: "openai", label: "OpenAI", placeholder: "sk-..." },
  { id: "anthropic", label: "Anthropic", placeholder: "sk-ant-..." },
] as const

export function HostedCloudBar() {
  const { config, session, refreshSession } = useWorkspace()
  const [open, setOpen] = useState(false)
  const [provider, setProvider] = useState<string>("gemini")
  const [apiKey, setApiKey] = useState("")
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const onRequired = () => setOpen(true)
    window.addEventListener(BYOK_REQUIRED_EVENT, onRequired)
    return () => window.removeEventListener(BYOK_REQUIRED_EVENT, onRequired)
  }, [])

  if (!config?.hosted_mode) return null

  const byokProviders = session?.byok_providers ?? []
  const hasByok = byokProviders.length > 0
  const turnsLeft = session?.demo_turns_remaining ?? config.hosted_demo_max_turns ?? 5
  const customBlocked = Boolean(session?.has_custom_data) && !hasByok

  const saveKey = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!apiKey.trim()) return
    setSaving(true)
    setError(null)
    try {
      await api.setHostedLlmKey(provider, apiKey.trim())
      setApiKey("")
      setOpen(false)
      await refreshSession()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not save API key.")
    } finally {
      setSaving(false)
    }
  }

  const removeKey = async (target: string) => {
    setSaving(true)
    setError(null)
    try {
      await api.deleteHostedLlmKey(target)
      await refreshSession()
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Could not remove API key.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <div className="flex items-center gap-1.5">
        <button
          type="button"
          onClick={() => setOpen(true)}
          className="flex items-center gap-1.5 rounded-lg border border-border bg-card px-2.5 py-1 text-[11.5px] font-medium text-foreground shadow-xs transition-colors hover:border-brand/50"
          title="Manage your session BYOK API key or demo allowance"
        >
          {hasByok ? (
            <>
              <KeyRound className="h-3 w-3 text-success" />
              <span className="hidden sm:inline">BYOK ({byokProviders[0]})</span>
              <span className="sm:hidden">Key</span>
            </>
          ) : (
            <>
              <Cloud className="h-3 w-3 text-brand" />
              <span className="hidden sm:inline">
                {customBlocked ? "Add API key" : `Demo: ${turnsLeft} left`}
              </span>
              <span className="sm:hidden">{customBlocked ? "Key" : `${turnsLeft}`}</span>
            </>
          )}
        </button>

        <a
          href="https://wizardw2.vercel.app/download"
          target="_blank"
          rel="noopener noreferrer"
          className="hidden md:flex items-center gap-1.5 rounded-lg border border-border px-2.5 py-1 text-[11.5px] font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          title="Install Wizard locally for Ollama/LM Studio local and hybrid modes"
        >
          <Terminal className="h-3 w-3" />
          <span>Run locally</span>
        </a>
      </div>

      {open && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-background/70 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-label="Bring your own API key"
        >
          <div className="w-full max-w-md rounded-2xl border border-border bg-card p-5 shadow-xl">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="text-[15px] font-semibold tracking-[-0.015em]">Cloud Mode API Key (BYOK)</h2>
                <p className="mt-1 text-[12.5px] leading-relaxed text-muted-foreground">
                  Your key stays strictly in memory for this temporary browser session and is never stored to disk.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setOpen(false)}
                aria-label="Close dialog"
                className="flex h-7 w-7 items-center justify-center rounded-lg text-muted-foreground hover:bg-muted"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            {byokProviders.length > 0 && (
              <div className="mt-4 flex flex-wrap gap-1.5">
                {byokProviders.map((prov) => (
                  <span
                    key={prov}
                    className="inline-flex items-center gap-1.5 rounded-md border border-success/30 bg-success/10 px-2 py-1 text-[11.5px] font-medium text-success"
                  >
                    <span>{prov} active</span>
                    <button
                      type="button"
                      disabled={saving}
                      onClick={() => void removeKey(prov)}
                      className="text-muted-foreground hover:text-foreground"
                      aria-label={`Remove ${prov} key`}
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </span>
                ))}
              </div>
            )}

            <form onSubmit={saveKey} className="mt-4 space-y-3">
              <div>
                <label htmlFor="byok-provider" className="block text-[12px] font-medium text-muted-foreground">
                  Provider
                </label>
                <select
                  id="byok-provider"
                  value={provider}
                  onChange={(e) => setProvider(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-[13px]"
                >
                  {PROVIDERS.map((entry) => (
                    <option key={entry.id} value={entry.id}>
                      {entry.label}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label htmlFor="byok-key" className="block text-[12px] font-medium text-muted-foreground">
                  API Key
                </label>
                <input
                  id="byok-key"
                  type="password"
                  required
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder={PROVIDERS.find((p) => p.id === provider)?.placeholder ?? "API key"}
                  className="mt-1 w-full rounded-lg border border-border bg-background px-3 py-2 text-[13px]"
                />
              </div>

              {error && (
                <p role="alert" className="text-[12px] text-destructive">
                  {error}
                </p>
              )}

              <div className="flex items-center justify-between gap-2 pt-2">
                <a
                  href="https://wizardw2.vercel.app/download"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-[12px] text-muted-foreground underline hover:text-foreground"
                >
                  Prefer local models? Install Wizard
                </a>
                <button
                  type="submit"
                  disabled={saving || !apiKey.trim()}
                  className="rounded-lg bg-primary px-4 py-2 text-[13px] font-medium text-primary-foreground transition-opacity disabled:opacity-50"
                >
                  {saving ? "Saving…" : "Use key for session"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </>
  )
}
