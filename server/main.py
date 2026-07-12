from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP


DEFAULT_BRIDGE_URL = os.environ.get("FUSION_BRIDGE_URL", "http://127.0.0.1:19851").rstrip("/")
DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("FUSION_BRIDGE_TIMEOUT", "120"))
EXPECTED_BRIDGE_PROTOCOL_VERSION = 1
MINIMUM_BRIDGE_VERSION = "0.8.8"


def parse_semver(version: str) -> tuple[int, int, int]:
    parts = version.split(".")
    numbers = []
    for part in parts[:3]:
        digits = ""
        for character in part:
            if character.isdigit():
                digits += character
            else:
                break
        numbers.append(int(digits or "0"))
    while len(numbers) < 3:
        numbers.append(0)
    return tuple(numbers)  # type: ignore[return-value]


def default_credentials_file() -> Path:
    configured = os.environ.get("FUSION_MCP_CREDENTIALS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "FusionMCP" / "credentials.json"
    return Path.home() / ".fusion-mcp" / "credentials.json"


def load_auth_token() -> str:
    environment_token = os.environ.get("FUSION_MCP_TOKEN", "").strip()
    if environment_token:
        return environment_token
    credentials_path = default_credentials_file()
    try:
        with credentials_path.open("r", encoding="utf-8-sig") as credentials_file:
            credentials = json.load(credentials_file)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            "Fusion MCP credentials are unavailable. Re-run scripts/install-fusion-mcp.ps1, "
            f"then restart Codex and Fusion. Expected credentials file: {credentials_path}"
        ) from exc
    token = credentials.get("token", "") if isinstance(credentials, dict) else ""
    if not isinstance(token, str) or len(token.strip()) < 32:
        raise RuntimeError(
            f"Fusion MCP credentials are invalid: {credentials_path}. Re-run the installer to repair them."
        )
    return token.strip()


class FusionBridgeClient:
    def __init__(self, base_url: str, timeout_seconds: float) -> None:
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self._compatibility_checked = False

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        if path not in {"/health", "/bridge/reload"}:
            self.ensure_compatible()

        url = f"{self.base_url}{path}"

        try:
            response = httpx.request(
                method=method,
                url=url,
                json=payload,
                headers={"Authorization": f"Bearer {load_auth_token()}"},
                timeout=self.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.RequestError):
                raise RuntimeError(
                    "Fusion bridge is not reachable. Open Fusion 360 and run the FusionCodexBridge add-in "
                    f"from Utilities > Add-Ins > Scripts and Add-Ins. Connection detail: {exc}"
                ) from exc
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

        if response.is_error:
            error_message = data.get("error") or response.reason_phrase or f"HTTP {response.status_code}"
            raise RuntimeError(f"Fusion rejected {method} {path}: {error_message}")

        if data.get("ok", True) is False:
            error_message = data.get("error") or "Fusion bridge reported an unknown error."
            raise RuntimeError(str(error_message))

        if path == "/bridge/reload":
            self.reset_compatibility_check()

        return data

    def ensure_compatible(self) -> None:
        if self._compatibility_checked:
            return

        health = self.request("GET", "/health")
        bridge = health.get("bridge", {})
        if not isinstance(bridge, dict):
            raise RuntimeError("Fusion bridge /health response did not include bridge metadata.")

        bridge_version = str(bridge.get("version", "")).strip()
        protocol_version = bridge.get("protocolVersion")
        if protocol_version is None:
            raise RuntimeError(
                "Fusion bridge is missing protocolVersion. Re-run scripts/install-fusion-mcp.ps1, "
                "restart or reopen Fusion, and confirm fusion_ping reports the installed bridge."
            )
        try:
            protocol_number = int(protocol_version)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Fusion bridge returned an invalid protocolVersion: {protocol_version!r}.") from exc

        if protocol_number != EXPECTED_BRIDGE_PROTOCOL_VERSION:
            raise RuntimeError(
                "Fusion bridge protocol is incompatible with this MCP server. "
                f"Expected {EXPECTED_BRIDGE_PROTOCOL_VERSION}, got {protocol_number}. "
                "Re-run scripts/install-fusion-mcp.ps1 and reload FusionCodexBridge."
            )

        if not bridge_version or parse_semver(bridge_version) < parse_semver(MINIMUM_BRIDGE_VERSION):
            raise RuntimeError(
                "Fusion bridge version is older than this MCP server expects. "
                f"Expected >= {MINIMUM_BRIDGE_VERSION}, got {bridge_version or 'unknown'}. "
                "Re-run scripts/install-fusion-mcp.ps1 and reload FusionCodexBridge."
            )

        self._compatibility_checked = True

    def reset_compatibility_check(self) -> None:
        self._compatibility_checked = False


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
    description="Schedules a restart of the FusionCodexBridge add-in so installed source changes are loaded."
)
def fusion_reload_bridge(delay_seconds: float = 0.75) -> str:
    return pretty(client.request("POST", "/bridge/reload", {"delay_seconds": delay_seconds}))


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
    description="Lists all model and user parameters from the active Fusion design."
)
def fusion_list_all_parameters(max_items: int = 500) -> str:
    return pretty(
        client.request(
            "POST",
            "/parameters/all",
            {"max_items": max_items},
        )
    )


@mcp.tool(
    description=(
        "Finds bodies, sketches, components, and custom construction planes by name. "
        "Use match_mode exact, contains, or fuzzy; returned indices can be passed to other tools."
    )
)
def fusion_find_entities(
    query: str,
    entity_type: str = "all",
    match_mode: str = "contains",
    max_items: int = 50,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/entities/find",
            {
                "query": query,
                "entity_type": entity_type,
                "match_mode": match_mode,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(
    description="Resolves a Fusion entityToken and reports the current entity type, name, and root selector when available."
)
def fusion_resolve_entity_token(entity_token: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/entities/resolve-token",
            {"entity_token": entity_token},
        )
    )


@mcp.tool(
    description="Lists root-component solid bodies with visibility, volume, area, and bounding boxes in centimeters."
)
def fusion_list_bodies() -> str:
    return pretty(client.request("GET", "/bodies"))


@mcp.tool(description="Lists open B-Rep surface bodies in the root component.")
def fusion_list_surface_bodies() -> str:
    return pretty(client.request("GET", "/surfaces"))


@mcp.tool(description="Lists mesh bodies in the root component with mesh statistics and visibility.")
def fusion_list_mesh_bodies() -> str:
    return pretty(client.request("GET", "/meshes"))


@mcp.tool(
    description=(
        "Reports basic 3D-printability checks for visible root B-Rep and mesh bodies: "
        "closed solid/mesh state, positive volume, and blocking issues."
    )
)
def fusion_printability_report(min_volume_cm3: float = 0.001, include_hidden: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/printability/report",
            {
                "min_volume_cm3": min_volume_cm3,
                "include_hidden": include_hidden,
            },
        )
    )


@mcp.tool(
    description="Lists root-component sketches with names, visibility, and profile counts."
)
def fusion_list_sketches() -> str:
    return pretty(client.request("GET", "/sketches"))


