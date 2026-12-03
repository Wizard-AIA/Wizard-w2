"""Regressions for a macOS sandbox that was never applied.

The profile lacked one rule, so every interpreter aborted under it, the probe
reported "unsupported", ``require`` spawned unconfined anyway and the self-test
passed. Nothing here spawns a process; `tests/sandbox/` checks the same claims
against a real kernel.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from src.core.security.sandbox import capability, policy as policy_module
from src.core.security.sandbox.policy import SandboxPolicy, policy_for
from src.core.security.sandbox.profiles import sbpl_profile
from src.core.security.sandbox.selftest import _judge
from src.core.security.sandbox.spawn import SandboxUnavailableError, plan_spawn
from src.core.tools import host_runtime, runtime
from src.core.tools.daemon import DaemonUnavailableError


BACKEND = Path(__file__).resolve().parents[2]


def _capability(platform: str = "darwin", **supported) -> capability.SandboxCapability:
    return capability.SandboxCapability(
        platform=platform,
        mechanism="test",
        features=tuple(
            capability.Feature(name, supported.get(name, True), f"{name} detail") for name in capability.FEATURES
        ),
    )


def _checks(**outcomes: str) -> dict:
    base = {
        "workspace_write": "allowed",
        "outside_write": "blocked",
        "outbound_network": "blocked",
        "loopback_network": "blocked",
    }
    return {name: {"outcome": outcome, "detail": ""} for name, outcome in {**base, **outcomes}.items()}


# --------------------------------------------------------------------------- #
# The profile
# --------------------------------------------------------------------------- #
def _profile(**overrides) -> str:
    return sbpl_profile(SandboxPolicy(**{"writable": ("/work",), "readable": ("/usr",), **overrides}))


def test_the_profile_lets_an_interpreter_start() -> None:
    """Without the root directory entry itself, dyld aborts before Python runs."""
    assert '(allow file-read* (literal "/"))' in _profile()


def test_the_profile_does_not_open_every_system_service() -> None:
    """A bare `mach-lookup` reaches securityd, and so the user's keychain."""
    profile = _profile()

    assert "(allow mach-lookup)" not in profile
    assert [line for line in profile.splitlines() if "mach-lookup" in line] == [
        '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))'
    ]


def test_the_profile_grants_no_shared_temp_directory() -> None:
    """Other sessions and programs leave data there; TMPDIR is redirected."""
    # Stating a symlink on the way to the timezone file reads no data.
    profile = "\n".join(line for line in _profile().splitlines() if "file-read-metadata" not in line)

    for shared in ('"/tmp"', '"/private/tmp"', '"/var/tmp"', '"/private/var"', '"/var"'):
        assert shared not in profile, shared


def test_the_profile_scopes_system_configuration_and_metadata_reads() -> None:
    profile = _profile()

    assert "(allow file-read-metadata)" not in profile
    assert '(subpath "/private/etc")' not in profile
    assert '(subpath "/etc")' not in profile
    assert '(literal "/private/etc/localtime")' in profile
    assert '(literal "/etc/localtime")' in profile
    assert '(subpath "/private/var/db/dyld")' in profile
    assert '(subpath "/private/var/db/timezone")' in profile


def test_the_daemon_may_accept_on_loopback_and_connect_nowhere() -> None:
    rules = [line for line in _profile().splitlines() if "network-" in line]

    assert rules == [
        '(allow network-bind (local ip "localhost:*"))',
        '(allow network-inbound (local ip "localhost:*"))',
    ]


def test_a_root_reached_through_a_symlink_is_granted_where_it_resolves(tmp_path: Path) -> None:
    """SBPL matches resolved paths; `/tmp` and `/var` are symlinks on macOS."""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available to this account")

    profile = _profile(writable=(str(link),))

    assert f'(allow file-read* file-write* (subpath "{real.resolve().as_posix()}"))' in profile.replace("\\\\", "/")


