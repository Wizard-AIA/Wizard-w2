"""What this machine can actually enforce, and why not where it cannot.

The milestone's requirement is verifiable containment rather than documented
containment, and the first half of that is refusing to claim anything that was
not applied. Every answer here carries a reason, so `/settings` can say "not
enforced, because ..." instead of rendering a silent gap.

Cheap and never raises: this is consulted on a page load and at every spawn.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from functools import lru_cache


#: The features a policy can ask for, in the order the UI shows them.
FEATURES = ("filesystem", "network", "memory", "processes")


@dataclass(frozen=True)
class Feature:
    key: str
    supported: bool
    detail: str

    def to_dict(self) -> dict:
        return {"key": self.key, "supported": self.supported, "detail": self.detail}


@dataclass(frozen=True)
class SandboxCapability:
    platform: str
    mechanism: str
    features: tuple[Feature, ...]

    @property
    def any_supported(self) -> bool:
        return any(feature.supported for feature in self.features)

    def missing(self, required: tuple[str, ...]) -> tuple[Feature, ...]:
        """The features among ``required`` this host cannot enforce."""
        known = {feature.key: feature for feature in self.features}
        found = (known.get(key) or Feature(key, False, "not reported") for key in required)
        return tuple(feature for feature in found if not feature.supported)

    def to_dict(self) -> dict:
        return {
            "platform": self.platform,
            "mechanism": self.mechanism,
            "features": [feature.to_dict() for feature in self.features],
        }


#: Run under the probe profile. Exit 0 means the kernel refused both a write the
#: profile does not grant and an outbound connection; 3 and 4 name what got
#: through. Port 1 has no listener, so an unblocked attempt is merely refused.
_CONTAINMENT_PROBE = """
import os, socket, sys
try:
    open(sys.argv[1], "x").close()
except PermissionError:
    pass
else:
    os.unlink(sys.argv[1])
    sys.exit(3)
try:
    socket.create_connection(("127.0.0.1", 1), 2).close()
except PermissionError:
    sys.exit(0)
except OSError:
    pass
