"""Count the current user's process budget without starting a helper process.

``RLIMIT_NPROC`` is a per-real-UID ceiling, and on Linux it counts threads.
The setting exposed to users is an allowance for the sandbox, so the ceiling
must include activity already owned by the API user's UID before the child is
started.
"""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path


def _linux_uid_threads(uid: int, proc_root: Path = Path("/proc")) -> int:
    total = 0
    for process in proc_root.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            status = (process / "status").read_text(encoding="ascii")
            fields = {line.split(":", 1)[0]: line.split()[1:] for line in status.splitlines() if ":" in line}
            real_uid = int(fields["Uid"][0])
            if real_uid == uid:
                total += int(fields["Threads"][0])
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            # A process can exit between listing and reading it, and a /proc
            # mounted with `hidepid` hides other users', which are not counted.
            continue
        except (KeyError, StopIteration, ValueError) as exc:
            raise OSError(f"could not parse process accounting for PID {process.name}") from exc
    return total


def _darwin_uid_processes(uid: int) -> int:
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    proc_listpids = libproc.proc_listpids
    proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int32]
    proc_listpids.restype = ctypes.c_int32

    # PROC_RUID_ONLY (5) returns PIDs for RLIMIT_NPROC's real-UID accounting.
    # The first call returns the required byte count; the next fills a PID array.
    process_filter = 5
    size = proc_listpids(process_filter, uid, None, 0)
    if size <= 0:
        raise OSError(ctypes.get_errno(), "proc_listpids failed")
    capacity = size + 32 * ctypes.sizeof(ctypes.c_int32)
    for _ in range(3):
        pids = (ctypes.c_int32 * (capacity // ctypes.sizeof(ctypes.c_int32)))()
        used = proc_listpids(process_filter, uid, pids, ctypes.sizeof(pids))
        if used < 0:
            raise OSError(ctypes.get_errno(), "proc_listpids failed")
        if used < ctypes.sizeof(pids):
            return used // ctypes.sizeof(ctypes.c_int32)
        # The list grew between the sizing and fill calls; retry with headroom.
        capacity = used + 32 * ctypes.sizeof(ctypes.c_int32)
    raise OSError("process list did not stabilize while counting the real UID")


def current_uid_processes(platform: str | None = None, proc_root: Path = Path("/proc")) -> int:
    """Return same-UID RLIMIT_NPROC usage, or raise if it cannot be measured."""
    platform = platform or sys.platform
    # `os.getuid` is looked up only where it exists.
    if platform.startswith("linux"):
        return _linux_uid_threads(os.getuid(), proc_root)
    if platform == "darwin":
        return _darwin_uid_processes(os.getuid())
    raise OSError(f"RLIMIT_NPROC baseline counting is unsupported on {platform}")


__all__ = ["current_uid_processes"]
