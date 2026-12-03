"""What actually confines generated code, in one place for every status surface."""

from __future__ import annotations

from dataclasses import dataclass

from src.config import settings
from src.core.security.sandbox.capability import detect


@dataclass(frozen=True)
class Confinement:
    #: Generated code cannot read or write outside its workspace, and cannot
    #: reach the network unless the configuration allows it.
    enforced: bool
    #: ``docker``, ``landlock+seccomp``, ``sandbox-exec``, the Windows
    #: mechanism, ``unconfined``, or ``refused`` (``require`` with nothing to
    #: enforce it, so no code runs).
    mechanism: str
    detail: str


def confinement(backend: str) -> Confinement:
    """The confinement code gets on ``backend`` under the current settings.

    Windows reports its mechanism but is never ``enforced``: it blocks writes
    outside the workspace and leaves reads alone.
    """
    if backend == "docker":
        from src.core.tools.runtime import docker_problem

        problem = docker_problem()
        if problem:
            return Confinement(False, "refused", f"{problem}, so code will not run")
        return Confinement(True, "docker", "a per-session Docker container")
    if backend != "host":
        return Confinement(False, "unconfined", "code runs inside the API process")
    from src.core.tools.host_runtime import host_runtime_pool

    if error := host_runtime_pool.last_start_error:
        return Confinement(False, "refused", f"the last code sandbox could not start ({error}), so code did not run")
    if settings.HOST_SANDBOX == "off":
        return Confinement(False, "unconfined", "a plain host subprocess (HOST_SANDBOX=off)")

    capability = detect()
    required = ["filesystem"]
    if settings.HOST_SANDBOX_NETWORK == "deny":
        required.append("network")
    missing = capability.missing(tuple(required))
    reasons = "; ".join(f"{feature.key}: {feature.detail}" for feature in missing)

    if capability.platform == "win32":
        detail = "writes outside the workspace are blocked, reads are not"
        return Confinement(False, capability.mechanism, f"{detail}; {reasons}" if reasons else detail)
    if missing:
        # `require` demands the same boundaries before it spawns anything.
        mechanism = "refused" if settings.HOST_SANDBOX == "require" else "unconfined"
        return Confinement(False, mechanism, reasons)

    network = "network blocked" if settings.HOST_SANDBOX_NETWORK == "deny" else "network allowed"
    return Confinement(True, capability.mechanism, f"files confined to the workspace, {network}")


__all__ = ["Confinement", "confinement"]
