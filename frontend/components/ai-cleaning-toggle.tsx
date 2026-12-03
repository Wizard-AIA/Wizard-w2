"use client"

import { Sparkles } from "lucide-react"
import { useId } from "react"

interface AiCleaningToggleProps {
  checked: boolean
  onCheckedChange: (checked: boolean) => void
  compact?: boolean
}

export function AiCleaningToggle({ checked, onCheckedChange, compact = false }: AiCleaningToggleProps) {
  const descriptionId = useId()

  return (
    <label className="flex cursor-pointer items-start gap-2.5 rounded-lg border border-border/70 bg-card/60 px-3 py-2.5">
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onCheckedChange(event.target.checked)}
        className="mt-0.5 h-3.5 w-3.5 shrink-0 accent-[var(--brand)]"
        aria-describedby={compact ? undefined : descriptionId}
      />
      <span className="min-w-0">
        <span className="flex items-center gap-1.5 text-[11.5px] font-medium text-foreground">
          <Sparkles className="h-3 w-3 shrink-0 text-brand" />
          Also clean with AI
        </span>
        {!compact && (
          <span id={descriptionId} className="mt-0.5 block text-[10.5px] leading-snug text-muted-foreground">
            Adds a slower AI cleaning pass that calls your configured model.
          </span>
        )}
      </span>
    </label>
  )
}