@mcp.tool(
    description="Lists sketch curves for a root-component sketch by index."
)
def fusion_list_sketch_curves(sketch_index: int = 0, max_items: int = 100) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/curves",
            {
                "sketch_index": sketch_index,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(
    description=(
        "Lists extrudable profiles for a root-component sketch, including area, centroid, bounding box, "
        "and loop counts. Use these indexes as profile_indices for SVG/logo helpers."
    )
)
def fusion_list_sketch_profiles(sketch_index: int = 0, max_items: int = 200) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/profiles",
            {
                "sketch_index": sketch_index,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(
    description="Lists points, geometric constraints, and dimensions for a root-component sketch."
)
def fusion_inspect_sketch(sketch_index: int = 0, max_items: int = 200) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/inspect",
            {"sketch_index": sketch_index, "max_items": max_items},
        )
    )


@mcp.tool(
    description="Lists root-component occurrences and basic component details."
)
def fusion_list_components() -> str:
    return pretty(client.request("GET", "/components"))


@mcp.tool(
    description="Lists origin planes and custom construction planes in the root component."
)
def fusion_list_construction_planes() -> str:
    return pretty(client.request("GET", "/construction-planes"))


@mcp.tool(
    description="Lists origin and custom construction axes, points, and planes in the root component."
)
def fusion_list_construction_geometry() -> str:
    return pretty(client.request("GET", "/construction-geometry"))


@mcp.tool(
    description="Lists available Fusion appearance names. Use library_name to narrow the results."
)
def fusion_list_available_appearances(max_items: int = 100, library_name: str = "") -> str:
    return pretty(
        client.request(
            "POST",
            "/appearances/list",
            {
                "max_items": max_items,
                "library_name": library_name,
            },
        )
    )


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
    description=(
        "Creates a centered rectangle sketch on an origin plane or custom construction plane. "
        "Dimensions are in centimeters."
    )
)
def fusion_create_rectangle_sketch(
    width_cm: float,
    depth_cm: float,
    name: str = "Rectangle sketch",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/rectangle",
            {
                "width_cm": width_cm,
                "depth_cm": depth_cm,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description="Deletes a user parameter by name when Fusion reports that it is deletable."
)
def fusion_delete_user_parameter(name: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/parameters/delete",
            {"name": name},
        )
    )


