from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from server.main import FusionBridgeClient, load_auth_token


class FakeResponse:
    is_error = False
    reason_phrase = "OK"

    def __init__(self, payload: dict[str, object] | None = None) -> None:
        self.payload = payload or {"ok": True}

    def json(self) -> dict[str, object]:
        return self.payload


class AuthenticationTests(unittest.TestCase):
    def test_loads_token_from_credentials_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            credentials_path = Path(directory) / "credentials.json"
            credentials_path.write_text(
                json.dumps({"schemaVersion": 1, "token": "a" * 64}),
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"FUSION_MCP_CREDENTIALS_FILE": str(credentials_path)},
                clear=False,
            ), patch.dict(os.environ, {"FUSION_MCP_TOKEN": ""}, clear=False):
                self.assertEqual(load_auth_token(), "a" * 64)

    def test_environment_token_overrides_credentials_file(self) -> None:
        with patch.dict(os.environ, {"FUSION_MCP_TOKEN": "b" * 64}, clear=False):
            self.assertEqual(load_auth_token(), "b" * 64)

    def test_rejects_invalid_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            credentials_path = Path(directory) / "credentials.json"
            credentials_path.write_text(json.dumps({"token": "short"}), encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "FUSION_MCP_CREDENTIALS_FILE": str(credentials_path),
                    "FUSION_MCP_TOKEN": "",
                },
                clear=False,
            ):
                with self.assertRaisesRegex(RuntimeError, "credentials are invalid"):
                    load_auth_token()

    def test_client_sends_bearer_token(self) -> None:
        client = FusionBridgeClient("http://127.0.0.1:19851", 5)
        with patch.dict(os.environ, {"FUSION_MCP_TOKEN": "c" * 64}, clear=False), patch(
            "server.main.httpx.request",
            return_value=FakeResponse(),
        ) as request:
            self.assertEqual(client.request("GET", "/health"), {"ok": True})
        self.assertEqual(request.call_args.kwargs["headers"], {"Authorization": f"Bearer {'c' * 64}"})

    def test_client_rejects_bridge_without_protocol_version(self) -> None:
        client = FusionBridgeClient("http://127.0.0.1:19851", 5)
        health = FakeResponse({"ok": True, "bridge": {"version": "0.8.7"}})
        with patch.dict(os.environ, {"FUSION_MCP_TOKEN": "d" * 64}, clear=False), patch(
            "server.main.httpx.request",
            return_value=health,
        ):
            with self.assertRaisesRegex(RuntimeError, "missing protocolVersion"):
                client.request("GET", "/status")

    def test_client_allows_compatible_bridge_after_preflight(self) -> None:
        client = FusionBridgeClient("http://127.0.0.1:19851", 5)
        health = FakeResponse({"ok": True, "bridge": {"version": "0.8.8", "protocolVersion": 1}})
        status = FakeResponse({"ok": True, "status": "ready"})
        with patch.dict(os.environ, {"FUSION_MCP_TOKEN": "e" * 64}, clear=False), patch(
            "server.main.httpx.request",
            side_effect=[health, status],
        ) as request:
            self.assertEqual(client.request("GET", "/status"), {"ok": True, "status": "ready"})
        self.assertEqual(request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
