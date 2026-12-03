"""Regression checks for pinned host profiles and derived inference sizing."""

from __future__ import annotations

import pytest

from src.config import Settings
from src.utils.hostinfo import HostInfo


@pytest.fixture(autouse=True)
def _ignore_developer_env_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(Settings.model_config, "env_file", None)


def test_pinned_system_profile_controls_derived_context_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """A laptop pin must constrain KV cache even when the measured host is HPC."""
    monkeypatch.setattr(
        "src.config.host_info",
        lambda: HostInfo(
            cores=32,
            logical_cores=64,
            ram_bytes=128 * 1024**3,
            containerised=False,
            detected=True,
        ),
    )

    settings = Settings(SYSTEM_PROFILE="laptop")

    assert settings.system_profile == "laptop"
    assert settings.LLM_NUM_CTX == 8192