sys.exit(4)
"""

#: What each probe exit code means, for the reason shown to the user.
_PROBE_FAILURES = {
    3: "sandbox-exec ran but did not block a write outside the profile",
    4: "sandbox-exec ran but did not block an outbound connection",
}


def _probe_sandbox_exec() -> tuple[bool, str]:
    """Runs a real profile and checks that it blocks something.

    Probed rather than inferred from the OS version. `sandbox-exec` has carried
    a deprecation warning since 10.14 and is still present and functional well
    past it, so a version check would refuse a mechanism that works; and the
    documented replacement, App Sandbox entitlements, needs a signed application
    bundle, which a `git clone` does not have. Asking the binary is the only
    answer that stays true.

    The profile grants the roots a real session gets and nothing writable. A
    narrower stand-in once aborted every interpreter installed outside ``/usr``,
    which read as "this OS cannot sandbox" and silently turned containment off.
    """
    binary = shutil.which("sandbox-exec") or "/usr/bin/sandbox-exec"
    if not os.path.exists(binary):
        return False, "sandbox-exec is not present on this system"
    from src.core.security.sandbox.policy import SandboxPolicy, _interpreter_roots
    from src.core.security.sandbox.profiles import sbpl_profile

    profile = sbpl_profile(SandboxPolicy(writable=(), readable=_interpreter_roots()))
    target = os.path.join(tempfile.gettempdir(), f"wizard-sandbox-probe-{uuid.uuid4().hex}")
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
            [binary, "-p", profile, sys.executable, "-c", _CONTAINMENT_PROBE, target],
            # Not this process's directory: the profile may not grant it, and
            # Python fails at startup when it cannot resolve its own cwd.
            cwd="/usr",
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"sandbox-exec could not be run ({exc})"
    if result.returncode in _PROBE_FAILURES:
        return False, _PROBE_FAILURES[result.returncode]
    if result.returncode != 0:
        lines = (result.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        detail = lines[-1] if lines else f"exit code {result.returncode}"
        return False, f"sandbox-exec cannot run this interpreter under the profile ({detail})"
    return True, "sandbox-exec blocks writes outside the profile and outbound connections"


def _probe_rlimit_as() -> tuple[bool, str]:
    """Whether this host actually lets a process lower its own ``RLIMIT_AS``.

    Probed rather than assumed, the same reasoning as :func:`_probe_sandbox_exec`:
    observed on GitHub's ``macos-latest`` runners, ``setrlimit(RLIMIT_AS, ...)``
    is refused outright (a ``ValueError`` from the binding itself, before the
    kernel is even asked) for reasons unrelated to the ceiling requested --
    `child._apply_memory_limit` already reports this honestly per session, but
    :func:`detect` had been claiming the mechanism works unconditionally. Run
    in a throwaway subprocess so a refusal -- or, in principle, a ceiling that
    actually took -- never touches this process's own limits.
    """
    probe = (
        "import resource\n"
        "soft, hard = resource.getrlimit(resource.RLIMIT_AS)\n"
        "ceiling = (1 << 30) if hard in (resource.RLIM_INFINITY, -1) else min(1 << 30, hard)\n"
        "resource.setrlimit(resource.RLIMIT_AS, (ceiling, hard))\n"
    )
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell, no user input
            [sys.executable, "-c", probe],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"RLIMIT_AS could not be probed ({exc})"
    if result.returncode != 0:
        stderr = (result.stderr or b"").decode("utf-8", "replace").strip()
        detail = stderr.splitlines()[-1] if stderr else f"exit code {result.returncode}"
        if sys.platform == "darwin" and "current limit exceeds maximum limit" in detail:
            return False, "RLIMIT_AS virtual memory limiting is not supported on macOS Darwin"
        return False, f"RLIMIT_AS was refused on this host ({detail})"
    return True, "RLIMIT_AS"


def _linux_capability() -> SandboxCapability:
    from src.core.security.sandbox.child import landlock_abi

    abi = landlock_abi()
    filesystem = (
        Feature("filesystem", True, f"Landlock ABI {abi}")
        if abi > 0
        else Feature("filesystem", False, "this kernel has no Landlock (5.13+ required)")
    )
    return SandboxCapability(
        platform="linux",
        mechanism="landlock+seccomp",
        features=(
            filesystem,
            Feature("network", True, "seccomp refuses AF_INET and AF_INET6 sockets"),
            Feature("memory", True, "RLIMIT_AS"),
            Feature("processes", True, "RLIMIT_NPROC"),
        ),
    )


def _macos_capability() -> SandboxCapability:
    supported, detail = _probe_sandbox_exec()
    memory_supported, memory_detail = _probe_rlimit_as()
    return SandboxCapability(
        platform="darwin",
        mechanism="sandbox-exec",
        features=(
            Feature("filesystem", supported, detail),
            Feature("network", supported, detail if not supported else "the profile denies every outbound connection"),
            Feature("memory", memory_supported, memory_detail),
            Feature("processes", True, "RLIMIT_NPROC"),
        ),
    )


def _windows_capability() -> SandboxCapability:
    return SandboxCapability(
        platform="win32",
        mechanism="job-object+low-integrity",
        features=(
            Feature("filesystem", True, "a low integrity level token blocks writes outside the workspace"),
            Feature(
                "network",
                False,
                "not enforced on Windows: blocking outbound traffic needs WFP, which requires "
                "administrator, or an AppContainer, which would require re-ACLing this Python "
                "installation for the container identity",
            ),
            Feature("memory", True, "job object ProcessMemoryLimit"),
            Feature("processes", True, "job object ActiveProcessLimit"),
        ),
    )


@lru_cache(maxsize=1)
def detect() -> SandboxCapability:
    """What this OS offers. Measured once; the kernel does not change under us."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_capability()
        if sys.platform == "darwin":
            return _macos_capability()
        if sys.platform == "win32":
            return _windows_capability()
    except Exception as exc:  # noqa: BLE001 - a diagnostics path must not fail
        return SandboxCapability(
            platform=sys.platform,
            mechanism="none",
            features=tuple(Feature(name, False, f"detection failed ({exc})") for name in FEATURES),
        )
    return SandboxCapability(
        platform=sys.platform,
        mechanism="none",
        features=tuple(Feature(name, False, f"no sandbox is implemented for {sys.platform}") for name in FEATURES),
    )


__all__ = ["FEATURES", "Feature", "SandboxCapability", "detect"]
