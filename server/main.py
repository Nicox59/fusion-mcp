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
    description="Lists root-component solid bodies with visibility, volume, area, and bounding boxes in centimeters."
)
def fusion_list_bodies() -> str:
    return pretty(client.request("GET", "/bodies"))


@mcp.tool(
    description="Lists faces and edges for a root-component body by index. Use edge indices for fillet/chamfer."
)
def fusion_list_body_topology(body_index: int = 0, max_items: int = 50) -> str:
    return pretty(
        client.request(
            "POST",
            "/bodies/topology",
            {
                "body_index": body_index,
                "max_items": max_items,
            },
        )
    )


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
    description="Creates a centered rectangle sketch on the XY plane. Dimensions are in centimeters."
)
def fusion_create_rectangle_sketch(
    width_cm: float,
    depth_cm: float,
    name: str = "Rectangle sketch",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/rectangle",
            {
                "width_cm": width_cm,
                "depth_cm": depth_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Creates a centered circle sketch on the XY plane. Radius is in centimeters."
)
def fusion_create_circle_sketch(
    radius_cm: float,
    name: str = "Circle sketch",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/circle",
            {
                "radius_cm": radius_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a centered rectangular box on the XY plane. "
        "Numeric dimensions are in centimeters because Fusion's API uses centimeters internally."
    )
)
def fusion_create_box(
    width_cm: float,
    depth_cm: float,
    height_cm: float,
    name: str = "Box",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/geometry/box",
            {
                "width_cm": width_cm,
                "depth_cm": depth_cm,
                "height_cm": height_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a vertical cylinder centered on the XY plane. "
        "Numeric dimensions are in centimeters because Fusion's API uses centimeters internally."
    )
)
def fusion_create_cylinder(
    radius_cm: float,
    height_cm: float,
    name: str = "Cylinder",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/geometry/cylinder",
            {
                "radius_cm": radius_cm,
                "height_cm": height_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Extrudes a profile from a root-component sketch by index. "
        "operation may be new_body, join, cut, or intersect. Distance is in centimeters."
    )
)
def fusion_extrude_profile(
    sketch_index: int,
    distance_cm: float,
    profile_index: int = 0,
    operation: str = "new_body",
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/extrude",
            {
                "sketch_index": sketch_index,
                "profile_index": profile_index,
                "distance_cm": distance_cm,
                "operation": operation,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Cuts a simple vertical circular hole from the XY plane at x/y. Dimensions are in centimeters."
)
def fusion_create_hole(
    diameter_cm: float,
    depth_cm: float,
    x_cm: float = 0.0,
    y_cm: float = 0.0,
    name: str = "Hole",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/hole",
            {
                "diameter_cm": diameter_cm,
                "depth_cm": depth_cm,
                "x_cm": x_cm,
                "y_cm": y_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Adds a constant-radius fillet to body edges by index. Use fusion_list_body_topology first."
)
def fusion_fillet_edges(
    edge_indices: list[int],
    radius_cm: float,
    body_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/fillet",
            {
                "body_index": body_index,
                "edge_indices": edge_indices,
                "radius_cm": radius_cm,
            },
        )
    )


@mcp.tool(
    description="Adds an equal-distance chamfer to body edges by index. Use fusion_list_body_topology first."
)
def fusion_chamfer_edges(
    edge_indices: list[int],
    distance_cm: float,
    body_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/chamfer",
            {
                "body_index": body_index,
                "edge_indices": edge_indices,
                "distance_cm": distance_cm,
            },
        )
    )


@mcp.tool(
    description="Assigns a named Fusion appearance to a root-component body by index."
)
def fusion_set_body_appearance(
    appearance_name: str,
    body_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/appearances/body",
            {
                "body_index": body_index,
                "appearance_name": appearance_name,
            },
        )
    )


@mcp.tool(
    description="Creates a new empty component occurrence under the root component."
)
def fusion_create_component(name: str = "Component") -> str:
    return pretty(
        client.request(
            "POST",
            "/components",
            {
                "name": name,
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
    description="Exports the root component of the active Fusion design to an STL file."
)
def fusion_export_stl(output_path: str, overwrite: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/exports/stl",
            {
                "output_path": output_path,
                "overwrite": overwrite,
            },
        )
    )


@mcp.tool(
    description="Imports a STEP file into the active Fusion document."
)
def fusion_import_step(input_path: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/imports/step",
            {
                "input_path": input_path,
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
