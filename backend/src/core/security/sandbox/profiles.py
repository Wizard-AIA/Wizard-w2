"""Platform artifacts generated from a policy.

Pure functions with no side effects, so what the sandbox will be told can be
asserted exactly in a test on any OS -- which is the only way the macOS profile
gets reviewed at all from a Windows- or Linux-developer machine.
"""

from __future__ import annotations

import os

from src.core.security.sandbox.policy import SandboxPolicy


def _sbpl_string(value: str) -> str:
    """Quotes a path for SBPL, which is a Scheme dialect."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _spellings(root: str) -> tuple[str, ...]:
    """A root as given and, where a symlink is involved, as the kernel sees it.

    SBPL matches the resolved path, and on macOS ``/tmp`` and ``/var`` are
    symlinks into ``/private``: a workspace under either would otherwise not be
    writable at all.
    """
    resolved = os.path.realpath(root)
    return (root,) if resolved == root or not os.path.exists(root) else (root, resolved)


def _ancestors(paths: list[str]) -> list[str]:
    """Every directory above the granted paths.

    Resolving a path stats each component on the way down, so an interpreter
    denied that cannot start. Naming the components keeps the metadata of
    everything else on the machine unreadable.
    """
    found: set[str] = set()
    for path in paths:
        parent = os.path.dirname(path)
        while parent and parent != os.path.dirname(parent):
            found.add(parent)
            parent = os.path.dirname(parent)
    # /etc and /var are symlinks into /private; following one stats it, and the
    # timezone is read through both.
    return sorted(found | {"/etc", "/var", "/private"})


def sbpl_profile(policy: SandboxPolicy) -> str:
    """A ``sandbox-exec`` profile denying everything the policy does not grant.

    Written deny-by-default. An allowlist that starts from ``(allow default)``
    and subtracts is the shape that quietly stops containing anything the day a
    new capability is added to the OS.

    Accepting on loopback is granted explicitly because the daemon protocol is a
    loopback socket; that is the one hole, and it is stated rather than implied.
    """
    lines = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow sysctl-read)",
        # One named service, for user and group lookups (`pwd`, `getpass`).
        # A blanket `mach-lookup` reaches securityd, so sandboxed code could ask
        # for keychain items, and every other service on the machine.
        '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))',
        "(allow signal (target self))",
        "(allow ipc-posix-shm)",
        # The root directory entry itself, not what is under it: dyld opens "/"
        # while loading, and without this every interpreter aborts with SIGABRT
        # before running a line.
        '(allow file-read* (literal "/"))',
    ]

    granted: list[str] = []
    for operations, roots in (
        ("file-read*", policy.readable),
        ("file-read* file-write*", policy.writable),
    ):
        for root in roots:
            for path in _spellings(root):
                matcher = "literal" if os.path.isfile(path) else "subpath"
                lines.append(f"(allow {operations} ({matcher} {_sbpl_string(path)}))")
                granted.append(path)

    metadata = " ".join(f"(literal {_sbpl_string(path)})" for path in _ancestors(granted))
    lines.append(f"(allow file-read-metadata {metadata})")

    # Special devices and system configuration needed by Python's
    # dyld/ctypes/locale runtime. macOS symlinks (/var -> /private/var,
    # /etc -> /private/etc) require both paths allowed in SBPL.
    #
    # No grant on /tmp or /var/folders: every temporary-file variable is
    # redirected into the workspace, and a shared temp directory is where other
    # sessions and other programs leave readable data.
    lines.append(
        '(allow file-read* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/dtracehelper"))'
    )
    lines.append('(allow file-write-data (literal "/dev/null") (literal "/dev/zero"))')
    lines.append(
        '(allow file-read* (subpath "/private/var/db/dyld") (subpath "/private/var/db/timezone") '
        '(literal "/private/etc/localtime") (literal "/etc/localtime"))'
    )

    if policy.network == "deny":
        lines.append("(deny network*)")
        lines.append('(allow network-bind (local ip "localhost:*"))')
        # `listen`/`accept`: the daemon is the server end of that socket and
        # never opens one of its own. No outbound, loopback included, or the
        # code could call Wizard's own API, a model server or a local proxy.
        lines.append('(allow network-inbound (local ip "localhost:*"))')
    else:
        lines.append("(allow network*)")

    return "\n".join(lines) + "\n"


__all__ = ["sbpl_profile"]