@mcp.tool(
    description=(
        "Creates a centered circle sketch on an origin plane or custom construction plane. "
        "Radius is in centimeters."
    )
)
def fusion_create_circle_sketch(
    radius_cm: float,
    name: str = "Circle sketch",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/circle",
            {
                "radius_cm": radius_cm,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a line sketch on an origin plane or custom construction plane. "
        "Coordinates are in centimeters."
    )
)
def fusion_create_line_sketch(
    start_x_cm: float,
    start_y_cm: float,
    end_x_cm: float,
    end_y_cm: float,
    name: str = "Line sketch",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/line",
            {
                "start_x_cm": start_x_cm,
                "start_y_cm": start_y_cm,
                "end_x_cm": end_x_cm,
                "end_y_cm": end_y_cm,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a three-point arc sketch on an origin plane or custom construction plane. "
        "Coordinates are in centimeters."
    )
)
def fusion_create_arc_sketch(
    start_x_cm: float,
    start_y_cm: float,
    mid_x_cm: float,
    mid_y_cm: float,
    end_x_cm: float,
    end_y_cm: float,
    name: str = "Arc sketch",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/arc",
            {
                "start_x_cm": start_x_cm,
                "start_y_cm": start_y_cm,
                "mid_x_cm": mid_x_cm,
                "mid_y_cm": mid_y_cm,
                "end_x_cm": end_x_cm,
                "end_y_cm": end_y_cm,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a polyline sketch from a list of [x, y] points on an origin plane or custom construction plane. "
        "Coordinates are in centimeters."
    )
)
def fusion_create_polyline_sketch(
    points_cm: list[list[float]],
    is_closed: bool = False,
    name: str = "Polyline sketch",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/polyline",
            {
                "points_cm": points_cm,
                "is_closed": is_closed,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description="Creates a regular polygon sketch. Radius and center coordinates are in centimeters."
)
def fusion_create_polygon_sketch(
    sides: int,
    radius_cm: float,
    name: str = "Polygon sketch",
    center_x_cm: float = 0.0,
    center_y_cm: float = 0.0,
    rotation_deg: float = 0.0,
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/polygon",
            {
                "sides": sides,
                "radius_cm": radius_cm,
                "name": name,
                "center_x_cm": center_x_cm,
                "center_y_cm": center_y_cm,
                "rotation_deg": rotation_deg,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description="Creates a centered slot sketch. Overall length, width, and center coordinates are in centimeters."
)
def fusion_create_slot_sketch(
    length_cm: float,
    width_cm: float,
    name: str = "Slot sketch",
    center_x_cm: float = 0.0,
    center_y_cm: float = 0.0,
    angle_deg: float = 0.0,
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/slot",
            {
                "length_cm": length_cm,
                "width_cm": width_cm,
                "name": name,
                "center_x_cm": center_x_cm,
                "center_y_cm": center_y_cm,
                "angle_deg": angle_deg,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(
    description="Offsets selected connected curves inside an existing sketch. Distances are in centimeters."
)
def fusion_offset_sketch_curves(
    curve_indices: list[int],
    offset_cm: float,
    sketch_index: int = 0,
    direction_x_cm: float = 0.0,
    direction_y_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/offset",
            {
                "sketch_index": sketch_index,
                "curve_indices": curve_indices,
                "offset_cm": offset_cm,
                "direction_x_cm": direction_x_cm,
                "direction_y_cm": direction_y_cm,
            },
        )
    )


@mcp.tool(
    description=(
        "Adds a geometric constraint to sketch curves. Supported types: horizontal, vertical, parallel, "
        "perpendicular, equal, tangent, concentric, and collinear. Two-curve types require secondary_curve_index."
    )
)
def fusion_add_sketch_constraint(
    constraint_type: str,
    primary_curve_index: int,
    sketch_index: int = 0,
    secondary_curve_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/constraints/add",
            {
                "sketch_index": sketch_index,
                "constraint_type": constraint_type,
                "primary_curve_index": primary_curve_index,
                "secondary_curve_index": secondary_curve_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Adds a driving dimension to a sketch curve and sets its Fusion expression. "
        "Supported types: line_length, diameter, and radius."
    )
)
def fusion_add_sketch_dimension(
    dimension_type: str,
    curve_index: int,
    expression: str,
    sketch_index: int = 0,
    text_x_cm: float = 1.0,
    text_y_cm: float = 1.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/dimensions/add",
            {
                "sketch_index": sketch_index,
                "dimension_type": dimension_type,
                "curve_index": curve_index,
                "expression": expression,
                "text_x_cm": text_x_cm,
                "text_y_cm": text_y_cm,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates an offset construction plane from an origin plane or a custom construction plane. "
        "Distances are in centimeters."
    )
)
def fusion_create_offset_construction_plane(
    offset_cm: float,
    name: str = "Offset plane",
    reference_plane_name: str = "xy",
    reference_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/offset",
            {
                "offset_cm": offset_cm,
                "name": name,
                "reference_plane_name": reference_plane_name,
                "reference_plane_index": reference_plane_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a construction plane at the midpoint between two origin or custom construction planes. "
        "Use index -1 to select an origin plane by name."
    )
)
def fusion_create_midplane(
    name: str = "Midplane",
    first_plane_name: str = "xy",
    first_plane_index: int = -1,
    second_plane_name: str = "xy",
    second_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/midplane",
            {
                "name": name,
                "first_plane_name": first_plane_name,
                "first_plane_index": first_plane_index,
                "second_plane_name": second_plane_name,
                "second_plane_index": second_plane_index,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a construction plane through an origin axis at an angle from an origin or custom plane. "
        "The selected axis must lie on the reference plane."
    )
)
def fusion_create_angled_construction_plane(
    angle_deg: float,
    name: str = "Angled plane",
    axis_name: str = "x",
    reference_plane_name: str = "xy",
    reference_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/angle",
            {
                "angle_deg": angle_deg,
                "name": name,
                "axis_name": axis_name,
                "reference_plane_name": reference_plane_name,
                "reference_plane_index": reference_plane_index,
            },
        )
    )


@mcp.tool(
    description="Creates a parametric construction point attached to a point in an existing root sketch."
)
def fusion_create_construction_point_from_sketch_point(
    sketch_index: int,
    sketch_point_index: int,
    name: str = "Construction point",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-points/from-sketch-point",
            {
                "sketch_index": sketch_index,
                "sketch_point_index": sketch_point_index,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Creates a parametric construction axis through two points in an existing root sketch."
)
def fusion_create_construction_axis_by_two_points(
    sketch_index: int,
    first_point_index: int,
    second_point_index: int,
    name: str = "Construction axis",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-axes/two-points",
            {
                "sketch_index": sketch_index,
                "first_point_index": first_point_index,
                "second_point_index": second_point_index,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Creates a parametric construction plane through three non-collinear points in an existing sketch."
)
def fusion_create_construction_plane_by_three_points(
    sketch_index: int,
    point_indices: list[int],
    name: str = "Three point plane",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/three-points",
            {
                "sketch_index": sketch_index,
                "point_indices": point_indices,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Renames a custom construction axis or point. entity_type must be axis or point."
)
def fusion_rename_construction_entity(entity_type: str, index: int, name: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-geometry/rename",
            {"entity_type": entity_type, "index": index, "name": name},
        )
    )


@mcp.tool(
    description="Deletes a custom construction axis or point. entity_type must be axis or point."
)
def fusion_delete_construction_entity(entity_type: str, index: int) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-geometry/delete",
            {"entity_type": entity_type, "index": index},
        )
    )


@mcp.tool(
    description=(
        "Revolves a sketch profile around the X, Y, or Z origin axis. "
        "Angle is specified in degrees."
    )
)
def fusion_revolve_profile(
    sketch_index: int,
    angle_deg: float = 360.0,
    profile_index: int = 0,
    axis_name: str = "y",
    operation: str = "new_body",
    is_symmetric: bool = False,
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/revolve",
            {
                "sketch_index": sketch_index,
                "profile_index": profile_index,
                "axis_name": axis_name,
                "angle_deg": angle_deg,
                "operation": operation,
                "is_symmetric": is_symmetric,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Sweeps a profile from one sketch along a path curve from another sketch. "
        "operation may be new_body, join, cut, or intersect."
    )
)
def fusion_sweep_profile(
    profile_sketch_index: int,
    path_sketch_index: int,
    profile_index: int = 0,
    path_curve_index: int = 0,
    operation: str = "new_body",
    is_chain: bool = True,
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/sweep",
            {
                "profile_sketch_index": profile_sketch_index,
                "profile_index": profile_index,
                "path_sketch_index": path_sketch_index,
                "path_curve_index": path_curve_index,
                "operation": operation,
                "is_chain": is_chain,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a loft through profiles from two or more sketches. "
        "operation may be new_body, join, cut, or intersect."
    )
)
def fusion_loft_profiles(
    sketch_indices: list[int],
    profile_indices: list[int] | None = None,
    operation: str = "new_body",
    is_closed: bool = False,
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/loft",
            {
                "sketch_indices": sketch_indices,
                "profile_indices": profile_indices or [],
                "operation": operation,
                "is_closed": is_closed,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Uniformly scales one or more root-component bodies around the root origin point."
)
def fusion_scale_bodies(
    body_indices: list[int],
    scale_factor: float,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/scale",
            {
                "body_indices": body_indices,
                "scale_factor": scale_factor,
            },
        )
    )


@mcp.tool(
    description=(
        "Splits one or more root-component bodies using an origin plane or a custom construction plane. "
        "Use construction_plane_index for a custom plane, otherwise choose plane_name from xy, xz, or yz."
    )
)
def fusion_split_body(
    body_indices: list[int],
    plane_name: str = "xy",
    construction_plane_index: int = -1,
    is_splitting_tool_extended: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/split-body",
            {
                "body_indices": body_indices,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
                "is_splitting_tool_extended": is_splitting_tool_extended,
            },
        )
    )


@mcp.tool(
    description=(
        "Applies a draft angle to selected faces of a root-component body. "
        "Use fusion_list_body_topology first to find face indices."
    )
)
def fusion_draft_faces(
    face_indices: list[int],
    angle_deg: float,
    body_index: int = 0,
    plane_name: str = "xy",
    construction_plane_index: int = -1,
    is_tangent_chain: bool = True,
    is_direction_flipped: bool = False,
    is_symmetric: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/draft",
            {
                "body_index": body_index,
                "face_indices": face_indices,
                "angle_deg": angle_deg,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
                "is_tangent_chain": is_tangent_chain,
                "is_direction_flipped": is_direction_flipped,
                "is_symmetric": is_symmetric,
            },
        )
    )


@mcp.tool(
    description=(
        "Applies a standard straight thread to cylindrical faces. Thread data can be supplied explicitly or "
        "recommended automatically from the first selected face diameter."
    )
)
def fusion_thread_faces(
    face_indices: list[int],
    body_index: int = 0,
    is_internal: bool = False,
    thread_type: str = "",
    thread_designation: str = "",
    thread_class: str = "",
    is_modeled: bool = False,
    is_full_length: bool = True,
    is_right_handed: bool = True,
    thread_length_cm: float = 0.0,
    thread_offset_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/thread",
            {
                "body_index": body_index,
                "face_indices": face_indices,
                "is_internal": is_internal,
                "thread_type": thread_type,
                "thread_designation": thread_designation,
                "thread_class": thread_class,
                "is_modeled": is_modeled,
                "is_full_length": is_full_length,
                "is_right_handed": is_right_handed,
                "thread_length_cm": thread_length_cm,
                "thread_offset_cm": thread_offset_cm,
            },
        )
    )


@mcp.tool(
    description="Thickens selected faces. thickness_cm uses Fusion centimeters and operation may be new_body, join, cut, or intersect."
)
def fusion_thicken_faces(
    face_indices: list[int],
    thickness_cm: float,
    body_index: int = 0,
    operation: str = "new_body",
    is_symmetric: bool = False,
    is_chain_selection: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/thicken",
            {
                "body_index": body_index,
                "face_indices": face_indices,
                "thickness_cm": thickness_cm,
                "operation": operation,
                "is_symmetric": is_symmetric,
                "is_chain_selection": is_chain_selection,
            },
        )
    )


@mcp.tool(
    description="Replaces selected faces on one body with a target face from another body."
)
def fusion_replace_faces(
    source_face_indices: list[int],
    target_face_index: int,
    source_body_index: int = 0,
    target_body_index: int = 1,
    is_tangent_chain: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/replace-face",
            {
                "source_body_index": source_body_index,
                "source_face_indices": source_face_indices,
                "target_body_index": target_body_index,
                "target_face_index": target_face_index,
                "is_tangent_chain": is_tangent_chain,
            },
        )
    )