# --------------------------------------------------------------------------- #
# What the child may read
# --------------------------------------------------------------------------- #
def test_the_application_source_is_not_readable_even_when_on_sys_path(monkeypatch) -> None:
    """`backend/.env` holds provider keys, and a running server has `backend/`
    and often the repository root on `sys.path`.
    """
    monkeypatch.setattr(sys, "path", [*sys.path, str(BACKEND), str(BACKEND.parent), str(BACKEND / "src")])

    roots = {Path(root) for root in policy_module._interpreter_roots()}

    assert not roots & {BACKEND, BACKEND.parent, BACKEND / "src"}


def test_a_virtualenv_inside_the_application_directory_stays_readable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(policy_module, "_APPLICATION_ROOT", tmp_path)
    packages = tmp_path / ".venv" / "lib" / "site-packages"
    packages.mkdir(parents=True)
    monkeypatch.setattr(sys, "path", [str(packages)])

    assert str(packages.resolve()) in policy_module._interpreter_roots()


def test_the_bootstrap_can_still_load_child_py(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("src.config.settings.HOST_SANDBOX", "best-effort")

    built = policy_for(tmp_path)

    child = BACKEND / "src" / "core" / "security" / "sandbox" / "child.py"
    assert str(child) in built.readable
    assert str(BACKEND) not in built.readable


@pytest.mark.parametrize("prefix", ["home", "above-home", "application"])
def test_an_environment_that_would_expose_private_files_is_not_granted(prefix: str, monkeypatch) -> None:
    root = {"home": Path.home(), "above-home": Path.home().parent, "application": BACKEND}[prefix]
    monkeypatch.setattr(sys, "prefix", str(root))

    assert str(root.resolve()) not in policy_module._interpreter_roots()


@pytest.mark.parametrize("attribute", ["prefix", "base_prefix", "executable_dir"])
@pytest.mark.parametrize("target", ["home_parent", "application_parent"])
def test_interpreter_roots_do_not_contain_home_or_checkout(attribute: str, target: str, monkeypatch) -> None:
    root = Path.home().parent if target == "home_parent" else BACKEND.parent
    if attribute == "prefix":
        monkeypatch.setattr(sys, "prefix", str(root))
    elif attribute == "base_prefix":
        monkeypatch.setattr(sys, "base_prefix", str(root))
    else:
        monkeypatch.setattr(sys, "executable", str(root / "bin" / "python"))

    assert str(root.resolve()) not in policy_module._interpreter_roots()


def test_metadata_is_readable_only_above_the_granted_roots() -> None:
    """Resolving a granted path stats every directory above it, and nothing else."""
    policy = SandboxPolicy(writable=("/Users/a/app/workspace/s1",), readable=("/Users/a/app/.venv",))
    line = next(line for line in sbpl_profile(policy).splitlines() if "file-read-metadata" in line)

    for parent in ("/Users", "/Users/a", "/Users/a/app", "/Users/a/app/workspace", "/etc", "/var"):
        assert f'(literal "{parent}")' in line
    assert "subpath" not in line
    assert '(literal "/Users/a/.ssh")' not in line


def test_macos_does_not_grant_etc(monkeypatch) -> None:
    monkeypatch.setattr(policy_module.sys, "platform", "darwin")
    monkeypatch.setattr(policy_module.Path, "exists", lambda _: True)

    roots = policy_module._interpreter_roots()

    assert not [root for root in roots if root in ("/etc", "/private/etc")]


def test_macos_does_not_grant_all_of_library(monkeypatch) -> None:
    monkeypatch.setattr(policy_module.sys, "platform", "darwin")
    monkeypatch.setattr(policy_module.Path, "exists", lambda _: True)

    roots = policy_module._interpreter_roots()

    assert "/Library" not in roots
    assert "/private/var/db" not in roots


def test_a_required_feature_the_host_never_mentions_counts_as_missing() -> None:
    silent = capability.SandboxCapability(platform="darwin", mechanism="test", features=())

    assert [feature.key for feature in silent.missing(("filesystem", "network"))] == ["filesystem", "network"]


# --------------------------------------------------------------------------- #
# The probe
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("returncode", "stderr", "supported", "expected"),
    [
        (0, b"", True, "blocks writes"),
        (3, b"", False, "did not block a write"),
        (4, b"", False, "did not block an outbound connection"),
        (-6, b"", False, "exit code -6"),
        (1, b"Fatal Python error: error evaluating path", False, "error evaluating path"),
    ],
)
def test_the_probe_demands_that_a_write_was_actually_blocked(
    monkeypatch, returncode: int, stderr: bytes, supported: bool, expected: str
) -> None:
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return subprocess.CompletedProcess(argv, returncode, b"", stderr)

    monkeypatch.setattr(capability.os.path, "exists", lambda _: True)
    monkeypatch.setattr(capability.subprocess, "run", run)

    ok, detail = capability._probe_sandbox_exec()

    assert ok is supported
    assert expected in detail
    # An unreadable working directory stops Python before the probe runs.
    assert seen["cwd"] == "/usr"


