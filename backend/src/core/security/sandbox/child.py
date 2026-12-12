"""Restrictions the sandboxed child applies to itself.

Loaded **by file path** from the generated bootstrap, so it must import nothing
from ``src`` -- stdlib and ctypes only. That is also why all three platforms live
in one module rather than a package: the child gets no import machinery beyond
``spec_from_file_location``.

Enforcement happens in two phases, because the daemon binds a loopback TCP
listener and a filter that denies ``socket()`` cannot be installed before it:

* :func:`apply_policy` runs **before** the daemon starts -- filesystem, memory,
  and no-new-privs.
* :func:`seal_network` runs **after** ``listen()``. ``accept()`` on an
  already-bound descriptor makes no ``socket()`` call, so the connection the
  parent needs survives a filter that refuses to create new ones.

Nothing here raises. A restriction that cannot be applied is reported as
unenforced and the caller decides what that means -- refusing under ``require``
is a policy decision, and policy does not belong in the mechanism.
"""

from __future__ import annotations

import ctypes
import logging
import os
import stat
import sys


# --------------------------------------------------------------------------- #
# Linux: Landlock (filesystem) and seccomp-bpf (network)
# --------------------------------------------------------------------------- #
PR_SET_NO_NEW_PRIVS = 38
PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2

# Syscall numbers are per-architecture. Only the two the analysis stack actually
# runs on are listed; anything else reports Landlock as unavailable rather than
# issuing a syscall number that means something different there.
LANDLOCK_SYSCALLS = {
    "x86_64": (444, 445, 446),
    "aarch64": (444, 445, 446),
    "arm64": (444, 445, 446),
}

LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
LANDLOCK_RULE_PATH_BENEATH = 1

# Access bits, ABI 1 unless noted. The read set and the write set are separated
# so a readable root can be granted without also granting modification.
_A = {
    "execute": 1 << 0,
    "write_file": 1 << 1,
    "read_file": 1 << 2,
    "read_dir": 1 << 3,
    "remove_dir": 1 << 4,
    "remove_file": 1 << 5,
    "make_char": 1 << 6,
    "make_dir": 1 << 7,
    "make_reg": 1 << 8,
    "make_sock": 1 << 9,
    "make_fifo": 1 << 10,
    "make_block": 1 << 11,
    "make_sym": 1 << 12,
    "refer": 1 << 13,  # ABI 2
    "truncate": 1 << 14,  # ABI 3
    "ioctl_dev": 1 << 15,  # ABI 5
}

#: Highest access bit each ABI version understands. Passing a bit the running
#: kernel does not know makes `landlock_create_ruleset` fail outright, so the
#: handled set is masked down to what this kernel admits to supporting.
LANDLOCK_ABI_MASK = {
    1: 0x1FFF,
    2: 0x3FFF,
    3: 0x7FFF,
    4: 0x7FFF,
    5: 0xFFFF,
}

READ_ACCESS = _A["execute"] | _A["read_file"] | _A["read_dir"]
WRITE_ACCESS = (
    READ_ACCESS
    | _A["write_file"]
    | _A["remove_dir"]
    | _A["remove_file"]
    | _A["make_dir"]
    | _A["make_reg"]
    | _A["make_sock"]
    | _A["make_fifo"]
    | _A["make_sym"]
    | _A["refer"]
    | _A["truncate"]
)


class _LandlockRulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64), ("handled_access_net", ctypes.c_uint64)]


class _LandlockPathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


class _SockFilter(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint16),
        ("jt", ctypes.c_uint8),
        ("jf", ctypes.c_uint8),
        ("k", ctypes.c_uint32),
    ]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_SockFilter))]


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def landlock_abi() -> int:
    """The Landlock ABI this kernel supports, or 0 when it has none."""
    if not sys.platform.startswith("linux"):
        return 0
    numbers = LANDLOCK_SYSCALLS.get(os.uname().machine)
    if numbers is None:
        return 0
    try:
        version = _libc().syscall(numbers[0], None, 0, LANDLOCK_CREATE_RULESET_VERSION)
    except OSError:
        return 0
    return version if version > 0 else 0