@mcp.tool(description="Creates a patch surface from a closed root-sketch profile.")
def fusion_patch_profile(sketch_index: int, profile_index: int = 0, name: str = "") -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/patch",
            {"sketch_index": sketch_index, "profile_index": profile_index, "name": name},
        )
    )


@mcp.tool(description="Stitches selected root surface bodies using a tolerance in centimeters.")
def fusion_stitch_surface_bodies(body_indices: list[int], tolerance_cm: float = 0.001) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/stitch",
            {"body_indices": body_indices, "tolerance_cm": tolerance_cm},
        )
    )


@mcp.tool(description="Unstitches selected faces from a root B-Rep body.")
def fusion_unstitch_faces(
    face_indices: list[int],
    body_index: int = 0,
    is_chain_selection: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/unstitch",
            {
                "body_index": body_index,
                "face_indices": face_indices,
                "is_chain_selection": is_chain_selection,
            },
        )
    )


@mcp.tool(description="Extends open edges of a surface body. extend_type may be natural, tangent, or perpendicular.")
def fusion_extend_surface_edges(
    edge_indices: list[int],
    distance_cm: float,
    body_index: int = 0,
    extend_type: str = "natural",
    is_chain_selection: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/extend",
            {
                "body_index": body_index,
                "edge_indices": edge_indices,
                "distance_cm": distance_cm,
                "extend_type": extend_type,
                "is_chain_selection": is_chain_selection,
            },
        )
    )


@mcp.tool(
    description="Creates a ruled surface from a sketch profile. ruled_type may be normal, tangent, or direction."
)
def fusion_create_ruled_surface(
    sketch_index: int,
    distance_cm: float,
    profile_index: int = 0,
    angle_deg: float = 0.0,
    ruled_type: str = "normal",
    direction_axis_name: str = "z",
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/ruled",
            {
                "sketch_index": sketch_index,
                "profile_index": profile_index,
                "distance_cm": distance_cm,
                "angle_deg": angle_deg,
                "ruled_type": ruled_type,
                "direction_axis_name": direction_axis_name,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Untrims selected faces of an open surface body. loop_type may be all, internal, or external."
)
def fusion_untrim_surface_faces(
    face_indices: list[int],
    body_index: int = 0,
    loop_type: str = "all",
    extension_distance_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/untrim",
            {
                "body_index": body_index,
                "face_indices": face_indices,
                "loop_type": loop_type,
                "extension_distance_cm": extension_distance_cm,
            },
        )
    )


@mcp.tool(
    description=(
        "Trims intersected surfaces using another surface body as the trim tool. "
        "Select one or more cell indices returned in the error/context response from Fusion."
    )
)
def fusion_trim_surfaces(trim_tool_body_index: int, selected_cell_indices: list[int]) -> str:
    return pretty(
        client.request(
            "POST",
            "/surfaces/trim",
            {
                "trim_tool_body_index": trim_tool_body_index,
                "selected_cell_indices": selected_cell_indices,
            },
        )
    )


@mcp.tool(description="Renames a root mesh body by index.")
def fusion_rename_mesh_body(name: str, mesh_index: int = 0) -> str:
    return pretty(client.request("POST", "/meshes/rename", {"mesh_index": mesh_index, "name": name}))


@mcp.tool(description="Shows or hides a root mesh body by index.")
def fusion_set_mesh_body_visibility(is_visible: bool, mesh_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/visibility",
            {"mesh_index": mesh_index, "is_visible": is_visible},
        )
    )


@mcp.tool(description="Assigns a named Fusion appearance to a root mesh body by index.")
def fusion_set_mesh_body_appearance(appearance_name: str, mesh_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/appearance",
            {"mesh_index": mesh_index, "appearance_name": appearance_name},
        )
    )


@mcp.tool(description="Deletes a root mesh body by index.")
def fusion_delete_mesh_body(mesh_index: int = 0) -> str:
    return pretty(client.request("POST", "/meshes/delete", {"mesh_index": mesh_index}))


@mcp.tool(description="Imports an STL, OBJ, or 3MF file as one or more mesh bodies. units may be mm, cm, m, in, or ft.")
def fusion_import_mesh(input_path: str, units: str = "mm") -> str:
    return pretty(client.request("POST", "/meshes/import", {"input_path": input_path, "units": units}))


@mcp.tool(description="PREVIEW API: converts a mesh body to B-Rep using faceted, prismatic, or organic conversion.")
def fusion_convert_mesh_to_brep(mesh_indices: list[int], method: str = "faceted") -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/convert",
            {"mesh_indices": mesh_indices, "method": method},
        )
    )


@mcp.tool(description="PREVIEW API: reduces a mesh to a percentage of its current face count.")
def fusion_reduce_mesh(mesh_index: int = 0, proportion_percent: float = 50.0, method: str = "adaptive") -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/reduce",
            {"mesh_index": mesh_index, "proportion_percent": proportion_percent, "method": method},
        )
    )


@mcp.tool(
    description="PREVIEW API: repairs a mesh. repair_type may be close_holes, stitch_remove, wrap, rebuild, or one_touch."
)
def fusion_repair_mesh(mesh_index: int = 0, repair_type: str = "one_touch", density: int = 128) -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/repair",
            {"mesh_index": mesh_index, "repair_type": repair_type, "density": density},
        )
    )


@mcp.tool(description="PREVIEW API: combines one target mesh body with one or more tool mesh bodies.")
def fusion_combine_mesh_bodies(target_mesh_index: int, tool_mesh_indices: list[int]) -> str:
    return pretty(
        client.request(
            "POST",
            "/meshes/combine",
            {"target_mesh_index": target_mesh_index, "tool_mesh_indices": tool_mesh_indices},
        )
    )


@mcp.tool(description="Lists design and library sheet-metal rules and the active root-component rule.")
def fusion_list_sheet_metal_rules(max_items: int = 200) -> str:
    return pretty(client.request("POST", "/sheet-metal/rules/list", {"max_items": max_items}))


@mcp.tool(
    description="Copies a library sheet-metal rule into the design and optionally edits thickness, bend radius, and K factor."
)
def fusion_create_sheet_metal_rule(
    name: str,
    library_rule_index: int = 0,
    thickness_expression: str = "",
    bend_radius_expression: str = "",
    k_factor: float = -1.0,
    activate: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sheet-metal/rules/create",
            {
                "name": name,
                "library_rule_index": library_rule_index,
                "thickness_expression": thickness_expression,
                "bend_radius_expression": bend_radius_expression,
                "k_factor": k_factor,
                "activate": activate,
            },
        )
    )


@mcp.tool(description="Activates a design sheet-metal rule on the root component.")
def fusion_activate_sheet_metal_rule(rule_index: int = 0) -> str:
    return pretty(client.request("POST", "/sheet-metal/rules/activate", {"rule_index": rule_index}))


@mcp.tool(description="Creates an open hem on a sheet-metal body edge. Distances are in centimeters.")
def fusion_create_open_hem(
    edge_index: int,
    length_cm: float,
    gap_cm: float,
    body_index: int = 0,
    is_flipped: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sheet-metal/hem/open",
            {
                "body_index": body_index,
                "edge_index": edge_index,
                "length_cm": length_cm,
                "gap_cm": gap_cm,
                "is_flipped": is_flipped,
            },
        )
    )


