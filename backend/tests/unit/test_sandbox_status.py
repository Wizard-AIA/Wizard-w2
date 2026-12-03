"""Status surfaces report the confinement that applies, not only Docker."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.config import settings
from src.core.security.sandbox import status
from src.core.security.sandbox.capability import Feature, SandboxCapability


def _host(monkeypatch, platform, mechanism, *, filesystem=True, network=True, mode="best-effort", policy="deny"):
    capability = SandboxCapability(
        platform=platform,
        mechanism=mechanism,
        features=(Feature("filesystem", filesystem, "fs detail"), Feature("network", network, "net detail")),
    )
    monkeypatch.setattr(status, "detect", lambda: capability)
    monkeypatch.setattr(settings, "HOST_SANDBOX", mode)
    monkeypatch.setattr(settings, "HOST_SANDBOX_NETWORK", policy)


@pytest.mark.parametrize(("platform", "mechanism"), [("linux", "landlock+seccomp"), ("darwin", "sandbox-exec")])
def test_an_enforced_os_sandbox_is_reported(monkeypatch, platform, mechanism):
    _host(monkeypatch, platform, mechanism)
    result = status.confinement("host")
    assert (result.enforced, result.mechanism) == (True, mechanism)
    assert "network blocked" in result.detail


def test_an_allowed_network_is_stated(monkeypatch):
    _host(monkeypatch, "linux", "landlock+seccomp", network=False, policy="allow")
    result = status.confinement("host")
    assert result.enforced and "network allowed" in result.detail


@pytest.mark.parametrize(("mode", "mechanism"), [("best-effort", "unconfined"), ("require", "refused")])
def test_a_missing_boundary_is_not_a_sandbox(monkeypatch, mode, mechanism):
    _host(monkeypatch, "darwin", "sandbox-exec", filesystem=False, mode=mode)
    result = status.confinement("host")
    assert (result.enforced, result.mechanism) == (False, mechanism)
    assert "fs detail" in result.detail


def test_windows_write_blocking_is_named_but_not_a_sandbox(monkeypatch):
    _host(monkeypatch, "win32", "job-object+low-integrity", network=False)
    result = status.confinement("host")
    assert (result.enforced, result.mechanism) == (False, "job-object+low-integrity")
    assert "reads are not" in result.detail


def test_off_and_inprocess_never_probe(monkeypatch):
    def boom():
        raise AssertionError("probed")

    monkeypatch.setattr(status, "detect", boom)
    monkeypatch.setattr(settings, "HOST_SANDBOX", "off")
    assert status.confinement("host").mechanism == "unconfined"
    assert status.confinement("inprocess").mechanism == "unconfined"
    from src.core.tools import runtime as runtime_backend

    monkeypatch.setattr(runtime_backend, "docker_problem", lambda: "")
    assert status.confinement("docker").enforced
    monkeypatch.setattr(runtime_backend, "docker_problem", lambda: "Docker is not reachable")
    refused = status.confinement("docker")
    assert not refused.enforced and "will not run" in refused.detail


def test_health_names_the_mechanism(monkeypatch):
    from src.core.tools import runtime as runtime_backend

    _host(monkeypatch, "linux", "landlock+seccomp")
    monkeypatch.setattr(runtime_backend, "active_backend", lambda: "host")
    monkeypatch.setattr(settings, "ENV", "dev")

    client = TestClient(app)
    ready = client.get("/health/ready").json()
    assert ready["sandbox_available"] is True
    assert ready["sandbox_mechanism"] == "landlock+seccomp"
    assert ready["checks"]["execution_confinement"].startswith("landlock+seccomp:")
    assert client.get("/health").json()["sandbox_mechanism"] == "landlock+seccomp"