def _apply_landlock(policy: dict) -> tuple[bool, str]:
    abi = landlock_abi()
    if abi <= 0:
        return False, "this kernel has no Landlock (5.13+ required)"

    libc = _libc()
    create, add_rule, restrict = LANDLOCK_SYSCALLS[os.uname().machine]
    mask = LANDLOCK_ABI_MASK.get(abi, LANDLOCK_ABI_MASK[5])

    attr = _LandlockRulesetAttr(handled_access_fs=WRITE_ACCESS & mask, handled_access_net=0)
    ruleset = libc.syscall(create, ctypes.byref(attr), ctypes.sizeof(attr), 0)
    if ruleset < 0:
        return False, f"landlock_create_ruleset failed (errno {ctypes.get_errno()})"

    try:
        for access, roots in (
            (READ_ACCESS & mask, policy.get("readable") or ()),
            (WRITE_ACCESS & mask, policy.get("writable") or ()),
        ):
            for root in roots:
                try:
                    fd = os.open(root, os.O_PATH | os.O_CLOEXEC)  # type: ignore[attr-defined]
                except OSError:
                    # A root that is not there is not a failure: the readable
                    # set is a superset covering several layouts on purpose.
                    continue
                try:
                    st = os.fstat(fd)
                    if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
                        continue
                    rule = _LandlockPathBeneathAttr(allowed_access=access, parent_fd=fd)
                    if libc.syscall(add_rule, ruleset, LANDLOCK_RULE_PATH_BENEATH, ctypes.byref(rule), 0) < 0:
                        errno = ctypes.get_errno()
                        if errno == 22:  # EINVAL: Landlock PATH_BENEATH unsupported file type
                            continue
                        return False, f"landlock_add_rule failed for {root} (errno {errno})"
                finally:
                    os.close(fd)

        if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            return False, "PR_SET_NO_NEW_PRIVS was refused"
        if libc.syscall(restrict, ruleset, 0) < 0:
            return False, f"landlock_restrict_self failed (errno {ctypes.get_errno()})"
    finally:
        os.close(ruleset)

    return True, f"Landlock ABI {abi}"


#: AUDIT_ARCH values; the filter must refuse to run on anything it was not
#: written for, or the syscall numbers below would mean something else.
SECCOMP_AUDIT_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7, "arm64": 0xC00000B7}
SECCOMP_SOCKET_NR = {"x86_64": 41, "aarch64": 198, "arm64": 198}

#: ``io_uring_setup``, ``io_uring_enter`` and ``io_uring_register`` share these
#: numbers on both architectures. io_uring is refused outright because its
#: IORING_OP_SOCKET / IORING_OP_CONNECT operations open and connect internet
#: sockets *inside the kernel*, without ever making the ``socket()`` syscall a
#: seccomp filter can see -- with the ring allowed, the socket rule below is
#: decoration. Nothing in the analysis stack uses io_uring.
SECCOMP_IO_URING_NRS = (425, 426, 427)

#: On x86_64, syscall numbers with this bit set select the x32 ABI. They report
#: the same AUDIT_ARCH as ordinary 64-bit calls, so the arch check does not stop
#: them, and ``socket()`` arrives as ``41 | X32_SYSCALL_BIT`` -- not equal to 41.
#: Any kernel built with x32 support would otherwise let that through.
X32_SYSCALL_BIT = 0x40000000

#: Address families refused by ``socket()``. AF_UNIX stays: it is local IPC.
SECCOMP_DENIED_FAMILIES = (2, 10, 17, 16)  # AF_INET, AF_INET6, AF_PACKET, AF_NETLINK

_BPF_LD_W_ABS = 0x20
_BPF_JEQ_K = 0x15
_BPF_JGE_K = 0x35
_BPF_RET_K = 0x06
SECCOMP_RET_KILL_THREAD = 0x00000000
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_ERRNO = 0x00050000
_ENOSYS = 38
_EAFNOSUPPORT = 97