@mcp.tool(description="Creates a rip along an edge of a sheet-metal body. Gap is in centimeters.")
def fusion_create_sheet_metal_rip(edge_index: int, gap_cm: float, body_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/sheet-metal/rip",
            {"body_index": body_index, "edge_index": edge_index, "gap_cm": gap_cm},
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
    description="Creates a rectangular plate and cuts circular through-holes at the supplied [x, y] centers. All values are centimeters."
)
def fusion_create_plate_with_holes(
    width_cm: float,
    depth_cm: float,
    height_cm: float,
    hole_diameter_cm: float,
    hole_centers_cm: list[list[float]],
    name: str = "Plate",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/helpers/plate-with-holes",
            {
                "width_cm": width_cm,
                "depth_cm": depth_cm,
                "height_cm": height_cm,
                "hole_diameter_cm": hole_diameter_cm,
                "hole_centers_cm": hole_centers_cm,
                "name": name,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a solid rectangular plate, imports an SVG on its top face, and extrudes SVG profiles "
        "as raised relief, separate relief bodies, or cuts. All dimensions are centimeters."
    )
)
def fusion_create_printable_svg_plate(
    input_path: str,
    plate_width_cm: float = 20.0,
    plate_depth_cm: float = 10.0,
    plate_thickness_cm: float = 0.3,
    feature_height_cm: float = 0.08,
    mode: str = "raised_join",
    svg_scale: float = 1.0,
    svg_x_cm: float = 0.0,
    svg_y_cm: float = 0.0,
    profile_indices: list[int] | None = None,
    profile_selection: str = "all",
    min_profile_area_cm2: float = 0.0,
    max_profiles: int = 200,
    name: str = "Printable SVG Plate",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/helpers/printable-svg-plate",
            {
                "input_path": input_path,
                "plate_width_cm": plate_width_cm,
                "plate_depth_cm": plate_depth_cm,
                "plate_thickness_cm": plate_thickness_cm,
                "feature_height_cm": feature_height_cm,
                "mode": mode,
                "svg_scale": svg_scale,
                "svg_x_cm": svg_x_cm,
                "svg_y_cm": svg_y_cm,
                "profile_indices": profile_indices,
                "profile_selection": profile_selection,
                "min_profile_area_cm2": min_profile_area_cm2,
                "max_profiles": max_profiles,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Combines a target body with one or more tool bodies using join, cut, or intersect."
)
def fusion_combine_bodies(
    target_body_index: int,
    tool_body_indices: list[int],
    operation: str = "join",
    keep_tool_bodies: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/combine",
            {
                "target_body_index": target_body_index,
                "tool_body_indices": tool_body_indices,
                "operation": operation,
                "keep_tool_bodies": keep_tool_bodies,
            },
        )
    )


@mcp.tool(
    description=(
        "Shells a body by index. Use remove_face_indices to open selected faces; "
        "otherwise the body is shelled as a closed volume."
    )
)
def fusion_shell_body(
    body_index: int = 0,
    inside_thickness_cm: float = 0.0,
    outside_thickness_cm: float = 0.0,
    remove_face_indices: list[int] | None = None,
    is_tangent_chain: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/shell",
            {
                "body_index": body_index,
                "inside_thickness_cm": inside_thickness_cm,
                "outside_thickness_cm": outside_thickness_cm,
                "remove_face_indices": remove_face_indices or [],
                "is_tangent_chain": is_tangent_chain,
            },
        )
    )


@mcp.tool(
    description="Mirrors one or more root-component bodies across the XY, XZ, or YZ origin plane."
)
def fusion_mirror_bodies(
    body_indices: list[int],
    plane_name: str = "yz",
    is_combine: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/mirror",
            {
                "body_indices": body_indices,
                "plane_name": plane_name,
                "is_combine": is_combine,
            },
        )
    )


@mcp.tool(
    description=(
        "Creates a rectangular pattern of one or more root-component bodies using the X, Y, or Z origin axes."
    )
)
def fusion_rectangular_pattern_bodies(
    body_indices: list[int],
    direction_one_axis: str,
    quantity_one: int,
    distance_one_cm: float,
    distance_type: str = "spacing",
    direction_two_axis: str = "",
    quantity_two: int = 1,
    distance_two_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/pattern/rectangular",
            {
                "body_indices": body_indices,
                "direction_one_axis": direction_one_axis,
                "quantity_one": quantity_one,
                "distance_one_cm": distance_one_cm,
                "distance_type": distance_type,
                "direction_two_axis": direction_two_axis,
                "quantity_two": quantity_two,
                "distance_two_cm": distance_two_cm,
            },
        )
    )


@mcp.tool(
    description="Creates a circular pattern of one or more root-component bodies around the X, Y, or Z origin axis."
)
def fusion_circular_pattern_bodies(
    body_indices: list[int],
    quantity: int,
    total_angle_deg: float = 360.0,
    axis_name: str = "z",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/pattern/circular",
            {
                "body_indices": body_indices,
                "quantity": quantity,
                "total_angle_deg": total_angle_deg,
                "axis_name": axis_name,
            },
        )
    )


@mcp.tool(
    description="Translates one or more root-component bodies by X, Y, and Z distances in centimeters."
)
def fusion_translate_bodies(
    body_indices: list[int],
    x_cm: float = 0.0,
    y_cm: float = 0.0,
    z_cm: float = 0.0,
    is_design_space: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/move/translate",
            {
                "body_indices": body_indices,
                "x_cm": x_cm,
                "y_cm": y_cm,
                "z_cm": z_cm,
                "is_design_space": is_design_space,
            },
        )
    )


@mcp.tool(
    description="Rotates one or more root-component bodies around the X, Y, or Z origin axis. Angle is specified in degrees."
)
def fusion_rotate_bodies(
    body_indices: list[int],
    angle_deg: float,
    axis_name: str = "z",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/features/move/rotate",
            {
                "body_indices": body_indices,
                "angle_deg": angle_deg,
                "axis_name": axis_name,
            },
        )
    )


@mcp.tool(
    description="Renames a root-component sketch by index."
)
def fusion_rename_sketch(
    name: str,
    sketch_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/rename",
            {
                "sketch_index": sketch_index,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Shows or hides a root-component sketch by index."
)
def fusion_set_sketch_visibility(
    is_visible: bool,
    sketch_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/visibility",
            {
                "sketch_index": sketch_index,
                "is_visible": is_visible,
            },
        )
    )


@mcp.tool(
    description="Deletes a root-component sketch by index."
)
def fusion_delete_sketch(sketch_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/sketches/delete",
            {
                "sketch_index": sketch_index,
            },
        )
    )


@mcp.tool(
    description="Deletes a root-component body by index."
)
def fusion_delete_body(body_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/bodies/delete",
            {
                "body_index": body_index,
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
    description="Renames a root-component body by index."
)
def fusion_rename_body(
    name: str,
    body_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/bodies/rename",
            {
                "body_index": body_index,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Shows or hides a root-component body by index."
)
def fusion_set_body_visibility(
    is_visible: bool,
    body_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/bodies/visibility",
            {
                "body_index": body_index,
                "is_visible": is_visible,
            },
        )
    )


@mcp.tool(
    description="Renames a custom construction plane by index."
)
def fusion_rename_construction_plane(
    name: str,
    construction_plane_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/rename",
            {
                "construction_plane_index": construction_plane_index,
                "name": name,
            },
        )
    )


