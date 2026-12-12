"""The network filter against a real kernel. **Not part of the default suite.**

Skipped unless ``WIZARD_SANDBOX_SELFTEST=1`` (see ``test_containment.py``). Each
case forks a throwaway child, installs the filter there and tries one route out,
so the test process itself is never filtered.

    WIZARD_SANDBOX_SELFTEST=1 pytest backend/tests/sandbox/test_network_side_doors.py -v
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


pytestmark = [
    pytest.mark.skipif(
        os.environ.get("WIZARD_SANDBOX_SELFTEST") != "1",
        reason="spawns a real process; set WIZARD_SANDBOX_SELFTEST=1 to run",
    ),
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="seccomp is Linux-only"),
]

CHILD = Path(__file__).resolve().parents[2] / "src" / "core" / "security" / "sandbox" / "child.py"

PRELUDE = textwrap.dedent(
    f"""
    import ctypes, importlib.util, sys
    spec = importlib.util.spec_from_file_location("child", {str(CHILD)!r})
    child = importlib.util.module_from_spec(spec); spec.loader.exec_module(child)
    ok, detail = child._seccomp_deny_inet()
    if not ok:
        print("UNENFORCED", detail); sys.exit(0)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    """
)


def _probe(body: str) -> str:
    result = subprocess.run(
        [sys.executable, "-I", "-c", PRELUDE + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout.strip()
    if output.startswith("UNENFORCED"):
        pytest.skip(output)
    assert result.returncode == 0, result.stderr
    return output


def test_plain_inet_socket_is_refused() -> None:
    assert (
        _probe(
            """
        import socket
        try:
            socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            print("OPEN")
        except OSError as exc:
            print("REFUSED", exc.errno)
        """
        )
        == "REFUSED 97"
    )


def test_io_uring_cannot_be_set_up() -> None:
    """With a ring, IORING_OP_SOCKET would hand back an AF_INET socket."""
    assert (
        _probe(
            """
        params = ctypes.create_string_buffer(120)
        fd = libc.syscall(ctypes.c_long(425), 4, params)
        print("REFUSED" if fd < 0 else "OPEN", ctypes.get_errno() if fd < 0 else fd)
        """
        )
        == "REFUSED 38"
    )


def test_x32_socket_is_refused() -> None:
    output = _probe(
        """
        fd = libc.syscall(ctypes.c_long(41 | 0x40000000), 2, 1, 0)
        print("REFUSED" if fd < 0 else "OPEN", ctypes.get_errno() if fd < 0 else fd)
        """
    )
    if os.uname().machine != "x86_64":
        pytest.skip("x32 is an x86_64 ABI")
    assert output == "REFUSED 38"


def test_unix_sockets_still_work() -> None:
    assert (
        _probe(
            """
        import socket
        a, b = socket.socketpair(socket.AF_UNIX)
        a.sendall(b"ok"); print(b.recv(2).decode())
        """
        )
        == "ok"
    )