#: Offsets into ``struct seccomp_data``: nr, arch, then args[0] after the
#: 8-byte instruction pointer. Only little-endian targets are listed above, so
#: the low 32 bits of args[0] -- the ``int domain`` -- sit at offset 16.
_SECCOMP_DATA_NR, _SECCOMP_DATA_ARCH, _SECCOMP_DATA_ARG0 = 0, 4, 16


def _assemble(program: list[tuple]) -> list[tuple[int, int, int, int]]:
    """Resolves named jump targets into the relative offsets BPF expects.

    Each entry is ``(label, code, jt, jf, k)``. ``jt``/``jf`` are a label name
    or ``None`` for "fall through". Hand-counted offsets are how this filter
    once shipped with an off-by-one, so nothing below counts by hand.
    """
    where = {entry[0]: index for index, entry in enumerate(program) if entry[0]}
    assembled = []
    for index, (_label, code, jt, jf, k) in enumerate(program):
        offsets = []
        for target in (jt, jf):
            if target is None:
                offsets.append(0)
                continue
            offset = where[target] - (index + 1)
            if not 0 <= offset <= 255:
                raise ValueError(f"jump to {target!r} from {index} is out of range")
            offsets.append(offset)
        assembled.append((code, offsets[0], offsets[1], k))
    return assembled


def seccomp_network_program(machine: str) -> list[tuple[int, int, int, int]] | None:
    """The network filter for ``machine`` as ``(code, jt, jf, k)`` tuples.

    Pure data so it can be checked without installing it: the tests run it
    through a small BPF interpreter. Returns ``None`` for an architecture this
    filter was not written for.
    """
    arch = SECCOMP_AUDIT_ARCH.get(machine)
    socket_nr = SECCOMP_SOCKET_NR.get(machine)
    if arch is None or socket_nr is None:
        return None

    program: list[tuple] = [
        (None, _BPF_LD_W_ABS, None, None, _SECCOMP_DATA_ARCH),
        (None, _BPF_JEQ_K, "load_nr", "kill", arch),
        ("kill", _BPF_RET_K, None, None, SECCOMP_RET_KILL_THREAD),
        ("load_nr", _BPF_LD_W_ABS, None, None, _SECCOMP_DATA_NR),
    ]
    if machine == "x86_64":
        program.append((None, _BPF_JGE_K, "enosys", None, X32_SYSCALL_BIT))
    program.extend((None, _BPF_JEQ_K, "enosys", None, nr) for nr in SECCOMP_IO_URING_NRS)
    program.append((None, _BPF_JEQ_K, None, "allow", socket_nr))
    program.append((None, _BPF_LD_W_ABS, None, None, _SECCOMP_DATA_ARG0))
    *head, last = SECCOMP_DENIED_FAMILIES
    program.extend((None, _BPF_JEQ_K, "eafnosupport", None, family) for family in head)
    program.append((None, _BPF_JEQ_K, "eafnosupport", "allow", last))
    program.extend(
        [
            ("eafnosupport", _BPF_RET_K, None, None, SECCOMP_RET_ERRNO | _EAFNOSUPPORT),
            ("enosys", _BPF_RET_K, None, None, SECCOMP_RET_ERRNO | _ENOSYS),
            ("allow", _BPF_RET_K, None, None, SECCOMP_RET_ALLOW),
        ]
    )
    return _assemble(program)


def _seccomp_deny_inet() -> tuple[bool, str]:
    """Refuses internet sockets, keeping AF_UNIX.

    A BPF filter cannot dereference a pointer, but ``socket()``'s domain is a
    scalar argument, so this is one of the few network policies seccomp can
    express exactly. The two side doors around that rule -- io_uring, which
    creates sockets without the syscall, and the x32 ABI, which renumbers it --
    are closed as well. Everything else is allowed through, because this is a
    network boundary and not an attempt at a syscall allowlist.
    """
    if not sys.platform.startswith("linux"):
        return False, "seccomp is Linux-only"

    machine = os.uname().machine
    program = seccomp_network_program(machine)
    if program is None:
        return False, f"no seccomp filter for {machine}"

    buffer = (_SockFilter * len(program))(*(_SockFilter(*instruction) for instruction in program))
    fprog = _SockFprog(len=len(program), filter=buffer)

    libc = _libc()
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        return False, "PR_SET_NO_NEW_PRIVS was refused"
    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0) != 0:
        return False, f"PR_SET_SECCOMP was refused (errno {ctypes.get_errno()})"
    return True, "seccomp denies AF_INET/AF_INET6 sockets and io_uring"