@mcp.tool(
    description="Deletes a custom construction plane by index."
)
def fusion_delete_construction_plane(construction_plane_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/construction-planes/delete",
            {
                "construction_plane_index": construction_plane_index,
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
    description="Lists bodies and sketches owned by a root-level component occurrence."
)
def fusion_list_component_entities(occurrence_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/entities",
            {"occurrence_index": occurrence_index},
        )
    )


@mcp.tool(description="Renames a root-level component occurrence by index.")
def fusion_rename_component(name: str, occurrence_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/rename",
            {"occurrence_index": occurrence_index, "name": name},
        )
    )


@mcp.tool(description="Shows or hides a root-level component occurrence by index.")
def fusion_set_component_visibility(is_visible: bool, occurrence_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/visibility",
            {"occurrence_index": occurrence_index, "is_visible": is_visible},
        )
    )


@mcp.tool(description="Activates a root-level component occurrence for editing.")
def fusion_activate_component(occurrence_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/activate",
            {"occurrence_index": occurrence_index},
        )
    )


@mcp.tool(description="Deletes a root-level component occurrence by index.")
def fusion_delete_component(occurrence_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/delete",
            {"occurrence_index": occurrence_index},
        )
    )


@mcp.tool(description="Translates a root-level component occurrence in design space. Distances are in centimeters.")
def fusion_translate_component(
    occurrence_index: int = 0,
    x_cm: float = 0.0,
    y_cm: float = 0.0,
    z_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/translate",
            {"occurrence_index": occurrence_index, "x_cm": x_cm, "y_cm": y_cm, "z_cm": z_cm},
        )
    )


@mcp.tool(description="Creates a parametric box body inside a root-level component occurrence.")
def fusion_create_box_in_component(
    occurrence_index: int,
    width_cm: float,
    depth_cm: float,
    height_cm: float,
    name: str = "Box",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/geometry/box",
            {
                "occurrence_index": occurrence_index,
                "width_cm": width_cm,
                "depth_cm": depth_cm,
                "height_cm": height_cm,
                "name": name,
            },
        )
    )


@mcp.tool(description="Creates a parametric cylinder body inside a root-level component occurrence.")
def fusion_create_cylinder_in_component(
    occurrence_index: int,
    radius_cm: float,
    height_cm: float,
    name: str = "Cylinder",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/geometry/cylinder",
            {
                "occurrence_index": occurrence_index,
                "radius_cm": radius_cm,
                "height_cm": height_cm,
                "name": name,
            },
        )
    )


@mcp.tool(description="Extrudes a profile from a sketch owned by a root-level component occurrence.")
def fusion_extrude_component_profile(
    occurrence_index: int,
    sketch_index: int,
    distance_cm: float,
    profile_index: int = 0,
    operation: str = "new_body",
    name: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/components/features/extrude",
            {
                "occurrence_index": occurrence_index,
                "sketch_index": sketch_index,
                "profile_index": profile_index,
                "distance_cm": distance_cm,
                "operation": operation,
                "name": name,
            },
        )
    )


@mcp.tool(description="Lists the complete nested assembly tree with stable full occurrence paths.")
def fusion_list_assembly_tree(max_depth: int = 20) -> str:
    return pretty(client.request("POST", "/assembly/tree", {"max_depth": max_depth}))


@mcp.tool(description="Lists bodies, sketches, and child occurrences for any nested occurrence by fullPathName.")
def fusion_list_occurrence_entities(occurrence_path: str) -> str:
    return pretty(client.request("POST", "/assembly/entities", {"occurrence_path": occurrence_path}))


@mcp.tool(description="Creates a nested component inside an occurrence selected by fullPathName.")
def fusion_create_nested_component(parent_occurrence_path: str, name: str = "Component") -> str:
    return pretty(
        client.request(
            "POST",
            "/assembly/components/create",
            {"parent_occurrence_path": parent_occurrence_path, "name": name},
        )
    )


@mcp.tool(description="Moves an occurrence into another component. Both are selected using fullPathName.")
def fusion_move_occurrence_to_component(source_occurrence_path: str, target_occurrence_path: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/assembly/components/move",
            {
                "source_occurrence_path": source_occurrence_path,
                "target_occurrence_path": target_occurrence_path,
            },
        )
    )


@mcp.tool(description="Translates any nested occurrence selected by fullPathName. Distances are centimeters.")
def fusion_translate_occurrence(
    occurrence_path: str,
    x_cm: float = 0.0,
    y_cm: float = 0.0,
    z_cm: float = 0.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/assembly/translate",
            {"occurrence_path": occurrence_path, "x_cm": x_cm, "y_cm": y_cm, "z_cm": z_cm},
        )
    )


@mcp.tool(description="Activates Fusion's Manufacture workspace and initializes the CAM product when needed.")
def fusion_activate_manufacture_workspace() -> str:
    return pretty(client.request("POST", "/manufacture/activate", {}))


@mcp.tool(description="Returns CAM availability and setup/toolpath counts for the active Fusion document.")
def fusion_manufacture_status() -> str:
    return pretty(client.request("POST", "/manufacture/status", {}))


@mcp.tool(description="Lists CAM setups and all nested machining operations in the active document.")
def fusion_list_cam_setups() -> str:
    return pretty(client.request("POST", "/manufacture/setups", {}))


@mcp.tool(description="Creates a milling setup from selected CAM root body indices, or all bodies when omitted.")
def fusion_create_milling_setup(name: str = "Setup", body_indices: list[int] | None = None) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/setups/create-milling",
            {"name": name, "body_indices": body_indices or []},
        )
    )


@mcp.tool(description="Lists the operation strategies compatible with a CAM setup and the current Fusion license.")
def fusion_list_cam_strategies(setup_index: int = 0) -> str:
    return pretty(
        client.request("POST", "/manufacture/strategies", {"setup_index": setup_index})
    )


@mcp.tool(description="Starts asynchronous toolpath generation for every CAM setup or one selected setup.")
def fusion_generate_toolpaths(setup_index: int = -1, skip_valid: bool = True) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/toolpaths/generate",
            {"setup_index": setup_index, "skip_valid": skip_valid},
        )
    )


@mcp.tool(description="Lists CAM parameters for a setup, or for one nested operation when operation_index is provided.")
def fusion_list_cam_parameters(
    setup_index: int = 0,
    operation_index: int = -1,
    max_items: int = 500,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/parameters",
            {
                "setup_index": setup_index,
                "operation_index": operation_index,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(description="Sets a CAM parameter expression on a setup or nested operation.")
def fusion_set_cam_parameter(
    parameter_name: str,
    expression: str,
    setup_index: int = 0,
    operation_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/parameters/set",
            {
                "setup_index": setup_index,
                "operation_index": operation_index,
                "parameter_name": parameter_name,
                "expression": expression,
            },
        )
    )


@mcp.tool(description="Renames a CAM setup by index.")
def fusion_rename_cam_setup(name: str, setup_index: int = 0) -> str:
    return pretty(
        client.request("POST", "/manufacture/setups/rename", {"setup_index": setup_index, "name": name})
    )


@mcp.tool(description="Deletes a CAM setup and all operations contained in it.")
def fusion_delete_cam_setup(setup_index: int = 0) -> str:
    return pretty(client.request("POST", "/manufacture/setups/delete", {"setup_index": setup_index}))


@mcp.tool(description="Renames a nested CAM operation using its flattened allOperations index.")
def fusion_rename_cam_operation(name: str, setup_index: int = 0, operation_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/operations/rename",
            {"setup_index": setup_index, "operation_index": operation_index, "name": name},
        )
    )


