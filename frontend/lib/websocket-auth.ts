/** Browser WebSockets cannot set arbitrary headers; carry the API key in a
 * subprotocol token, never in the URL. The server echoes only the stable chat
 * protocol, so it does not send the credential back to the browser. */
export function websocketProtocols(apiKey: string | null): string[] {
  const chatProtocol = "wizard.chat.v1"
  if (!apiKey) return [chatProtocol]
  const bytes = new TextEncoder().encode(apiKey)
  let binary = ""
  for (const byte of bytes) binary += String.fromCharCode(byte)
  const encoded = btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "")
  return [`wizard-api-key.${encoded}`, chatProtocol]
}
