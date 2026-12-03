import assert from "node:assert/strict"
import { test } from "node:test"

import { websocketProtocols } from "./websocket-auth.ts"

test("WebSocket credentials use an encoded subprotocol and are absent from the URL", () => {
  const protocols = websocketProtocols("secret/key+value")
  assert.equal(protocols[0], "wizard-api-key.c2VjcmV0L2tleSt2YWx1ZQ")
  assert.equal(protocols[1], "wizard.chat.v1")
  assert.equal(protocols[0].includes("?"), false)
})

test("the chat subprotocol is offered when API key auth is not configured", () => {
  assert.deepEqual(websocketProtocols(null), ["wizard.chat.v1"])
})
