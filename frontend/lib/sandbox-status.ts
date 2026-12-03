export interface SandboxStatus {
  label: string
  ok: boolean
  title: string
}

/** What to say about how generated code is confined, from `/api/config`. */
export function sandboxStatus(config: {
  sandbox_available: boolean
  sandbox_mechanism?: string
}): SandboxStatus {
  const mechanism = config.sandbox_mechanism ?? "unconfined"
  if (config.sandbox_available) {
    if (mechanism === "docker" || mechanism === "unconfined") {
      return { label: "Container", ok: true, title: "Generated code runs in a per-session Docker container." }
    }
    return { label: "OS sandbox", ok: true, title: `Generated code is confined by ${mechanism}.` }
  }
  if (mechanism === "refused") {
    return {
      label: "Refused",
      ok: false,
      title: "HOST_SANDBOX=require cannot be enforced on this machine, so code will not run. Start Docker.",
    }
  }
  if (mechanism.startsWith("job-object")) {
    return {
      label: "Partial",
      ok: false,
      title: "Windows blocks writes outside the workspace, but not reads or network access.",
    }
  }
  return {
    label: "No sandbox",
    ok: false,
    title: "Generated code is not isolated from this machine. Start Docker to confine it.",
  }
}