@mcp.tool(description="Suppresses or reactivates a nested CAM operation using its flattened allOperations index.")
def fusion_set_cam_operation_suppression(
    is_suppressed: bool,
    setup_index: int = 0,
    operation_index: int = 0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/operations/suppression",
            {
                "setup_index": setup_index,
                "operation_index": operation_index,
                "is_suppressed": is_suppressed,
            },
        )
    )


@mcp.tool(description="Deletes a nested CAM operation using its flattened allOperations index.")
def fusion_delete_cam_operation(setup_index: int = 0, operation_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/operations/delete",
            {"setup_index": setup_index, "operation_index": operation_index},
        )
    )


@mcp.tool(description="Lists tools already copied into the active CAM document tool library.")
def fusion_list_document_cam_tools(max_items: int = 500) -> str:
    return pretty(client.request("POST", "/manufacture/tools/document", {"max_items": max_items}))


@mcp.tool(description="Lists tools from a Fusion CAM tool-library URL, including the built-in sample libraries.")
def fusion_list_cam_tool_library(
    library_url: str = "systemlibraryroot://Samples/Milling Tools (Metric).json",
    max_items: int = 500,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/tools/library",
            {"library_url": library_url, "max_items": max_items},
        )
    )


@mcp.tool(description="Creates any CAM strategy compatible with a setup, optionally assigning a tool and parameter expressions.")
def fusion_create_cam_operation(
    strategy: str,
    setup_index: int = 0,
    name: str = "",
    tool_index: int = -1,
    tool_library_url: str = "",
    parameter_expressions: dict[str, str] | None = None,
    generate_toolpath: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/operations/create",
            {
                "strategy": strategy,
                "setup_index": setup_index,
                "name": name,
                "tool_index": tool_index,
                "tool_library_url": tool_library_url,
                "parameter_expressions": parameter_expressions or {},
                "generate_toolpath": generate_toolpath,
            },
        )
    )


@mcp.tool(description="Lists CAM post processors by library location, capability, vendor, and text filter.")
def fusion_list_cam_post_processors(
    location: str = "fusion",
    capability: str = "milling",
    vendor: str = "",
    search: str = "",
    max_items: int = 200,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/posts",
            {
                "location": location,
                "capability": capability,
                "vendor": vendor,
                "search": search,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(description="Lists NC Programs in the active CAM document and their selected post processors.")
def fusion_list_nc_programs() -> str:
    return pretty(client.request("POST", "/manufacture/nc-programs", {}))


@mcp.tool(description="Creates an NC Program from selected setups and optionally assigns an exact post description.")
def fusion_create_nc_program(
    display_name: str,
    filename: str,
    output_folder: str,
    setup_indices: list[int] | None = None,
    post_description: str = "",
    post_location: str = "fusion",
    post_capability: str = "milling",
    post_vendor: str = "",
    open_in_editor: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/nc-programs/create",
            {
                "display_name": display_name,
                "filename": filename,
                "output_folder": output_folder,
                "setup_indices": setup_indices or [],
                "post_description": post_description,
                "post_location": post_location,
                "post_capability": post_capability,
                "post_vendor": post_vendor,
                "open_in_editor": open_in_editor,
            },
        )
    )


@mcp.tool(description="Post-processes an NC Program to its configured output folder using its assigned processor.")
def fusion_postprocess_nc_program(
    nc_program_index: int = 0,
    fail_on_duplicate_tools: bool = True,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/nc-programs/postprocess",
            {
                "nc_program_index": nc_program_index,
                "fail_on_duplicate_tools": fail_on_duplicate_tools,
            },
        )
    )


@mcp.tool(description="Lists CAM machines from a Fusion machine-library location.")
def fusion_list_cam_machines(
    location: str = "fusion",
    vendor: str = "",
    model: str = "",
    search: str = "",
    max_items: int = 200,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/machines",
            {
                "location": location,
                "vendor": vendor,
                "model": model,
                "search": search,
                "max_items": max_items,
            },
        )
    )


@mcp.tool(description="Assigns a CAM library machine by ID to a setup or NC Program.")
def fusion_assign_cam_machine(
    machine_id: str,
    target: str = "setup",
    target_index: int = 0,
    location: str = "fusion",
    vendor: str = "",
    model: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/manufacture/machines/assign",
            {
                "machine_id": machine_id,
                "target": target,
                "target_index": target_index,
                "location": location,
                "vendor": vendor,
                "model": model,
            },
        )
    )


@mcp.tool(description="Returns information about the active Fusion drawing document and active sheet.")
def fusion_drawing_status() -> str:
    return pretty(client.request("POST", "/drawing/status", {}))


@mcp.tool(description="Exports the active Fusion drawing to PDF. An optional sheet range looks like '1-3,5'.")
def fusion_export_drawing_pdf(
    output_path: str,
    sheet_range: str = "",
    use_line_weights: bool = True,
    overwrite: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/drawing/export/pdf",
            {
                "output_path": output_path,
                "sheet_range": sheet_range,
                "use_line_weights": use_line_weights,
                "overwrite": overwrite,
            },
        )
    )


@mcp.tool(description="Lists Fusion workspaces and identifies the currently active workspace.")
def fusion_list_workspaces() -> str:
    return pretty(client.request("POST", "/workspaces/list", {}))


@mcp.tool(description="Activates a Fusion workspace by its stable workspace ID.")
def fusion_activate_workspace(workspace_id: str) -> str:
    return pretty(client.request("POST", "/workspaces/activate", {"workspace_id": workspace_id}))


@mcp.tool(description="Returns the active viewport size, visual style, and complete camera definition.")
def fusion_viewport_status() -> str:
    return pretty(client.request("POST", "/viewport/status", {}))


@mcp.tool(description="Sets the active viewport camera using world-space eye, target, and up coordinates in centimeters.")
def fusion_set_camera(
    eye_x_cm: float,
    eye_y_cm: float,
    eye_z_cm: float,
    target_x_cm: float = 0.0,
    target_y_cm: float = 0.0,
    target_z_cm: float = 0.0,
    up_x: float = 0.0,
    up_y: float = 0.0,
    up_z: float = 1.0,
    smooth_transition: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/viewport/camera",
            {
                "eye_x_cm": eye_x_cm,
                "eye_y_cm": eye_y_cm,
                "eye_z_cm": eye_z_cm,
                "target_x_cm": target_x_cm,
                "target_y_cm": target_y_cm,
                "target_z_cm": target_z_cm,
                "up_x": up_x,
                "up_y": up_y,
                "up_z": up_z,
                "smooth_transition": smooth_transition,
            },
        )
    )


@mcp.tool(
    description=(
        "Sets the active viewport visual style. style may be shaded, shaded_with_hidden_edges, "
        "shaded_with_visible_edges, wireframe, wireframe_with_hidden_edges, or wireframe_with_visible_edges."
    )
)
def fusion_set_viewport_visual_style(style: str = "shaded") -> str:
    return pretty(client.request("POST", "/viewport/visual-style", {"style": style}))


