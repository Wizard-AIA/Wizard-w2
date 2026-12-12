"""The seccomp network filter, executed instruction by instruction.

The filter is checked here as data, through a minimal classic-BPF interpreter,
so the suite can prove what it does without installing it on a kernel (the
suite may not spawn a process). ``tests/sandbox/test_network_side_doors.py``
checks the same claims against a real kernel when ``WIZARD_SANDBOX_SELFTEST=1``.

Regression: the filter refused ``socket(AF_INET)`` but allowed io_uring, whose
IORING_OP_SOCKET creates the same socket inside the kernel without the syscall,
and on x86_64 it compared the syscall number exactly, so the x32 ABI's
``41 | 0x40000000`` was not recognised as ``socket()``. Generated code that
reached ``ctypes`` could open an outbound connection with network set to deny.
"""

from __future__ import annotations

import struct

import pytest

from src.core.security.sandbox.child import (
    SECCOMP_AUDIT_ARCH,
    SECCOMP_RET_ALLOW,
    SECCOMP_RET_ERRNO,
    SECCOMP_RET_KILL_THREAD,
    SECCOMP_SOCKET_NR,
    X32_SYSCALL_BIT,
    seccomp_network_program,
)


AF_UNIX, AF_INET, AF_INET6, AF_NETLINK, AF_PACKET = 1, 2, 10, 16, 17
EAFNOSUPPORT = SECCOMP_RET_ERRNO | 97
ENOSYS = SECCOMP_RET_ERRNO | 38
IO_URING_SETUP, IO_URING_ENTER, IO_URING_REGISTER = 425, 426, 427
MACHINES = ("x86_64", "aarch64")


def run_bpf(program: list[tuple[int, int, int, int]], nr: int, arch: int, args: tuple[int, ...] = ()) -> int:
    """Executes a classic-BPF seccomp program over one ``struct seccomp_data``.

    Supports exactly the instructions a seccomp filter of this shape uses:
    absolute 32-bit loads, JEQ/JGE/JSET against a constant, and RET constant.
    Anything else fails the test rather than being guessed at.
    """
    padded = (tuple(args) + (0,) * 6)[:6]
    data = struct.pack("<iIQ6Q", nr, arch, 0, *padded)
    accumulator, pc = 0, 0
    for _step in range(len(program) + 1):
        code, jt, jf, k = program[pc]
        if code == 0x20:  # BPF_LD | BPF_W | BPF_ABS
            accumulator = struct.unpack_from("<I", data, k)[0]
            pc += 1
        elif code in (0x15, 0x35, 0x45):  # BPF_JMP | JEQ / JGE / JSET, BPF_K
            taken = {
                0x15: accumulator == k,
                0x35: accumulator >= k,
                0x45: bool(accumulator & k),
            }[code]
            pc += 1 + (jt if taken else jf)
        elif code == 0x06:  # BPF_RET | BPF_K
            return k
        else:
            raise AssertionError(f"unexpected BPF opcode {code:#x} at {pc}")
        assert 0 <= pc < len(program), f"jumped off the end of the program at {pc}"
    raise AssertionError("program did not return")


@pytest.fixture(params=MACHINES)
def machine(request) -> str:
    return request.param


def _run(machine: str, nr: int, *args: int, arch: int | None = None) -> int:
    program = seccomp_network_program(machine)
    assert program is not None
    return run_bpf(program, nr, SECCOMP_AUDIT_ARCH[machine] if arch is None else arch, args)


@pytest.mark.parametrize("family", [AF_INET, AF_INET6, AF_PACKET, AF_NETLINK])
def test_internet_and_raw_sockets_are_refused(machine: str, family: int) -> None:
    assert _run(machine, SECCOMP_SOCKET_NR[machine], family, 1, 0) == EAFNOSUPPORT


def test_unix_sockets_stay_allowed(machine: str) -> None:
    assert _run(machine, SECCOMP_SOCKET_NR[machine], AF_UNIX, 1, 0) == SECCOMP_RET_ALLOW


@pytest.mark.parametrize("nr", [IO_URING_SETUP, IO_URING_ENTER, IO_URING_REGISTER])
def test_io_uring_is_refused(machine: str, nr: int) -> None:
    """IORING_OP_SOCKET opens AF_INET sockets without the socket() syscall."""
    assert _run(machine, nr, 4, 0) == ENOSYS


def test_x32_socket_cannot_skip_the_family_check() -> None:
    """x32 syscalls carry the x86_64 AUDIT_ARCH, so only the number betrays them."""
    assert _run("x86_64", SECCOMP_SOCKET_NR["x86_64"] | X32_SYSCALL_BIT, AF_INET, 1, 0) == ENOSYS
    assert _run("x86_64", 0 | X32_SYSCALL_BIT) == ENOSYS


def test_a_foreign_architecture_is_killed(machine: str) -> None:
    assert _run(machine, SECCOMP_SOCKET_NR[machine], AF_UNIX, arch=0x40000003) == SECCOMP_RET_KILL_THREAD


@pytest.mark.parametrize("nr", [0, 1, 2, 3, 9, 59, 231, 424, 428, 435])
def test_ordinary_syscalls_pass(machine: str, nr: int) -> None:
    """A network boundary, not an allowlist: unrelated syscalls must not break."""
    assert _run(machine, nr, AF_INET) == SECCOMP_RET_ALLOW


def test_the_domain_is_read_from_the_first_argument_only(machine: str) -> None:
    """AF_INET in a later argument (socket's protocol, say) is not the domain."""
    assert _run(machine, SECCOMP_SOCKET_NR[machine], AF_UNIX, AF_INET, AF_INET) == SECCOMP_RET_ALLOW


def test_every_jump_lands_inside_the_program(machine: str) -> None:
    program = seccomp_network_program(machine)
    assert program is not None
    for index, (code, jt, jf, _k) in enumerate(program):
        if code & 0x07 == 0x05:  # a jump
            assert index + 1 + jt < len(program)
            assert index + 1 + jf < len(program)
    assert program[-1] == (0x06, 0, 0, SECCOMP_RET_ALLOW)


def test_unknown_architectures_get_no_filter() -> None:
    assert seccomp_network_program("riscv64") is None