# --------------------------------------------------------------------------- #
# `require`
# --------------------------------------------------------------------------- #
def test_required_boundaries_depend_on_platform_and_network_policy() -> None:
    deny = SandboxPolicy(writable=(), readable=(), network="deny")
    allow = SandboxPolicy(writable=(), readable=(), network="allow")

    assert deny.required_features("darwin") == ("filesystem", "network")
    assert deny.required_features("linux") == ("filesystem", "network")
    assert deny.required_features("win32") == ("filesystem",)
    assert allow.required_features("darwin") == ("filesystem",)


@pytest.mark.parametrize("gap", ["filesystem", "network"])
def test_require_refuses_when_only_a_process_ceiling_is_available(tmp_path: Path, monkeypatch, gap: str) -> None:
    """The shipped defect: `processes` counted as support, so code ran unconfined."""
    monkeypatch.setattr("src.core.security.sandbox.spawn.detect", lambda: _capability(**{gap: False}))

    with pytest.raises(SandboxUnavailableError, match=rf"cannot enforce {gap}.*EXECUTION_BACKEND=docker"):
        plan_spawn(SandboxPolicy(writable=(), readable=(), mode="require"), ["python"], tmp_path)


def test_require_does_not_demand_a_memory_ceiling(tmp_path: Path, monkeypatch) -> None:
    """macOS cannot set one; demanding it would refuse every Mac."""
    monkeypatch.setattr("src.core.security.sandbox.spawn.detect", lambda: _capability(memory=False))
    monkeypatch.setattr("src.core.security.sandbox.spawn.sys.platform", "linux")

    plan_spawn(SandboxPolicy(writable=(), readable=(), mode="require"), ["python"], tmp_path)


def _session_reporting(report: dict, tmp_path: Path, monkeypatch) -> tuple[host_runtime.HostSession, list]:
    session = host_runtime.HostSession("abc", tmp_path)
    stopped: list = []
    monkeypatch.setattr(session, "sandbox_report", lambda: report)
    monkeypatch.setattr(session, "stop", lambda: stopped.append(True))
    return session, stopped


@pytest.mark.parametrize(
    "report",
    [
        {},
        {"filesystem": {"enforced": False, "detail": "landlock_restrict_self failed"}},
        {"filesystem": {"enforced": True}, "network": {"enforced": False, "detail": "seccomp refused"}},
    ],
)
def test_require_stops_a_child_that_did_not_get_its_boundary(report: dict, tmp_path: Path, monkeypatch) -> None:
    """A mechanism can be available and still not take; only the child knows."""
    session, stopped = _session_reporting(report, tmp_path, monkeypatch)
    policy = SandboxPolicy(writable=(), readable=(), mode="require", network="deny")
    monkeypatch.setattr(policy_module.sys, "platform", "linux")

    with pytest.raises(SandboxUnavailableError):
        session._require_containment(policy)
    assert stopped


