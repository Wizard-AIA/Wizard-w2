"""Local-only data mode must not send spans to a collector on another machine."""

from __future__ import annotations

import pytest

from src.config import settings
from src.core.infra.telemetry import _DataModeGate


class Recorder:
    def __init__(self):
        self.sent: list[str] = []

    def on_end(self, span):
        self.sent.append(span)


@pytest.mark.parametrize(
    ("endpoint", "mode", "sent"),
    [
        ("https://telemetry.example/v1/traces", "local-only", False),
        ("https://telemetry.example/v1/traces", "hybrid", True),
        ("http://127.0.0.1:4318/v1/traces", "local-only", True),
    ],
)
def test_spans_leave_the_machine_only_when_the_mode_allows(monkeypatch, endpoint: str, mode: str, sent: bool) -> None:
    recorder = Recorder()
    gate = _DataModeGate(recorder, endpoint)
    # Changed after the gate was built, as a running server's mode can be.
    monkeypatch.setattr(settings, "DATA_MODE", mode)

    gate.on_end("span")

    assert (recorder.sent == ["span"]) is sent