# --------------------------------------------------------------------------- #
# Windows: lower this process's own integrity level
# --------------------------------------------------------------------------- #
TOKEN_ADJUST_DEFAULT = 0x0080
TOKEN_QUERY = 0x0008
TokenIntegrityLevel = 25
SE_GROUP_INTEGRITY = 0x00000020
LOW_INTEGRITY_SID = "S-1-16-4096"


def _lower_integrity() -> tuple[bool, str]:
    """Drops this process to Low integrity.

    Done by the child to itself rather than by the parent at spawn. Windows
    permits a process to *lower* its own integrity level (raising is refused),
    and the alternative -- a duplicated token handed to ``CreateProcessAsUserW``
    -- would mean replacing ``subprocess.Popen`` with a hand-rolled process
    object reimplementing ``poll``, ``wait``, ``terminate`` and the stdout pipe.
    That is a large amount of surface to own for the same end state.

    Reads keep working: the default mandatory policy is no-write-**up**, so the
    interpreter and site-packages stay readable. Writes outside the workspace,
    which is labelled Low by the parent, are refused by the kernel.
    """
    if sys.platform != "win32":
        return False, "not applicable"

    try:
        import ctypes.wintypes as wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]

        class SidAndAttributes(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        class TokenMandatoryLabel(ctypes.Structure):
            _fields_ = [("Label", SidAndAttributes)]

        # GetCurrentProcess returns the pseudo-handle -1, which as an unsigned
        # 64-bit value overflows the 32-bit int ctypes would otherwise guess
        # for an unannotated argument -- every call taking a HANDLE needs its
        # argtypes/restype declared explicitly, or marshalling silently breaks
        # on 64-bit Windows.
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
        advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetLengthSid.argtypes = [ctypes.c_void_p]
        advapi32.GetLengthSid.restype = wintypes.DWORD
        advapi32.SetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        advapi32.SetTokenInformation.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        sid = ctypes.c_void_p()
        if not advapi32.ConvertStringSidToSidW(LOW_INTEGRITY_SID, ctypes.byref(sid)):
            return False, f"could not build the Low integrity SID (error {ctypes.get_last_error()})"

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), TOKEN_ADJUST_DEFAULT | TOKEN_QUERY, ctypes.byref(token)
        ):
            return False, f"could not open this process's token (error {ctypes.get_last_error()})"

        try:
            label = TokenMandatoryLabel()
            label.Label.Sid = sid
            label.Label.Attributes = SE_GROUP_INTEGRITY
            size = ctypes.sizeof(label) + advapi32.GetLengthSid(sid)
            if not advapi32.SetTokenInformation(token, TokenIntegrityLevel, ctypes.byref(label), size):
                return False, f"SetTokenInformation was refused (error {ctypes.get_last_error()})"
        finally:
            kernel32.CloseHandle(token)
    except (OSError, AttributeError, ValueError, ctypes.ArgumentError) as exc:
        return False, f"integrity level could not be lowered ({exc})"

    return True, "running at Low integrity"


# --------------------------------------------------------------------------- #
# POSIX resource limits
# --------------------------------------------------------------------------- #
def _apply_memory_limit(mem_bytes: int) -> tuple[bool, str]:
    if mem_bytes <= 0:
        return False, "no ceiling configured"
    try:
        import resource
    except ImportError:
        # Windows bounds the child through a job object, applied by the parent
        # before the child exists -- there is nothing to do here.
        return False, "enforced by the parent's job object"
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        ceiling = mem_bytes if hard in (resource.RLIM_INFINITY, -1) else min(mem_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (ceiling, hard))
    except (ValueError, OSError) as exc:
        return False, f"RLIMIT_AS was refused ({exc})"
    return True, f"RLIMIT_AS {mem_bytes} bytes"


