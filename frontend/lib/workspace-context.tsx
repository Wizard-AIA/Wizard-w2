"use client"

import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react"

import { api, clearStoredSessionId } from "@/lib/api"
import {
  AI_CLEANING_PREFERENCE_KEY,
  loadAiCleaningPreference,
  saveAiCleaningPreference,
  shouldCleanDataset,
} from "@/lib/ai-cleaning-preference"
import type {
  Artifact,
  DatasetSummary,
  ServerConfig,
  SessionInfo,
  UpdateConfigPayload,
} from "@/lib/types"
import { useChatStream } from "@/lib/use-chat-stream"
import { useSound } from "@/lib/use-sound"

export type ArtifactTab = "chart" | "data" | "files" | "workflows"

interface WorkspaceContextValue {
  session: SessionInfo | null
  datasets: DatasetSummary[]
  activeDataset: string | null
  activeSummary: DatasetSummary | null
  config: ServerConfig | null
  uploading: boolean
  uploadError: string | null
  /** What the last upload did differently from what was asked, in the server's words. */
  uploadWarnings: string[]
  sessionError: string | null
  aiCleaningEnabled: boolean
  setAiCleaningEnabled: (enabled: boolean) => void

  // Artifacts and chart panel
  panelOpen: boolean
  setPanelOpen: (open: boolean) => void
  panelTab: ArtifactTab
  setPanelTab: (tab: ArtifactTab) => void
  chartVersion: number
  chartImage: string | null

  // Actions
  uploadDataset: (file: File, clean?: boolean) => Promise<void>
  activateDataset: (name: string) => Promise<void>
  deleteDataset: (name: string) => Promise<void>
  refreshSession: () => Promise<void>
  refreshConfig: () => Promise<void>
  updateConfig: (payload: UpdateConfigPayload) => Promise<ServerConfig>
  newChat: () => Promise<void>

  // Persistent chat stream
  chat: ReturnType<typeof useChatStream>
}

const WorkspaceContext = createContext<WorkspaceContextValue | null>(null)

