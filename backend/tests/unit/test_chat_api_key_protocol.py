import base64

from src.api.routes.chat import _api_key_from_websocket_protocols


def test_websocket_api_key_protocol_decodes_url_safe_utf8() -> None:
    key = "secret/key+value"
    encoded = base64.urlsafe_b64encode(key.encode()).decode().rstrip("=")

    assert _api_key_from_websocket_protocols(["wizard.chat.v1", f"wizard-api-key.{encoded}"]) == key


def test_websocket_api_key_protocol_ignores_missing_or_malformed_tokens() -> None:
    assert _api_key_from_websocket_protocols(["wizard.chat.v1"]) is None
    assert _api_key_from_websocket_protocols(["wizard-api-key.%%%!"]) is None