def _apply_process_limit(max_processes: int, detail: str = "") -> tuple[bool, str]:
    if max_processes <= 0:
        return False, detail or "no ceiling configured"
    try:
        import resource
    except ImportError:
        return False, "enforced by the parent's job object"
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
        ceiling = max_processes if hard in (resource.RLIM_INFINITY, -1) else min(max_processes, hard)
        resource.setrlimit(resource.RLIMIT_NPROC, (ceiling, hard))
    except (ValueError, OSError, AttributeError) as exc:
        return False, f"RLIMIT_NPROC was refused ({exc})"
    suffix = f" ({detail})" if detail else ""
    applied = f"RLIMIT_NPROC ceiling {ceiling}"
    if ceiling < max_processes:
        applied += f" (requested {max_processes}, clamped to the hard limit)"
    if suffix:
        applied += suffix
    return True, applied


# --------------------------------------------------------------------------- #
# The two phases
# --------------------------------------------------------------------------- #
def _feature(enforced: bool, detail: str) -> dict:
    return {"enforced": enforced, "detail": detail}


def apply_policy(policy: dict) -> dict:
    """Applies everything that must precede the daemon. Returns what stuck.

    macOS and Windows are absent by design: both are applied by the parent at
    spawn -- `sandbox-exec` wraps the command line, and a job object and token
    have to exist before the process does.
    """
    report: dict[str, dict] = {}

    cache_dir = policy.get("cache_dir")
    if cache_dir:
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except OSError as exc:
            # Best-effort only, and not part of the report -- a missing cache
            # directory means a slower first import, not an unenforced
            # restriction. stdlib logging only: this module imports nothing
            # from `src`.
            logging.getLogger(__name__).debug("Could not create the sandbox cache directory: %s", exc)

    if sys.platform.startswith("linux"):
        report["filesystem"] = _feature(*_apply_landlock(policy))
    elif sys.platform == "darwin":
        if policy.get("macos_sandbox_exec", True):
            report["filesystem"] = _feature(True, "sandbox-exec profile applied by the parent")
        else:
            report["filesystem"] = _feature(False, "sandbox-exec was not applied by the parent")
    elif sys.platform == "win32":
        if policy.get("windows_lower_integrity", True):
            report["filesystem"] = _feature(*_lower_integrity())
        else:
            # The parent could not label the workspace Low (commonly: the
            # session lives under a directory this account does not own the
            # ACL of). Lowering integrity anyway would leave the child unable
            # to write even its own pid file, so the boundary is left
            # unenforced here rather than making the runtime unusable.
            report["filesystem"] = _feature(
                False, "workspace could not be labeled Low; integrity left unchanged so writes still work"
            )

    report["memory"] = _feature(*_apply_memory_limit(int(policy.get("mem_bytes") or 0)))
    report["processes"] = _feature(
        *_apply_process_limit(int(policy.get("max_processes") or 0), str(policy.get("process_limit_detail") or ""))
    )
    return report


def seal_network(policy: dict) -> dict:
    """Applies the network policy. Called after the daemon is listening."""
    if (policy.get("network") or "deny") != "deny":
        return {"network": _feature(False, "outbound network is allowed by configuration")}

    if sys.platform.startswith("linux"):
        return {"network": _feature(*_seccomp_deny_inet())}
    if sys.platform == "darwin":
        if policy.get("macos_sandbox_exec", True):
            return {"network": _feature(True, "sandbox-exec denies every outbound connection")}
        return {"network": _feature(False, "sandbox-exec was not applied by the parent")}
    return {
        "network": _feature(
            False,
            "not enforced on Windows: blocking outbound traffic needs WFP (administrator) "
            "or an AppContainer, which would require re-ACLing this Python installation",
        )
    }


__all__ = ["apply_policy", "landlock_abi", "seal_network", "seccomp_network_program"]