export function WorkspaceProvider({ children }: { children: React.ReactNode }) {
  const [session, setSession] = useState<SessionInfo | null>(null)
  const [datasets, setDatasets] = useState<DatasetSummary[]>([])
  const [activeDataset, setActiveDataset] = useState<string | null>(null)
  const [config, setConfig] = useState<ServerConfig | null>(null)
  const [uploading, setUploading] = useState(false)
  const [uploadError, setUploadError] = useState<string | null>(null)
  const [uploadWarnings, setUploadWarnings] = useState<string[]>([])
  const [sessionError, setSessionError] = useState<string | null>(null)
  const [aiCleaningEnabled, setAiCleaningEnabledState] = useState(false)

  const [panelOpen, setPanelOpen] = useState(false)
  const [panelTab, setPanelTab] = useState<ArtifactTab>("chart")
  const [chartVersion, setChartVersion] = useState(0)
  const [chartImage, setChartImage] = useState<string | null>(null)

  const { playSound } = useSound()

  useEffect(() => {
    setAiCleaningEnabledState(loadAiCleaningPreference())
    const handleStorage = (event: StorageEvent) => {
      if (event.key === AI_CLEANING_PREFERENCE_KEY || event.key === null) {
        setAiCleaningEnabledState(loadAiCleaningPreference())
      }
    }
    window.addEventListener("storage", handleStorage)
    return () => window.removeEventListener("storage", handleStorage)
  }, [])

  const setAiCleaningEnabled = useCallback((enabled: boolean) => {
    setAiCleaningEnabledState(enabled)
    saveAiCleaningPreference(enabled)
  }, [])

  const onArtifact = useCallback((artifact: Artifact) => {
    if (artifact.kind === "plot_html") {
      setChartImage(null)
      setChartVersion((value) => value + 1)
      setPanelTab("chart")
      setPanelOpen(true)
    } else if (artifact.kind === "plot_png" && artifact.data) {
      setChartImage(`data:image/png;base64,${artifact.data}`)
      setChartVersion((value) => value + 1)
      setPanelTab("chart")
      setPanelOpen(true)
    }
  }, [])

  // The chat stream runs at the top level — it is NEVER unmounted when switching tabs!
  const chat = useChatStream({ onArtifact })

  const refreshSession = useCallback(async () => {
    try {
      const sess = await api.session()
      setSession(sess)
      setDatasets(sess.datasets || [])
      setActiveDataset(sess.active_dataset || null)
      setSessionError(null)
    } catch (caught) {
      setSessionError(caught instanceof Error ? caught.message : "Could not refresh session data.")
    }
  }, [])

  const refreshConfig = useCallback(async () => {
    try {
      const cfg = await api.config()
      setConfig(cfg)
    } catch {
      setConfig(null)
    }
  }, [])

  const updateConfig = useCallback(async (payload: UpdateConfigPayload): Promise<ServerConfig> => {
    const updated = await api.updateConfig(payload)
    setConfig(updated)
    return updated
  }, [])

  const uploadDataset = useCallback(
    async (file: File, clean = false) => {
      setUploading(true)
      setUploadError(null)
      setUploadWarnings([])
      try {
        const uploaded = await api.upload(file, shouldCleanDataset(clean, aiCleaningEnabled))
        setUploadWarnings(uploaded.warnings ?? [])
        await refreshSession()
        setPanelTab("data")
        setPanelOpen(true)
        playSound("click")
      } catch (exception) {
        const message = exception instanceof Error ? exception.message : "Upload failed."
        setUploadError(message)
        throw exception
      } finally {
        setUploading(false)
      }
    },
    [aiCleaningEnabled, playSound, refreshSession],
  )

  const activateDataset = useCallback(
    async (name: string) => {
      await api.activateDataset(name)
      await refreshSession()
      playSound("click")
    },
    [playSound, refreshSession],
  )

  const deleteDataset = useCallback(
    async (name: string) => {
      await api.deleteDataset(name)
      await refreshSession()
      playSound("click")
    },
    [playSound, refreshSession],
  )

  const newChat = useCallback(async () => {
    playSound("click")
    chat.clear()
    setUploadWarnings([])
    setChartVersion(0)
    setChartImage(null)
    setPanelOpen(false)
    try {
      await api.deleteSession()
    } catch {
      // already gone
    }
    clearStoredSessionId()
    await refreshSession()
  }, [chat, playSound, refreshSession])

  useEffect(() => {
    void refreshConfig()
    void refreshSession()
  }, [refreshConfig, refreshSession])

  const activeSummary = useMemo(
    () => datasets.find((dataset) => dataset.name === activeDataset) ?? null,
    [datasets, activeDataset],
  )

  const value = useMemo<WorkspaceContextValue>(
    () => ({
      session,
      datasets,
      activeDataset,
      activeSummary,
      config,
      uploading,
      uploadError,
      uploadWarnings,
      sessionError,
      aiCleaningEnabled,
      setAiCleaningEnabled,
      panelOpen,
      setPanelOpen,
      panelTab,
      setPanelTab,
      chartVersion,
      chartImage,
      uploadDataset,
      activateDataset,
      deleteDataset,
      refreshSession,
      refreshConfig,
      updateConfig,
      newChat,
      chat,
    }),
    [
      session,
      datasets,
      activeDataset,
      activeSummary,
      config,
      uploading,
      uploadError,
      uploadWarnings,
      sessionError,
      aiCleaningEnabled,
      setAiCleaningEnabled,
      panelOpen,
      panelTab,
      chartVersion,
      chartImage,
      uploadDataset,
      activateDataset,
      deleteDataset,
      refreshSession,
      refreshConfig,
      updateConfig,
      newChat,
      chat,
    ],
  )

  return <WorkspaceContext.Provider value={value}>{children}</WorkspaceContext.Provider>
}

export function useWorkspace(): WorkspaceContextValue {
  const context = useContext(WorkspaceContext)
  if (!context) {
    throw new Error("useWorkspace must be used within a WorkspaceProvider")
  }
  return context
}
