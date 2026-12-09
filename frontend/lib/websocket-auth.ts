function encodeProtocolSecret(value: string): string {
  const bytes = new TextEncoder().encode(value)
  let binary = ""
  for (const byte of bytes) binary += String.fromCharCode(byte)
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "")
}

/** Browser WebSockets cannot set arbitrary headers; carry credentials in
 * subprotocol tokens, never in the URL. The server echoes only the stable chat
 * protocol, so it does not send the credentials back to the browser. */
export function websocketProtocols(apiKey: string | null, sessionToken: string | null = null): string[] {
  const chatProtocol = "wizard.chat.v1"
  const protocols: string[] = []
  if (apiKey) protocols.push(`wizard-api-key.${encodeProtocolSecret(apiKey)}`)
  if (sessionToken) protocols.push(`wizard-session-token.${encodeProtocolSecret(sessionToken)}`)
  protocols.push(chatProtocol)
  return protocols
}