@mcp.tool(
    description=(
        "Toggles Fusion's mesh face group display. When enabled, Fusion may hide mesh appearances and show face-group colors."
    )
)
def fusion_toggle_mesh_face_groups() -> str:
    return pretty(client.request("POST", "/viewport/mesh-face-groups/toggle", {}))


@mcp.tool(description="Renders the current viewport directly to a PNG, JPG, JPEG, TIFF, or BMP image file.")
def fusion_capture_viewport(
    output_path: str,
    width_px: int = 0,
    height_px: int = 0,
    overwrite: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/viewport/capture",
            {
                "output_path": output_path,
                "width_px": width_px,
                "height_px": height_px,
                "overwrite": overwrite,
            },
        )
    )


@mcp.tool(description="Starts an asynchronous high-quality local render using the active design and camera.")
def fusion_start_local_render(output_path: str, overwrite: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/render/start-local",
            {"output_path": output_path, "overwrite": overwrite},
        )
    )


@mcp.tool(description="Lists local render jobs started through Fusion MCP, including progress and state.")
def fusion_list_render_jobs() -> str:
    return pretty(client.request("POST", "/render/jobs", {}))


@mcp.tool(description="Captures a PNG frame sequence while interpolating a Fusion parameter and optionally orbiting the camera.")
def fusion_capture_parameter_animation(
    output_folder: str,
    parameter_name: str,
    start_expression: str,
    end_expression: str,
    frame_count: int = 10,
    filename_prefix: str = "Frame",
    width_px: int = 0,
    height_px: int = 0,
    orbit_degrees: float = 0.0,
    overwrite: bool = False,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/render/parameter-animation",
            {
                "output_folder": output_folder,
                "parameter_name": parameter_name,
                "start_expression": start_expression,
                "end_expression": end_expression,
                "frame_count": frame_count,
                "filename_prefix": filename_prefix,
                "width_px": width_px,
                "height_px": height_px,
                "orbit_degrees": orbit_degrees,
                "overwrite": overwrite,
            },
        )
    )


@mcp.tool(description="Creates and opens a new Fusion design document.")
def fusion_create_document() -> str:
    return pretty(client.request("POST", "/documents/create", {}))


@mcp.tool(description="Lists accessible projects in the active Fusion hub and their cloud folder trees.")
def fusion_list_cloud_projects(max_depth: int = 5) -> str:
    return pretty(client.request("POST", "/data/projects", {"max_depth": max_depth}))


@mcp.tool(description="Saves the active document as a new Fusion Team file in an existing project folder.")
def fusion_save_document_as(
    name: str,
    project_id: str,
    folder_path: str = "",
    description: str = "Saved by Fusion MCP",
    tag: str = "",
) -> str:
    return pretty(
        client.request(
            "POST",
            "/documents/save-as",
            {
                "name": name,
                "project_id": project_id,
                "folder_path": folder_path,
                "description": description,
                "tag": tag,
            },
        )
    )


@mcp.tool(description="Activates an open Fusion document by index.")
def fusion_activate_document(document_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/documents/activate",
            {"document_index": document_index},
        )
    )


@mcp.tool(description="Saves the active Fusion document if it has already been saved once.")
def fusion_save_document(comment: str = "Saved by Fusion MCP") -> str:
    return pretty(
        client.request(
            "POST",
            "/documents/save",
            {"comment": comment},
        )
    )


@mcp.tool(
    description="Closes an open Fusion document by index. Set save_changes false to discard unsaved changes."
)
def fusion_close_document(document_index: int = 0, save_changes: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/documents/close",
            {"document_index": document_index, "save_changes": save_changes},
        )
    )


@mcp.tool(description="Lists timeline objects in the active parametric Fusion design.")
def fusion_list_timeline(max_items: int = 500) -> str:
    return pretty(
        client.request(
            "POST",
            "/timeline/list",
            {"max_items": max_items},
        )
    )


@mcp.tool(description="Renames a timeline object by index.")
def fusion_rename_timeline_object(name: str, timeline_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/timeline/rename",
            {"timeline_index": timeline_index, "name": name},
        )
    )


@mcp.tool(description="Suppresses or reactivates a timeline object by index.")
def fusion_set_timeline_suppression(is_suppressed: bool, timeline_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/timeline/suppression",
            {"timeline_index": timeline_index, "is_suppressed": is_suppressed},
        )
    )


@mcp.tool(
    description="Deletes the entity represented by a timeline object. This can remove dependent geometry."
)
def fusion_delete_timeline_object(timeline_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/timeline/delete",
            {"timeline_index": timeline_index},
        )
    )


@mcp.tool(
    description="Inspects linked features and parameter dependencies associated with a timeline object."
)
def fusion_inspect_timeline_dependencies(timeline_index: int = 0) -> str:
    return pretty(
        client.request(
            "POST",
            "/timeline/dependencies",
            {"timeline_index": timeline_index},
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
    description=(
        "Runs basic printability checks and exports the root component or one body to STL. "
        "Set allow_non_printable true to export despite failed checks."
    )
)
def fusion_export_printable_stl(
    output_path: str,
    body_index: int = -1,
    overwrite: bool = False,
    allow_non_printable: bool = False,
    min_volume_cm3: float = 0.001,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/exports/printable-stl",
            {
                "output_path": output_path,
                "body_index": body_index,
                "overwrite": overwrite,
                "allow_non_printable": allow_non_printable,
                "min_volume_cm3": min_volume_cm3,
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


@mcp.tool(description="Exports a root-component sketch to a DXF file.")
def fusion_export_sketch_dxf(output_path: str, sketch_index: int = 0, overwrite: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/exports/dxf",
            {"output_path": output_path, "sketch_index": sketch_index, "overwrite": overwrite},
        )
    )


@mcp.tool(description="Imports a 2D DXF onto an origin or custom construction plane as one or more sketches.")
def fusion_import_dxf(
    input_path: str,
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/imports/dxf",
            {
                "input_path": input_path,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
            },
        )
    )


@mcp.tool(description="Imports an SVG into a new sketch on an origin or custom construction plane.")
def fusion_import_svg(
    input_path: str,
    name: str = "Imported SVG",
    plane_name: str = "xy",
    construction_plane_index: int = -1,
    x_cm: float = 0.0,
    y_cm: float = 0.0,
    scale: float = 1.0,
) -> str:
    return pretty(
        client.request(
            "POST",
            "/imports/svg",
            {
                "input_path": input_path,
                "name": name,
                "plane_name": plane_name,
                "construction_plane_index": construction_plane_index,
                "x_cm": x_cm,
                "y_cm": y_cm,
                "scale": scale,
            },
        )
    )


@mcp.tool(description="Exports the active design to IGES, SAT, or SMT. format must be iges, sat, or smt.")
def fusion_export_cad(format: str, output_path: str, overwrite: bool = False) -> str:
    return pretty(
        client.request(
            "POST",
            "/exports/cad",
            {"format": format, "output_path": output_path, "overwrite": overwrite},
        )
    )


@mcp.tool(description="Imports an IGES, SAT, or SMT file into the active root component.")
def fusion_import_cad(format: str, input_path: str) -> str:
    return pretty(
        client.request(
            "POST",
            "/imports/cad",
            {"format": format, "input_path": input_path},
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
