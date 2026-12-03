"""Model discovery must preserve chat models advertised by the selected provider."""

from __future__ import annotations

from src.config import settings
from src.core.llm.registry import ModelRegistry


def test_custom_gateway_can_offer_gemini_25_pro(monkeypatch) -> None:
    monkeypatch.setattr(settings, "GATEWAY_API_URL", "https://gateway.example/v1")
    monkeypatch.setattr(settings, "GATEWAY_API_KEY", "test-key")

    def fake_get_json(self, provider, url, headers=None, *, quiet=False):
        assert provider == "custom_gateway"
        assert url == "https://gateway.example/v1/models"
        return {"data": [{"id": "gemini-2.5-pro"}]}

    monkeypatch.setattr(ModelRegistry, "_get_json", fake_get_json)

    models = ModelRegistry().list_models(provider="custom_gateway")

    assert [model.name for model in models] == ["gemini-2.5-pro"]
