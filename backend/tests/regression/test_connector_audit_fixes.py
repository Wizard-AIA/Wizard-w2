"""Regression coverage for connector discovery and credential boundaries."""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

from src.api.api import app
from src.config import settings
from src.core.connectors import ConnectionSpec, ConnectorError
from src.core.connectors.objectstore import ObjectStoreConnector
from src.core.session import session_manager


def test_objectstore_discovery_offers_the_key_it_can_read_back() -> None:
    class Body(io.BytesIO):
        pass

    class Client:
        requested_key = None

        def list_objects_v2(self, **kwargs):
            return {"Contents": [{"Key": "reports.csv"}]}

        def get_object(self, **kwargs):
            self.requested_key = kwargs["Key"]
            return {"Body": Body(b"month\njan\n"), "ContentRange": "bytes 0-8/9"}

    connector = ObjectStoreConnector(ConnectionSpec(name="R", kind="objectstore", options={"bucket": "reports"}))
    client = Client()
    connector._client = client

    offered = connector.discover().targets[0].qualified
    frame = connector.sample(offered, limit=10)

    # A key that happens to start with the bucket's name is not shortened.
    assert offered == client.requested_key == "reports.csv"
    assert frame["month"].tolist() == ["jan"]


def test_objectstore_range_sample_preserves_its_truncation_signal(monkeypatch) -> None:
    class Body(io.BytesIO):
        pass

    class Client:
        def get_object(self, **kwargs):
            return {
                "Body": Body(b"value\n1\n2\n"),
                "ContentRange": "bytes 0-10/200",
            }

    monkeypatch.setattr(settings, "CONNECTOR_SAMPLE_RANGE_BYTES", 11)
    connector = ObjectStoreConnector(ConnectionSpec(name="Reports", kind="objectstore", options={"bucket": "reports"}))
    connector._client = Client()

    frame = connector.sample("jan.csv", limit=10)

    assert frame["value"].tolist() == [1, 2]
    assert frame.attrs["truncated"] is True


def test_objectstore_endpoint_errors_never_echo_url_credentials() -> None:
    connector = ObjectStoreConnector(ConnectionSpec(name="Reports", kind="objectstore", options={"bucket": "reports"}))
    endpoint = "https://alice:TOPSECRET@objects.example.test"

    with pytest.raises(ConnectorError) as caught:
        connector._require_safe_endpoint(endpoint)

    assert "TOPSECRET" not in str(caught.value)
    assert "alice" not in str(caught.value)


def test_connection_api_rejects_credentials_embedded_in_option_urls() -> None:
    try:
        with TestClient(app) as client:
            headers = {"X-Session-Id": client.post("/api/session").json()["session_id"]}
            response = client.post(
                "/api/connections",
                json={
                    "name": "Credential URL",
                    "kind": "objectstore",
                    "options": {
                        "bucket": "reports",
                        "endpoint_url": "https://alice:TOPSECRET@objects.example.test",
                    },
                },
                headers=headers,
            )

            assert response.status_code == 422
            assert "TOPSECRET" not in response.text
            assert "alice" not in response.text
            assert client.get("/api/connections", headers=headers).json()["connections"] == []
    finally:
        session_manager.shutdown()
