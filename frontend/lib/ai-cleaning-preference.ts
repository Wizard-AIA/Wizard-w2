export const AI_CLEANING_PREFERENCE_KEY = "wizard.ai-cleaning-enabled"

type PreferenceStorage = Pick<Storage, "getItem" | "setItem">

export function shouldCleanDataset(explicitClean: boolean, preferenceEnabled: boolean): boolean {
  return explicitClean || preferenceEnabled
}

export function readAiCleaningPreference(storage: PreferenceStorage | null): boolean {
  if (!storage) return false

  try {
    return storage.getItem(AI_CLEANING_PREFERENCE_KEY) === "true"
  } catch {
    return false
  }
}

export function writeAiCleaningPreference(storage: PreferenceStorage | null, enabled: boolean): void {
  if (!storage) return

  try {
    storage.setItem(AI_CLEANING_PREFERENCE_KEY, String(enabled))
  } catch {
    // Storage can be unavailable in private browsing or when the user blocks it.
  }
}

export function loadAiCleaningPreference(): boolean {
  try {
    return readAiCleaningPreference(window.localStorage)
  } catch {
    return false
  }
}

export function saveAiCleaningPreference(enabled: boolean): void {
  try {
    writeAiCleaningPreference(window.localStorage, enabled)
  } catch {
    // The UI state still works for this tab when persistent storage is unavailable.
  }
}
