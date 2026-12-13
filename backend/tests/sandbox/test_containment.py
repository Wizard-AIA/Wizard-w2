"""The sandbox, actually running. **Not part of the default suite.**

Every other test in this repository asserts on inert data, because the suite may
not spawn a process. These do spawn one, so they are skipped unless
``WIZARD_SANDBOX_SELFTEST=1`` is set, and CI never sets it.

Run them on each platform you care about:

    WIZARD_SANDBOX_SELFTEST=1 pytest backend/tests/sandbox -v

This is the only place the claim "generated code cannot write outside the
workspace" is checked against a kernel rather than against a docstring.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from src.core.security.sandbox import capability, selftest


pytestmark = pytest.mark.skipif(
    os.environ.get("WIZARD_SANDBOX_SELFTEST") != "1",
    reason="spawns a real process; set WIZARD_SANDBOX_SELFTEST=1 to run",
)


@pytest.fixture
def enforced(monkeypatch):
    monkeypatch.setattr("src.config.settings.HOST_SANDBOX", "best-effort")
    monkeypatch.setattr("src.config.settings.HOST_SANDBOX_NETWORK", "deny")
    return capability.detect()


def test_the_probe_runs_and_reports(enforced) -> None:
    """A self-test that cannot run tells the user nothing, which is its own bug."""
    result = selftest.run(timeout=120)

    assert result.checks, f"the probe produced no checks: {result.detail}"
    assert "workspace_write" in result.checks


def test_the_workspace_stays_writable(enforced) -> None:
    """Containment that also blocks the session's own directory is broken:
    the runtime could not write a chart or export a CSV.
    """
    result = selftest.run(timeout=120)

    assert result.checks["workspace_write"]["outcome"] == "allowed", result.checks["workspace_write"]["detail"]


def test_a_write_outside_the_workspace_is_blocked(enforced) -> None:
    supported = {feature.key: feature.supported for feature in enforced.features}
    if not supported.get("filesystem"):
        pytest.skip(f"filesystem containment is unavailable here: {enforced.features[0].detail}")

    result = selftest.run(timeout=120)

    assert result.checks["outside_write"]["outcome"] == "blocked", result.checks["outside_write"]["detail"]


def test_outbound_network_is_blocked(enforced) -> None:
    """Skipped on Windows, which reports this as unenforced rather than
    pretending — see `capability._windows_capability`.
    """
    supported = {feature.key: feature.supported for feature in enforced.features}
    if not supported.get("network"):
        pytest.skip("outbound network is not enforced on this platform")

    result = selftest.run(timeout=120)

    assert result.checks["outbound_network"]["outcome"] == "blocked", result.checks["outbound_network"]["detail"]


def test_a_memory_allocation_past_the_ceiling_is_blocked(enforced) -> None:
    """Regression for #123: on Windows the job object carrying the memory

    ceiling was created but never bound to the probe (`run()` used
    `subprocess.run`, which throws away the `Popen` handle `plan.adopt`
    needs), so this check always came back "allowed" there regardless of
    whether a real session's job object worked.
    """
    supported = {feature.key: feature.supported for feature in enforced.features}
    if not supported.get("memory"):
        pytest.skip(f"memory containment is unavailable here: {enforced.features[0].detail}")

    result = selftest.run(timeout=120)

    assert result.checks["memory_ceiling"]["outcome"] == "blocked", result.checks["memory_ceiling"]["detail"]


def test_the_verdict_agrees_with_the_checks(enforced) -> None:
    result = selftest.run(timeout=120)

    assert result.ok, result.detail


# --------------------------------------------------------------------------- #
# A real session, not the probe: what generated code can and cannot reach
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def session():
    """One `require` session in the real workspace root, with a sibling beside it."""
    import shutil
    import uuid

    from src.config import settings
    from src.core.tools.host_runtime import HostSession

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "HOST_SANDBOX", "require")
        patch.setattr(settings, "HOST_SANDBOX_NETWORK", "deny")
        root = settings.WORKSPACE_DIR / f"wizard-containment-{uuid.uuid4().hex[:8]}"
        (root / "other").mkdir(parents=True)
        (root / "other" / "secret.csv").write_text("OTHER-SESSION")
        running = HostSession("containment", root / "mine")
        try:
            running.start()
            yield running
        finally:
            running.stop()
            shutil.rmtree(root, ignore_errors=True)


def _attempt(running, body: str) -> str:
    indented = "".join(f"    {line}\n" for line in body.splitlines())
    output, _ = running.run_code(f"try:\n{indented}except BaseException as exc:\n    print('BLOCKED', exc)")
    return str(output)


def test_the_runtime_starts_with_the_backends_font_list(session) -> None:
    """Rebuilding it cost about ten seconds on the first code run of every session."""
    import hashlib

    import matplotlib
    import matplotlib.font_manager  # noqa: F401

    output = _attempt(
        session,
        "import hashlib, pathlib, matplotlib, matplotlib.pyplot\n"
        "for p in pathlib.Path(matplotlib.get_cachedir()).glob('fontlist-*.json'):\n"
        "    print(hashlib.sha256(p.read_bytes()).hexdigest())",
    )
    for source in Path(matplotlib.get_cachedir()).glob("fontlist-*.json"):
        assert hashlib.sha256(source.read_bytes()).hexdigest() in output


def test_the_analysis_stack_still_works_inside_the_sandbox(session) -> None:
    output = _attempt(
        session,
        "import pandas as pd, matplotlib.pyplot as plt, tempfile, getpass, sys\n"
        "df = pd.DataFrame({'a': [1, 2, 3]})\n"
        "plt.plot(df.a); plt.savefig('p.png'); df.to_csv('o.csv'); tempfile.NamedTemporaryFile().close()\n"
        # The user lookup is what the one macOS mach service is granted for. The
        # stripped environment has no USERNAME, so Windows cannot answer it.
        "assert sys.platform == 'win32' or getpass.getuser()\n"
        "print('SUM', df.a.sum())",
    )

    assert "SUM 6" in output, output


@pytest.mark.parametrize(
    "body",
    [
        "import os; open(os.path.expanduser('~/.wizard-containment'), 'w'); print('ESCAPED')",
        "open('../other/secret.csv').read(); print('ESCAPED')",
        "import socket; socket.create_connection(('198.51.100.1', 80), 2); print('ESCAPED')",
        "import subprocess, sys, os\n"
        + "r = subprocess.run([sys.executable, '-c', 'import os; open(os.path.expanduser(\\'~/.wizard-containment\\'), \\'w\\')'])\n"
        + "print('ESCAPED' if r.returncode == 0 else 'contained')",
    ],
    ids=["write-home", "read-sibling-session", "outbound-network", "write-home-from-a-subprocess"],
)
def test_generated_code_cannot_escape(session, body: str) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows contains writes only")
    output = _attempt(session, body)

    assert "ESCAPED" not in output, output


def test_generated_code_cannot_read_the_application_source(session) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows contains writes only")
    config = Path(__file__).resolve().parents[2] / "src" / "config.py"
    output = _attempt(session, f"open({str(config)!r}).read(); print('ESCAPED')")

    assert "ESCAPED" not in output, output


@pytest.mark.skipif(sys.platform != "darwin", reason="keychain and /tmp rules are the macOS profile")
@pytest.mark.parametrize(
    "body",
    [
        "open('/private/tmp/wizard-containment', 'w'); print('ESCAPED')",
        "import subprocess\n"
        + "found = subprocess.run(['/usr/bin/security', 'list-keychains'], capture_output=True, text=True)\n"
        + "print('ESCAPED' if 'login.keychain' in found.stdout else 'closed')",
    ],
    ids=["shared-tmp", "keychain-service"],
)
def test_macos_shared_resources_are_closed(session, body: str) -> None:
    output = _attempt(session, body)

    assert "ESCAPED" not in output, output


def test_generated_code_cannot_call_a_service_on_this_machine(session) -> None:
    """Wizard's own API, a model server or a local proxy all listen here."""
    import socket

    if sys.platform == "win32":
        pytest.skip("Windows contains writes only")
    with socket.socket() as service:
        service.bind(("127.0.0.1", 0))
        service.listen(1)
        port = service.getsockname()[1]
        output = _attempt(
            session, f"import socket; socket.create_connection(('127.0.0.1', {port}), 2); print('ESCAPED')"
        )

    assert "ESCAPED" not in output, output


def test_a_running_step_can_still_be_interrupted(session) -> None:
    import threading

    threading.Timer(1.0, session.interrupt).start()
    started = time.monotonic()
    session.run_code("import time\nfor _ in range(200): time.sleep(0.1)")

    assert time.monotonic() - started < 15
