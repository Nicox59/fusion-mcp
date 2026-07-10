from __future__ import annotations

import json
import os
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP


DEFAULT_BRIDGE_URL = os.environ.get("FUSION_BRIDGE_URL", "http://127.0.0.1:19851").rstrip("/")
DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("FUSION_BRIDGE_TIMEOUT", "120"))


class FusionBridgeClient:
    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"

        try:
            response = httpx.request(
                method=method,
                url=url,
                json=payload,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Fusion bridge request failed for {method} {url}: {exc}"
            ) from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise RuntimeError(
                f"Fusion bridge returned non-JSON content for {method} {url}."
            ) from exc

        if not isinstance(data, dict):
            raise RuntimeError(f"Fusion bridge returned an unexpected payload for {method} {url}.")

        if data.get("ok", True) is False:
            error_message = data.get("error") or "Fusion bridge reported an unknown error."
            raise RuntimeError(str(error_message))

        return data


def pretty(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=True, sort_keys=True)


client = FusionBridgeClient(
    base_url=DEFAULT_BRIDGE_URL,
    timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
)

mcp = FastMCP(
    name="fusion-mcp",
    instructions=(
        "Use this server to inspect and automate Autodesk Fusion 360 through a local "
        "Fusion add-in bridge. Start with fusion_status when you need context."
    ),
)


@mcp.tool(
    description="Checks whether the local Fusion bridge is reachable."
)
def fusion_ping() -> str:
    return pretty(client.request("GET", "/health"))


@mcp.tool(
    description="Returns general Fusion status, including the active document and active design state."
)
def fusion_status() -> str:
    return pretty(client.request("GET", "/status"))


@mcp.tool(
    description="Lists open Fusion documents and marks which one is active."
)
def fusion_list_documents() -> str:
    return pretty(client.request("GET", "/documents"))


@mcp.tool(
    description="Returns a compact summary of the active Fusion design, root component, bodies, sketches, and units."
)
def fusion_active_design_summary() -> str:
    return pretty(client.request("GET", "/design/summary"))


@mcp.tool(
    description="Lists user parameters from the active Fusion design."
)
def fusion_list_user_parameters() -> str:
    return pretty(client.request("GET", "/parameters"))


@mcp.tool(
    description=(
        "Creates or updates a Fusion user parameter in the active design. "
        "For new parameters, pass units when the expression is ambiguous."
    )
)
def fusion_upsert_user_parameter(
    name: str,
    expression: str,
    units: str = "",
    comment: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/parameters/upsert",
            {
                "name": name,
                "expression": expression,
                "units": units,
                "comment": comment,
            },
        )
    )


@mcp.tool(
    description="Exports the active Fusion design to a STEP file at the provided path."
)
def fusion_export_step(output_path: str, overwrite: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/exports/step",
            {
                "output_path": output_path,
                "overwrite": overwrite,
            },
        )
    )


@mcp.tool(
    description=(
        "Executes Python inside Fusion with access to adsk, app, ui, design, and root. "
        "Assign the value you want returned to a variable named result."
    )
)
def fusion_run_script(script: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/scripts/execute",
            {
                "script": script,
            },
        )
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
