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

    def json(self) -> dict[str, bool]:
        return {"ok": True}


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


if __name__ == "__main__":
    unittest.main()