def test_require_accepts_a_child_with_every_boundary(tmp_path: Path, monkeypatch) -> None:
    report = {"filesystem": {"enforced": True}, "network": {"enforced": True}, "memory": {"enforced": False}}
    session, stopped = _session_reporting(report, tmp_path, monkeypatch)

    session._require_containment(SandboxPolicy(writable=(), readable=(), mode="require"))

    assert not stopped


def test_the_refusal_reaches_the_user_with_its_reason(monkeypatch) -> None:
    monkeypatch.setattr("src.config.settings.HOST_SANDBOX", "require")
    monkeypatch.setattr("src.config.settings.EXECUTION_BACKEND", "host")
    pool = host_runtime.host_runtime_pool
    monkeypatch.setattr(pool, "get", lambda session_id, create=True: None)
    monkeypatch.setitem(pool.start_errors, "abc", "cannot enforce filesystem. Use EXECUTION_BACKEND=docker")

    with pytest.raises(
        DaemonUnavailableError, match=r"Code was not run \(HOST_SANDBOX=require\): cannot enforce filesystem"
    ):
        runtime.get_runtime("abc")


# --------------------------------------------------------------------------- #
# The verdict
# --------------------------------------------------------------------------- #
def test_an_escape_fails_even_where_the_host_claims_nothing() -> None:
    """The report that shipped: all three allowed, `ok: true`."""
    ok, detail = _judge(
        _checks(outside_write="allowed", outbound_network="allowed"),
        _capability(filesystem=False, network=False),
        SandboxPolicy(writable=(), readable=()),
    )

    assert ok is False
    assert "outside the workspace" in detail
    assert "outbound connection" in detail


def test_a_gap_by_design_is_named_without_failing() -> None:
    ok, detail = _judge(
        _checks(memory_ceiling="allowed"), _capability(memory=False), SandboxPolicy(writable=(), readable=())
    )

    assert ok is True
    assert "memory is not capped" in detail


def test_a_network_allowed_by_configuration_is_not_a_failure() -> None:
    ok, _ = _judge(
        _checks(outbound_network="allowed"), _capability(), SandboxPolicy(writable=(), readable=(), network="allow")
    )

    assert ok is True


@pytest.mark.parametrize("loopback", ["allowed", "inconclusive", None])
def test_network_containment_needs_proof(loopback: str | None) -> None:
    checks = _checks(outbound_network="inconclusive")
    if loopback is None:
        del checks["loopback_network"]
    else:
        checks["loopback_network"]["outcome"] = loopback

    ok, detail = _judge(checks, _capability(), SandboxPolicy(writable=(), readable=()))

    assert ok is False
    assert "on this machine" in detail


@pytest.mark.parametrize("outbound", ["inconclusive", None])
def test_require_needs_positive_outbound_block_evidence(outbound: str | None) -> None:
    checks = _checks()
    if outbound is None:
        del checks["outbound_network"]
    else:
        checks["outbound_network"]["outcome"] = outbound

    ok, detail = _judge(checks, _capability(), SandboxPolicy(writable=(), readable=(), mode="require"))

    assert ok is False
    assert "outbound connection" in detail


def test_require_does_not_accept_a_missing_filesystem_probe() -> None:
    ok, detail = _judge({}, _capability(), SandboxPolicy(writable=(), readable=(), mode="require"))

    assert ok is False
    assert "workspace is not writable" in detail
    assert "outside the workspace" in detail


def test_outside_probe_uses_a_unique_marker_and_renders_that_exact_path(tmp_path: Path) -> None:
    from src.core.security.sandbox.selftest import _outside_marker, _render_probe

    first = _outside_marker()
    second = _outside_marker()
    policy = SandboxPolicy(writable=(), readable=())

    assert first.parent == Path.home()
    assert first != second
    # By name: the script escapes the backslashes of a Windows path.
    assert first.name in _render_probe(policy, tmp_path, 5000, first)
