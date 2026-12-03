import test from "node:test"
import assert from "node:assert/strict"
import { sandboxStatus } from "./sandbox-status.ts"

test("a container is named as one", () => {
  const status = sandboxStatus({ sandbox_available: true, sandbox_mechanism: "docker" })
  assert.deepEqual([status.label, status.ok], ["Container", true])
})

test("an enforced OS sandbox is not reported as degraded", () => {
  const status = sandboxStatus({ sandbox_available: true, sandbox_mechanism: "landlock+seccomp" })
  assert.deepEqual([status.label, status.ok], ["OS sandbox", true])
  assert.match(status.title, /landlock\+seccomp/)
})

test("an older server without a mechanism keeps the container label", () => {
  assert.equal(sandboxStatus({ sandbox_available: true }).label, "Container")
})

test("unconfined, refused and Windows partial confinement are all warnings", () => {
  for (const [mechanism, label] of [
    ["unconfined", "No sandbox"],
    ["refused", "Refused"],
    ["job-object+low-integrity", "Partial"],
  ]) {
    const status = sandboxStatus({ sandbox_available: false, sandbox_mechanism: mechanism })
    assert.deepEqual([status.label, status.ok], [label, false])
  }
})
