import assert from "node:assert/strict"
import test from "node:test"

import { createSseParseState, feedSseChunk } from "./workflow-sse.ts"

test("feedSseChunk parses sequence IDs and deduplicates replayed events", () => {
  const state = createSseParseState(2)

  // Stale replay seq=2 is skipped, seq=3 and snapshot pass through
  const chunk1 = [
    'id: 3\ndata: {"type":"workflow_snapshot","seq":3,"run":{"id":"wf-1","status":"running"}}\n\n',
    'id: 2\ndata: {"type":"workflow_node_started","seq":2,"node_id":"profile"}\n\n',
  ].join("")
  const events1 = feedSseChunk(state, chunk1)
  assert.equal(events1.length, 1)
  assert.equal(events1[0]?.type, "workflow_snapshot")
  assert.equal(state.lastSeq, 3)

  // Split chunk across frame boundary reconstructs cleanly
  const events2 = feedSseChunk(state, 'id: 4\ndata: {"type":"workflow_completed",')
  assert.equal(events2.length, 0)

  const events3 = feedSseChunk(state, '"run_id":"wf-1","status":"completed"}\n\n')
  assert.equal(events3.length, 1)
  assert.equal(events3[0]?.type, "workflow_completed")
  assert.equal(events3[0]?.seq, 4)
  assert.equal(state.lastSeq, 4)
})
