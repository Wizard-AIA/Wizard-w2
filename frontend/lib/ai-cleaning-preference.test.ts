import assert from "node:assert/strict"
import test from "node:test"

import {
  AI_CLEANING_PREFERENCE_KEY,
  loadAiCleaningPreference,
  readAiCleaningPreference,
  saveAiCleaningPreference,
  shouldCleanDataset,
  writeAiCleaningPreference,
} from "./ai-cleaning-preference.ts"

function createStorage(initial?: string) {
  const values = new Map<string, string>()
  if (initial !== undefined) values.set(AI_CLEANING_PREFERENCE_KEY, initial)
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
  }
}

test("AI cleaning preference defaults off and restores an enabled choice", () => {
  assert.equal(readAiCleaningPreference(null), false)
  assert.equal(readAiCleaningPreference(createStorage()), false)
  assert.equal(readAiCleaningPreference(createStorage("true")), true)
  assert.equal(readAiCleaningPreference(createStorage("invalid")), false)
})

test("dataset cleaning is opt-in by default and enabled by either explicit request or saved choice", () => {
  assert.equal(shouldCleanDataset(false, false), false)
  assert.equal(shouldCleanDataset(true, false), true)
  assert.equal(shouldCleanDataset(false, true), true)
  assert.equal(shouldCleanDataset(true, true), true)
})

test("AI cleaning preference writes both enabled and disabled choices", () => {
  const storage = createStorage()
  writeAiCleaningPreference(storage, true)
  assert.equal(readAiCleaningPreference(storage), true)

  writeAiCleaningPreference(storage, false)
  assert.equal(readAiCleaningPreference(storage), false)
})

test("AI cleaning preference tolerates unavailable storage", () => {
  const storage = {
    getItem: () => { throw new Error("blocked") },
    setItem: () => { throw new Error("blocked") },
  }
  assert.equal(readAiCleaningPreference(storage), false)
  assert.doesNotThrow(() => writeAiCleaningPreference(storage, true))
})

test("browser preference wrappers tolerate a missing window", () => {
  assert.equal(loadAiCleaningPreference(), false)
  assert.doesNotThrow(() => saveAiCleaningPreference(true))
})
