from __future__ import annotations

import json
import hmac
import math
import os
import threading
import time
import traceback
import uuid
from difflib import SequenceMatcher
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import adsk.core
import adsk.cam
import adsk.drawing
import adsk.fusion


APP = adsk.core.Application.get()
UI = APP.userInterface if APP else None
HOST = "127.0.0.1"
PORT = 19851
EVENT_ID = "FusionCodexBridge.Dispatch"
BRIDGE_VERSION = "0.8.8"
BRIDGE_PROTOCOL_VERSION = 1

HTTP_SERVER: ThreadingHTTPServer | None = None
HTTP_THREAD: threading.Thread | None = None
EVENT_HANDLER: adsk.core.CustomEventHandler | None = None
CUSTOM_EVENT: adsk.core.CustomEvent | None = None
HANDLERS: list[Any] = []
RENDER_FUTURES: dict[str, adsk.fusion.RenderFuture] = {}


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
            "Fusion MCP credentials are unavailable. Run scripts/install-fusion-mcp.ps1 and restart Fusion. "
            f"Expected credentials file: {credentials_path}"
        ) from exc
    token = credentials.get("token", "") if isinstance(credentials, dict) else ""
    if not isinstance(token, str) or len(token.strip()) < 32:
        raise RuntimeError(f"Fusion MCP credentials are invalid: {credentials_path}.")
    return token.strip()


def log(message: str) -> None:
    if APP:
        APP.log(f"[FusionCodexBridge] {message}")


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(item) for item in value]
    return repr(value)


def safe_attr(value: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(value, name)
    except Exception:
        return default


@dataclass
class MainThreadTask:
    callback: Callable[[dict[str, Any]], dict[str, Any]]
    payload: dict[str, Any]
    done: threading.Event
    result: dict[str, Any] | None = None
    error: str | None = None


class MainThreadDispatcher:
    _lock = threading.Lock()
    _tasks: dict[str, MainThreadTask] = {}
    _running = False

    @classmethod
    def start(cls) -> None:
        global CUSTOM_EVENT, EVENT_HANDLER

        if cls._running:
            return

        CUSTOM_EVENT = APP.registerCustomEvent(EVENT_ID)
        EVENT_HANDLER = DispatchEventHandler()
        CUSTOM_EVENT.add(EVENT_HANDLER)
        HANDLERS.append(EVENT_HANDLER)
        cls._running = True
        log("Main-thread dispatcher started.")

    @classmethod
    def stop(cls) -> None:
        global CUSTOM_EVENT, EVENT_HANDLER

        if not cls._running:
            return

        if CUSTOM_EVENT and EVENT_HANDLER:
            try:
                CUSTOM_EVENT.remove(EVENT_HANDLER)
            except Exception:
                log("Failed to remove custom event handler during shutdown.")

        try:
            APP.unregisterCustomEvent(EVENT_ID)
        except Exception:
            pass

        with cls._lock:
            cls._tasks.clear()

        HANDLERS.clear()
        CUSTOM_EVENT = None
        EVENT_HANDLER = None
        cls._running = False
        log("Main-thread dispatcher stopped.")

    @classmethod
    def invoke(
        cls,
        callback: Callable[[dict[str, Any]], dict[str, Any]],
        payload: dict[str, Any] | None = None,
        timeout_seconds: float = 120.0,
    ) -> dict[str, Any]:
        if not cls._running:
            raise RuntimeError("Main-thread dispatcher is not running.")

        task_id = str(uuid.uuid4())
        task = MainThreadTask(
            callback=callback,
            payload=payload or {},
            done=threading.Event(),
        )

        with cls._lock:
            cls._tasks[task_id] = task

        APP.fireCustomEvent(EVENT_ID, task_id)

        if not task.done.wait(timeout_seconds):
            with cls._lock:
                cls._tasks.pop(task_id, None)
            raise RuntimeError("Timed out waiting for Fusion to process the request.")

        if task.error:
            raise RuntimeError(task.error)

        if task.result is None:
            raise RuntimeError("Fusion returned an empty response.")

        return task.result

    @classmethod
    def execute(cls, task_id: str) -> None:
        with cls._lock:
            task = cls._tasks.pop(task_id, None)

        if task is None:
            return

        try:
            task.result = task.callback(task.payload)
        except Exception:
            task.error = traceback.format_exc()
        finally:
            task.done.set()


class DispatchEventHandler(adsk.core.CustomEventHandler):
    def __init__(self) -> None:
        super().__init__()

    def notify(self, args: adsk.core.CustomEventArgs) -> None:
        MainThreadDispatcher.execute(args.additionalInfo)


def active_design() -> adsk.fusion.Design | None:
    if not APP:
        return None
    return adsk.fusion.Design.cast(APP.activeProduct)


def require_design() -> adsk.fusion.Design:
    design = active_design()
    if design is None:
        raise RuntimeError("No active Fusion design is available.")
    return design


def component_occurrence_count(component: adsk.fusion.Component | None) -> int:
    if component is None:
        return 0
    try:
        return int(component.allOccurrences.count) + 1
    except Exception:
        try:
            return int(component.occurrences.count) + 1
        except Exception:
            return 1


def serialize_parameter(parameter: Any) -> dict[str, Any]:
    return {
        "name": getattr(parameter, "name", ""),
        "expression": getattr(parameter, "expression", ""),
        "comment": getattr(parameter, "comment", ""),
        "unit": getattr(parameter, "unit", ""),
        "value": getattr(parameter, "value", None),
        "objectType": getattr(parameter, "objectType", ""),
        "isDeletable": bool(getattr(parameter, "isDeletable", False)),
        "entityToken": getattr(parameter, "entityToken", ""),
    }


def payload_float(payload: dict[str, Any], name: str, default: float | None = None) -> float:
    value = payload.get(name, default)
    if value is None:
        raise RuntimeError(f"{name} is required.")
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be a number.") from exc


def payload_int(payload: dict[str, Any], name: str, default: int | None = None) -> int:
    value = payload.get(name, default)
    if value is None:
        raise RuntimeError(f"{name} is required.")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be an integer.") from exc


def payload_bool(payload: dict[str, Any], name: str, default: bool | None = None) -> bool:
    value = payload.get(name, default)
    if value is None:
        raise RuntimeError(f"{name} is required.")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise RuntimeError(f"{name} must be a boolean.")


def root_body_by_index(root: adsk.fusion.Component, body_index: int) -> adsk.fusion.BRepBody:
    if body_index < 0 or body_index >= root.bRepBodies.count:
        raise RuntimeError(f"body_index out of range. Available bodies: {root.bRepBodies.count}.")
    return root.bRepBodies.item(body_index)


def root_mesh_by_index(root: adsk.fusion.Component, mesh_index: int) -> adsk.fusion.MeshBody:
    if mesh_index < 0 or mesh_index >= root.meshBodies.count:
        raise RuntimeError(f"mesh_index out of range. Available mesh bodies: {root.meshBodies.count}.")
    return root.meshBodies.item(mesh_index)


def root_sketch_by_index(root: adsk.fusion.Component, sketch_index: int) -> adsk.fusion.Sketch:
    if sketch_index < 0 or sketch_index >= root.sketches.count:
        raise RuntimeError(f"sketch_index out of range. Available sketches: {root.sketches.count}.")
    return root.sketches.item(sketch_index)


def root_occurrence_by_index(root: adsk.fusion.Component, occurrence_index: int) -> adsk.fusion.Occurrence:
    if occurrence_index < 0 or occurrence_index >= root.occurrences.count:
        raise RuntimeError(
            f"occurrence_index out of range. Available root occurrences: {root.occurrences.count}."
        )
    return root.occurrences.item(occurrence_index)


def occurrence_by_full_path(root: adsk.fusion.Component, occurrence_path: str) -> adsk.fusion.Occurrence:
    normalized = occurrence_path.strip().casefold()
    if not normalized:
        raise RuntimeError("occurrence_path is required.")
    for index in range(root.allOccurrences.count):
        occurrence = root.allOccurrences.item(index)
        if occurrence.fullPathName.casefold() == normalized:
            return occurrence
    available = [root.allOccurrences.item(index).fullPathName for index in range(min(root.allOccurrences.count, 20))]
    raise RuntimeError(
        f"Occurrence path not found: {occurrence_path}. Available paths include: {', '.join(available)}"
    )


def document_by_index(document_index: int) -> adsk.core.Document:
    if not APP:
        raise RuntimeError("Fusion application is not available.")
    if document_index < 0 or document_index >= APP.documents.count:
        raise RuntimeError(f"document_index out of range. Available documents: {APP.documents.count}.")
    return APP.documents.item(document_index)


def timeline_object_by_index(design: adsk.fusion.Design, timeline_index: int) -> adsk.fusion.TimelineObject:
    timeline = design.timeline
    if timeline_index < 0 or timeline_index >= timeline.count:
        raise RuntimeError(f"timeline_index out of range. Available timeline objects: {timeline.count}.")
    return timeline.item(timeline_index)


def custom_construction_plane_by_index(
    root: adsk.fusion.Component,
    construction_plane_index: int,
) -> adsk.fusion.ConstructionPlane:
    if construction_plane_index < 0 or construction_plane_index >= root.constructionPlanes.count:
        raise RuntimeError(
            f"construction_plane_index out of range. Available custom planes: {root.constructionPlanes.count}."
    )
    return root.constructionPlanes.item(construction_plane_index)


def resolve_sketch_plane(
    root: adsk.fusion.Component,
    plane_name: str = "xy",
    construction_plane_index: int = -1,
) -> adsk.fusion.ConstructionPlane:
    if construction_plane_index >= 0:
        return custom_construction_plane_by_index(root, construction_plane_index)
    return root_plane_by_name(root, plane_name)


def resolve_construction_plane(
    root: adsk.fusion.Component,
    plane_name: str,
    plane_index: int,
) -> adsk.fusion.ConstructionPlane:
    if plane_index >= 0:
        return custom_construction_plane_by_index(root, plane_index)
    return root_plane_by_name(root, plane_name)


def body_face_by_index(body: adsk.fusion.BRepBody, face_index: int) -> adsk.fusion.BRepFace:
    if face_index < 0 or face_index >= body.faces.count:
        raise RuntimeError(f"face_index out of range. Available faces: {body.faces.count}.")
    return body.faces.item(face_index)


def body_edge_by_index(body: adsk.fusion.BRepBody, edge_index: int) -> adsk.fusion.BRepEdge:
    if edge_index < 0 or edge_index >= body.edges.count:
        raise RuntimeError(f"edge_index out of range. Available edges: {body.edges.count}.")
    return body.edges.item(edge_index)


def root_plane_by_name(root: adsk.fusion.Component, plane_name: str) -> adsk.fusion.ConstructionPlane:
    normalized = plane_name.strip().lower()
    plane_map = {
        "xy": root.xYConstructionPlane,
        "x-y": root.xYConstructionPlane,
        "yx": root.xYConstructionPlane,
        "xz": root.xZConstructionPlane,
        "x-z": root.xZConstructionPlane,
        "zx": root.xZConstructionPlane,
        "yz": root.yZConstructionPlane,
        "y-z": root.yZConstructionPlane,
        "zy": root.yZConstructionPlane,
    }
    plane = plane_map.get(normalized)
    if plane is None:
        raise RuntimeError("plane_name must be one of: xy, xz, yz.")
    return plane


def root_axis_by_name(root: adsk.fusion.Component, axis_name: str) -> adsk.fusion.ConstructionAxis:
    normalized = axis_name.strip().lower()
    axis_map = {
        "x": root.xConstructionAxis,
        "y": root.yConstructionAxis,
        "z": root.zConstructionAxis,
    }
    axis = axis_map.get(normalized)
    if axis is None:
        raise RuntimeError("axis_name must be one of: x, y, z.")
    return axis


def collect_root_bodies(root: adsk.fusion.Component, body_indices: list[Any]) -> adsk.core.ObjectCollection:
    if not isinstance(body_indices, list) or not body_indices:
        raise RuntimeError("body_indices must be a non-empty list.")

    bodies = adsk.core.ObjectCollection.create()
    for raw_index in body_indices:
        bodies.add(root_body_by_index(root, int(raw_index)))
    return bodies


def body_index_from_reference(root: adsk.fusion.Component, body: adsk.fusion.BRepBody | None) -> int:
    if body is None:
        return -1

    for index in range(root.bRepBodies.count):
        candidate = root.bRepBodies.item(index)
        try:
            if candidate == body:
                return index
        except Exception:
            pass

        try:
            if candidate.entityToken == body.entityToken:
                return index
        except Exception:
            pass

    return -1


def sketch_curve_by_index(sketch: adsk.fusion.Sketch, curve_index: int) -> Any:
    curves = sketch.sketchCurves
    if curve_index < 0 or curve_index >= curves.count:
        raise RuntimeError(f"curve_index out of range. Available curves: {curves.count}.")
    return curves.item(curve_index)


def sketch_point_by_index(sketch: adsk.fusion.Sketch, point_index: int) -> adsk.fusion.SketchPoint:
    points = sketch.sketchPoints
    if point_index < 0 or point_index >= points.count:
        raise RuntimeError(f"sketch_point_index out of range. Available points: {points.count}.")
    return points.item(point_index)


def custom_construction_entity(root: adsk.fusion.Component, entity_type: str, index: int) -> Any:
    normalized = entity_type.strip().lower()
    collections = {
        "axis": root.constructionAxes,
        "point": root.constructionPoints,
    }
    collection = collections.get(normalized)
    if collection is None:
        raise RuntimeError("entity_type must be one of: axis, point.")
    if index < 0 or index >= collection.count:
        raise RuntimeError(f"index out of range. Available {normalized} entities: {collection.count}.")
    return collection.item(index)


def serialize_body(body: adsk.fusion.BRepBody, index: int) -> dict[str, Any]:
    bounding_box = body.boundingBox
    physical = body.physicalProperties

    return {
        "index": index,
        "name": body.name,
        "isSolid": bool(body.isSolid),
        "isVisible": bool(body.isVisible),
        "entityToken": getattr(body, "entityToken", ""),
        "volumeCm3": physical.volume,
        "areaCm2": physical.area,
        "boundingBoxCm": {
            "min": {
                "x": bounding_box.minPoint.x,
                "y": bounding_box.minPoint.y,
                "z": bounding_box.minPoint.z,
            },
            "max": {
                "x": bounding_box.maxPoint.x,
                "y": bounding_box.maxPoint.y,
                "z": bounding_box.maxPoint.z,
            },
        },
    }


def serialize_edge(edge: adsk.fusion.BRepEdge, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "objectType": getattr(edge, "objectType", ""),
        "lengthCm": edge.length,
        "entityToken": getattr(edge, "entityToken", ""),
    }


def serialize_face(face: adsk.fusion.BRepFace, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "objectType": getattr(face, "objectType", ""),
        "areaCm2": face.area,
        "edgeCount": face.edges.count,
        "entityToken": getattr(face, "entityToken", ""),
    }


def serialize_mesh_body(mesh_body: adsk.fusion.MeshBody, index: int) -> dict[str, Any]:
    bounding_box = mesh_body.boundingBox
    mesh = mesh_body.displayMesh
    return {
        "index": index,
        "name": mesh_body.name,
        "isVisible": bool(mesh_body.isVisible),
        "isClosed": bool(mesh_body.isClosed),
        "isOriented": bool(mesh_body.isOriented),
        "areaCm2": getattr(mesh_body, "area", None),
        "volumeCm3": getattr(mesh_body, "volume", None),
        "triangleCount": getattr(mesh, "triangleCount", None),
        "entityToken": getattr(mesh_body, "entityToken", ""),
        "boundingBoxCm": {
            "min": point3d_data(bounding_box.minPoint),
            "max": point3d_data(bounding_box.maxPoint),
        },
    }


def serialize_sketch(sketch: adsk.fusion.Sketch, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "name": sketch.name,
        "isVisible": bool(getattr(sketch, "isVisible", True)),
        "profileCount": sketch.profiles.count,
        "isComputeDeferred": bool(getattr(sketch, "isComputeDeferred", False)),
        "entityToken": getattr(sketch, "entityToken", ""),
    }


def serialize_profile(profile: adsk.fusion.Profile, index: int) -> dict[str, Any]:
    area_cm2 = None
    centroid_cm = None
    try:
        area_properties = profile.areaProperties()
        area_cm2 = getattr(area_properties, "area", None)
        centroid = getattr(area_properties, "centroid", None)
        centroid_cm = point3d_data(centroid) if centroid else None
    except Exception:
        pass

    bounding_box_cm = None
    try:
        bounding_box = profile.boundingBox
        bounding_box_cm = {
            "min": point3d_data(bounding_box.minPoint),
            "max": point3d_data(bounding_box.maxPoint),
        }
    except Exception:
        pass

    loops = []
    profile_curve_count = 0
    try:
        profile_loops = profile.profileLoops
        for loop_index in range(profile_loops.count):
            loop = profile_loops.item(loop_index)
            curve_count = getattr(loop.profileCurves, "count", 0)
            profile_curve_count += int(curve_count or 0)
            loops.append(
                {
                    "index": loop_index,
                    "isOuter": bool(getattr(loop, "isOuter", False)),
                    "profileCurveCount": curve_count,
                    "objectType": getattr(loop, "objectType", ""),
                }
            )
    except Exception:
        loops = []
        profile_curve_count = 0

    return {
        "index": index,
        "objectType": getattr(profile, "objectType", ""),
        "entityToken": getattr(profile, "entityToken", ""),
        "areaCm2": area_cm2,
        "centroidCm": centroid_cm,
        "boundingBoxCm": bounding_box_cm,
        "loopCount": len(loops),
        "outerLoopCount": sum(1 for loop in loops if loop["isOuter"]),
        "innerLoopCount": sum(1 for loop in loops if not loop["isOuter"]),
        "profileCurveCount": profile_curve_count,
        "loops": loops,
    }


def point3d_data(point: adsk.core.Point3D | None) -> dict[str, float] | None:
    if point is None:
        return None
    return {
        "x": point.x,
        "y": point.y,
        "z": point.z,
    }


def serialize_sketch_curve(curve: Any, index: int) -> dict[str, Any]:
    data: dict[str, Any] = {
        "index": index,
        "objectType": getattr(curve, "objectType", ""),
        "entityToken": getattr(curve, "entityToken", ""),
    }

    if curve.objectType == adsk.fusion.SketchLine.classType():
        data["kind"] = "line"
        data["startPoint"] = point3d_data(curve.startSketchPoint.geometry)
        data["endPoint"] = point3d_data(curve.endSketchPoint.geometry)
        data["lengthCm"] = curve.length
    elif curve.objectType == adsk.fusion.SketchCircle.classType():
        data["kind"] = "circle"
        data["centerPoint"] = point3d_data(curve.centerSketchPoint.geometry)
        data["radiusCm"] = curve.radius
    elif curve.objectType == adsk.fusion.SketchArc.classType():
        data["kind"] = "arc"
        data["centerPoint"] = point3d_data(curve.centerSketchPoint.geometry)
        data["startPoint"] = point3d_data(curve.startSketchPoint.geometry)
        data["endPoint"] = point3d_data(curve.endSketchPoint.geometry)
        data["radiusCm"] = curve.radius
    else:
        data["kind"] = "other"

    return data


def serialize_occurrence(occurrence: adsk.fusion.Occurrence, index: int) -> dict[str, Any]:
    component = occurrence.component
    return {
        "index": index,
        "occurrenceName": occurrence.name,
        "fullPathName": occurrence.fullPathName,
        "componentName": component.name if component else "",
        "isVisible": bool(getattr(occurrence, "isLightBulbOn", getattr(occurrence, "isVisible", True))),
        "bodyCount": component.bRepBodies.count if component else 0,
        "sketchCount": component.sketches.count if component else 0,
        "childOccurrenceCount": component.occurrences.count if component else 0,
        "entityToken": getattr(occurrence, "entityToken", ""),
        "componentEntityToken": getattr(component, "entityToken", "") if component else "",
    }


def serialize_construction_plane(
    construction_plane: adsk.fusion.ConstructionPlane,
    index: int,
    kind: str = "custom",
) -> dict[str, Any]:
    return {
        "index": index,
        "kind": kind,
        "name": construction_plane.name,
        "isVisible": bool(getattr(construction_plane, "isVisible", True)),
        "entityToken": getattr(construction_plane, "entityToken", ""),
    }


def serialize_construction_axis(axis: adsk.fusion.ConstructionAxis, index: int) -> dict[str, Any]:
    geometry = axis.geometry
    return {
        "index": index,
        "kind": "custom",
        "name": axis.name,
        "isVisible": bool(axis.isVisible),
        "originCm": point3d_data(geometry.origin),
        "direction": point3d_data(geometry.direction),
        "entityToken": getattr(axis, "entityToken", ""),
    }


def serialize_construction_point(point: adsk.fusion.ConstructionPoint, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "kind": "custom",
        "name": point.name,
        "isVisible": bool(point.isVisible),
        "positionCm": point3d_data(point.geometry),
        "entityToken": getattr(point, "entityToken", ""),
    }


def feature_operation_from_name(operation_name: str) -> adsk.fusion.FeatureOperations:
    operation_map = {
        "join": adsk.fusion.FeatureOperations.JoinFeatureOperation,
        "cut": adsk.fusion.FeatureOperations.CutFeatureOperation,
        "intersect": adsk.fusion.FeatureOperations.IntersectFeatureOperation,
        "new_body": adsk.fusion.FeatureOperations.NewBodyFeatureOperation,
    }
    operation = operation_map.get(operation_name.strip().lower())
    if operation is None:
        raise RuntimeError("operation must be one of: join, cut, intersect, new_body.")
    return operation


def pattern_distance_type_from_name(distance_type_name: str) -> adsk.fusion.PatternDistanceType:
    normalized = distance_type_name.strip().lower()
    distance_type_map = {
        "spacing": adsk.fusion.PatternDistanceType.SpacingPatternDistanceType,
        "extent": adsk.fusion.PatternDistanceType.ExtentPatternDistanceType,
    }
    distance_type = distance_type_map.get(normalized)
    if distance_type is None:
        raise RuntimeError("distance_type must be one of: spacing, extent.")
    return distance_type


def add_extrude_from_profile(
    root: adsk.fusion.Component,
    profile: adsk.fusion.Profile,
    distance_cm: float,
    operation_name: str = "new_body",
) -> adsk.fusion.ExtrudeFeature:
    distance = adsk.core.ValueInput.createByReal(distance_cm)
    extrudes = root.features.extrudeFeatures
    input_ = extrudes.createInput(profile, feature_operation_from_name(operation_name))
    input_.setDistanceExtent(False, distance)
    return extrudes.add(input_)


def get_status(_: dict[str, Any]) -> dict[str, Any]:
    design = active_design()
    document = APP.activeDocument if APP else None
    root = design.rootComponent if design else None

    return {
        "ok": True,
        "bridge": {
            "host": HOST,
            "port": PORT,
            "version": BRIDGE_VERSION,
            "protocolVersion": BRIDGE_PROTOCOL_VERSION,
        },
        "fusion": {
            "hasActiveDocument": document is not None,
            "activeDocumentName": document.name if document else None,
            "productType": APP.activeProduct.productType if APP and APP.activeProduct else None,
            "isDesign": design is not None,
            "rootComponentName": root.name if root else None,
            "occurrenceCount": component_occurrence_count(root),
            "userParameterCount": design.userParameters.count if design else 0,
        },
    }


def reload_bridge_now(_: dict[str, Any]) -> dict[str, Any]:
    if APP is None:
        raise RuntimeError("Fusion application is unavailable.")

    target = None
    scripts = APP.scripts
    for index in range(scripts.count):
        candidate = scripts.item(index)
        if candidate.name == "FusionCodexBridge" or candidate.id == "FusionCodexBridge":
            target = candidate
            break

    if target is None:
        raise RuntimeError("FusionCodexBridge add-in was not found in Fusion scripts.")

    was_running = bool(target.isRunning)
    if was_running:
        target.stop()

    time.sleep(0.5)
    target.run()

    return {
        "ok": True,
        "reloaded": True,
        "scriptName": target.name,
        "wasRunning": was_running,
    }


def schedule_bridge_reload(payload: dict[str, Any]) -> dict[str, Any]:
    delay_seconds = payload_float(payload, "delay_seconds", 0.75)
    delay_seconds = max(0.25, min(delay_seconds, 10.0))

    def worker() -> None:
        time.sleep(delay_seconds)
        try:
            result = MainThreadDispatcher.invoke(reload_bridge_now, {}, timeout_seconds=30.0)
            log(f"Scheduled bridge reload completed: {json.dumps(json_safe(result), sort_keys=True)}")
        except Exception:
            log(f"Scheduled bridge reload failed:\n{traceback.format_exc()}")

    threading.Thread(
        target=worker,
        name="FusionCodexBridgeReload",
        daemon=True,
    ).start()

    return {
        "ok": True,
        "scheduled": True,
        "delaySeconds": delay_seconds,
    }


def list_documents(_: dict[str, Any]) -> dict[str, Any]:
    documents = []
    active_document = APP.activeDocument if APP else None

    if APP:
        for index in range(APP.documents.count):
            document = APP.documents.item(index)
            documents.append(
                {
                    "index": index,
                    "name": document.name,
                    "isActive": active_document == document,
                    "objectType": getattr(document, "objectType", ""),
                }
            )

    return {
        "ok": True,
        "documents": documents,
    }


def active_design_summary(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    units_manager = design.unitsManager

    return {
        "ok": True,
        "design": {
            "documentName": APP.activeDocument.name if APP and APP.activeDocument else None,
            "designType": str(getattr(design, "designType", "")),
            "fusionUnits": getattr(units_manager, "defaultLengthUnits", ""),
            "rootComponent": {
                "name": root.name,
                "occurrenceCount": component_occurrence_count(root),
                "bodyCount": root.bRepBodies.count,
                "sketchCount": root.sketches.count,
                "constructionPlaneCount": root.constructionPlanes.count,
            },
            "userParameterCount": design.userParameters.count,
        },
    }


def list_user_parameters(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    parameters = []

    for index in range(design.userParameters.count):
        parameter = design.userParameters.item(index)
        parameters.append(serialize_parameter(parameter))

    return {
        "ok": True,
        "parameters": parameters,
    }


def list_all_parameters(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    max_items = max(1, payload_int(payload, "max_items", 500))
    parameters = []
    total_count = design.allParameters.count

    for index in range(min(total_count, max_items)):
        data = serialize_parameter(design.allParameters.item(index))
        data["index"] = index
        parameters.append(data)

    return {
        "ok": True,
        "parameterCount": total_count,
        "returnedCount": len(parameters),
        "parameters": parameters,
    }


def find_entities(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    query = str(payload.get("query", "")).strip()
    entity_type = str(payload.get("entity_type", "all")).strip().lower() or "all"
    match_mode = str(payload.get("match_mode", "contains")).strip().lower() or "contains"
    max_items = max(1, payload_int(payload, "max_items", 50))

    if not query:
        raise RuntimeError("query is required.")
    valid_types = {
        "all",
        "body",
        "sketch",
        "component",
        "construction_plane",
        "construction_axis",
        "construction_point",
    }
    if entity_type not in valid_types:
        raise RuntimeError(
            "entity_type must be one of: all, body, sketch, component, construction_plane, construction_axis, construction_point."
        )
    if match_mode not in {"exact", "contains", "fuzzy"}:
        raise RuntimeError("match_mode must be one of: exact, contains, fuzzy.")

    candidates: list[dict[str, Any]] = []
    if entity_type in {"all", "body"}:
        for index in range(root.bRepBodies.count):
            body = root.bRepBodies.item(index)
            candidates.append({"entityType": "body", "index": index, "name": body.name})
    if entity_type in {"all", "sketch"}:
        for index in range(root.sketches.count):
            sketch = root.sketches.item(index)
            candidates.append({"entityType": "sketch", "index": index, "name": sketch.name})
    if entity_type in {"all", "component"}:
        for index in range(root.occurrences.count):
            occurrence = root.occurrences.item(index)
            candidates.append(
                {
                    "entityType": "component",
                    "index": index,
                    "name": occurrence.component.name,
                    "occurrenceName": occurrence.name,
                }
            )
    if entity_type in {"all", "construction_plane"}:
        for index in range(root.constructionPlanes.count):
            plane = root.constructionPlanes.item(index)
            candidates.append({"entityType": "construction_plane", "index": index, "name": plane.name})
    if entity_type in {"all", "construction_axis"}:
        for index in range(root.constructionAxes.count):
            axis = root.constructionAxes.item(index)
            candidates.append({"entityType": "construction_axis", "index": index, "name": axis.name})
    if entity_type in {"all", "construction_point"}:
        for index in range(root.constructionPoints.count):
            point = root.constructionPoints.item(index)
            candidates.append({"entityType": "construction_point", "index": index, "name": point.name})

    normalized_query = query.casefold()
    matches = []
    for candidate in candidates:
        normalized_name = str(candidate["name"]).casefold()
        occurrence_name = str(candidate.get("occurrenceName", "")).casefold()
        searchable_names = [normalized_name]
        if occurrence_name:
            searchable_names.append(occurrence_name)

        if match_mode == "exact":
            score = 1.0 if normalized_query in searchable_names else 0.0
        elif match_mode == "contains":
            score = 1.0 if any(normalized_query in name for name in searchable_names) else 0.0
        else:
            score = max(SequenceMatcher(None, normalized_query, name).ratio() for name in searchable_names)

        if score <= 0.0 or (match_mode == "fuzzy" and score < 0.35):
            continue
        result = dict(candidate)
        result["score"] = round(score, 4)
        selector_name = {
            "body": "body_index",
            "sketch": "sketch_index",
            "component": "occurrence_index",
            "construction_plane": "construction_plane_index",
            "construction_axis": "construction_axis_index",
            "construction_point": "construction_point_index",
        }[str(candidate["entityType"])]
        result["selector"] = {selector_name: candidate["index"]}
        matches.append(result)

    matches.sort(key=lambda item: (-float(item["score"]), str(item["name"]).casefold()))
    return {
        "ok": True,
        "query": query,
        "entityType": entity_type,
        "matchMode": match_mode,
        "matchCount": len(matches),
        "matches": matches[:max_items],
    }


def resolve_entity_token(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    entity_token = str(payload.get("entity_token", "")).strip()
    if not entity_token:
        raise RuntimeError("entity_token is required.")
    entities = design.findEntityByToken(entity_token)
    resolved = []
    collections = [
        ("body_index", root.bRepBodies),
        ("sketch_index", root.sketches),
        ("occurrence_index", root.occurrences),
        ("construction_plane_index", root.constructionPlanes),
        ("construction_axis_index", root.constructionAxes),
        ("construction_point_index", root.constructionPoints),
    ]
    for entity in entities:
        selector = None
        current_token = getattr(entity, "entityToken", "")
        for selector_name, collection in collections:
            for index in range(collection.count):
                candidate = collection.item(index)
                if candidate == entity or (
                    current_token and getattr(candidate, "entityToken", "") == current_token
                ):
                    selector = {selector_name: index}
                    break
            if selector:
                break
        resolved.append(
            {
                "objectType": getattr(entity, "objectType", ""),
                "name": getattr(entity, "name", ""),
                "entityToken": current_token,
                "selector": selector,
            }
        )
    return {
        "ok": True,
        "requestedToken": entity_token,
        "matchCount": len(resolved),
        "entities": resolved,
    }


def list_bodies(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    bodies = []

    for index in range(root.bRepBodies.count):
        bodies.append(serialize_body(root.bRepBodies.item(index), index))

    return {
        "ok": True,
        "bodies": bodies,
    }


def list_surface_bodies(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    surfaces = []
    for index in range(root.bRepBodies.count):
        body = root.bRepBodies.item(index)
        if not body.isSolid:
            surfaces.append(serialize_body(body, index))
    return {"ok": True, "surfaceBodyCount": len(surfaces), "surfaceBodies": surfaces}


def list_mesh_bodies(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    meshes = [serialize_mesh_body(root.meshBodies.item(index), index) for index in range(root.meshBodies.count)]
    return {"ok": True, "meshBodyCount": len(meshes), "meshBodies": meshes}


def numeric_volume_cm3(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def basic_printability_report(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    min_volume_cm3 = payload_float(payload, "min_volume_cm3", 0.001)
    include_hidden = payload_bool(payload, "include_hidden", False)

    if min_volume_cm3 < 0:
        raise RuntimeError("min_volume_cm3 must be greater than or equal to zero.")

    bodies: list[dict[str, Any]] = []
    meshes: list[dict[str, Any]] = []
    printable_candidate_count = 0
    blocking_issue_count = 0
    skipped_hidden_count = 0

    for index in range(root.bRepBodies.count):
        body_data = serialize_body(root.bRepBodies.item(index), index)
        if not body_data["isVisible"] and not include_hidden:
            skipped_hidden_count += 1
            continue

        issues = []
        warnings = []
        volume_cm3 = numeric_volume_cm3(body_data.get("volumeCm3"))
        if not body_data["isSolid"]:
            issues.append("B-Rep body is open or surface-only; it is not a closed solid.")
        if volume_cm3 <= min_volume_cm3:
            issues.append(
                f"Volume {volume_cm3:.6g} cm^3 is not greater than min_volume_cm3 {min_volume_cm3:.6g}."
            )
        if not body_data["isVisible"]:
            warnings.append("Body is hidden; verify export selection before printing.")

        is_candidate = len(issues) == 0
        if is_candidate:
            printable_candidate_count += 1
        blocking_issue_count += len(issues)

        bodies.append(
            {
                **body_data,
                "kind": "brep",
                "status": "printable_candidate" if is_candidate else "not_printable",
                "issues": issues,
                "warnings": warnings,
                "recommendedNextStep": (
                    "Ready for export-level checks; still validate orientation and scale in a slicer."
                    if is_candidate
                    else "Create a closed solid with positive thickness, or thicken/stitch/extrude the source geometry."
                ),
            }
        )

    for index in range(root.meshBodies.count):
        mesh_data = serialize_mesh_body(root.meshBodies.item(index), index)
        if not mesh_data["isVisible"] and not include_hidden:
            skipped_hidden_count += 1
            continue

        issues = []
        warnings = []
        volume_cm3 = numeric_volume_cm3(mesh_data.get("volumeCm3"))
        if not mesh_data["isClosed"]:
            issues.append("Mesh is open; slicers need a watertight closed mesh.")
        if not mesh_data["isOriented"]:
            issues.append("Mesh is not consistently oriented.")
        if volume_cm3 <= min_volume_cm3:
            issues.append(
                f"Volume {volume_cm3:.6g} cm^3 is not greater than min_volume_cm3 {min_volume_cm3:.6g}."
            )
        if not mesh_data["isVisible"]:
            warnings.append("Mesh is hidden; verify export selection before printing.")

        is_candidate = len(issues) == 0
        if is_candidate:
            printable_candidate_count += 1
        blocking_issue_count += len(issues)

        meshes.append(
            {
                **mesh_data,
                "kind": "mesh",
                "status": "printable_candidate" if is_candidate else "not_printable",
                "issues": issues,
                "warnings": warnings,
                "recommendedNextStep": (
                    "Ready for export-level checks; still validate orientation and scale in a slicer."
                    if is_candidate
                    else "Repair or rebuild the mesh so it is closed, oriented, and has real thickness/volume."
                ),
            }
        )

    checked_count = len(bodies) + len(meshes)
    if printable_candidate_count == 0:
        overall_status = "not_printable"
    elif blocking_issue_count == 0:
        overall_status = "basic_checks_pass"
    else:
        overall_status = "has_printable_candidates_with_issues"

    recommendations = []
    if checked_count == 0:
        recommendations.append("No visible root solid or mesh bodies were found to check.")
    if printable_candidate_count == 0 and checked_count > 0:
        recommendations.append("Convert the design into closed solids or closed meshes with positive volume before export.")
    if skipped_hidden_count:
        recommendations.append("Hidden bodies were skipped; rerun with include_hidden=true if they should be considered.")

    return {
        "ok": True,
        "scope": "root_component",
        "documentName": APP.activeDocument.name if APP and APP.activeDocument else None,
        "rootComponentName": root.name,
        "minVolumeCm3": min_volume_cm3,
        "includeHidden": include_hidden,
        "overallStatus": overall_status,
        "isLikelyPrintable": overall_status == "basic_checks_pass",
        "printableCandidateCount": printable_candidate_count,
        "blockingIssueCount": blocking_issue_count,
        "checkedBodyCount": checked_count,
        "skippedHiddenCount": skipped_hidden_count,
        "bodies": bodies,
        "meshBodies": meshes,
        "recommendations": recommendations,
        "note": "This is a basic geometry check only; final printability must be verified in a slicer.",
    }


def list_sketches(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketches = []

    for index in range(root.sketches.count):
        sketches.append(serialize_sketch(root.sketches.item(index), index))

    return {
        "ok": True,
        "sketches": sketches,
    }


def list_sketch_curves(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    max_items = max(1, payload_int(payload, "max_items", 100))
    sketch = root_sketch_by_index(root, sketch_index)
    curves = []

    for index in range(min(sketch.sketchCurves.count, max_items)):
        curves.append(serialize_sketch_curve(sketch.sketchCurves.item(index), index))

    return {
        "ok": True,
        "sketchName": sketch.name,
        "curveCount": sketch.sketchCurves.count,
        "curves": curves,
    }


def list_sketch_profiles(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    max_items = max(1, payload_int(payload, "max_items", 200))
    sketch = root_sketch_by_index(root, sketch_index)
    profiles = []
    returned_count = min(sketch.profiles.count, max_items)

    for index in range(returned_count):
        profiles.append(serialize_profile(sketch.profiles.item(index), index))

    return {
        "ok": True,
        "sketch": serialize_sketch(sketch, sketch_index),
        "profileCount": sketch.profiles.count,
        "returnedCount": len(profiles),
        "profiles": profiles,
        "note": "Profile indexes are Fusion's current sketch profile order; complex SVGs may change order after edits.",
    }


def inspect_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    max_items = max(1, payload_int(payload, "max_items", 200))
    sketch = root_sketch_by_index(root, sketch_index)

    points = []
    for index in range(min(sketch.sketchPoints.count, max_items)):
        point = sketch.sketchPoints.item(index)
        points.append(
            {
                "index": index,
                "geometry": point3d_data(point.geometry),
                "isFixed": bool(getattr(point, "isFixed", False)),
            }
        )

    constraints = []
    for index in range(min(sketch.geometricConstraints.count, max_items)):
        constraint = sketch.geometricConstraints.item(index)
        constraints.append(
            {
                "index": index,
                "objectType": getattr(constraint, "objectType", ""),
            }
        )

    dimensions = []
    for index in range(min(sketch.sketchDimensions.count, max_items)):
        dimension = sketch.sketchDimensions.item(index)
        parameter = getattr(dimension, "parameter", None)
        dimensions.append(
            {
                "index": index,
                "objectType": getattr(dimension, "objectType", ""),
                "parameter": serialize_parameter(parameter) if parameter else None,
            }
        )

    return {
        "ok": True,
        "sketch": serialize_sketch(sketch, sketch_index),
        "isFullyConstrained": bool(getattr(sketch, "isFullyConstrained", False)),
        "pointCount": sketch.sketchPoints.count,
        "constraintCount": sketch.geometricConstraints.count,
        "dimensionCount": sketch.sketchDimensions.count,
        "points": points,
        "constraints": constraints,
        "dimensions": dimensions,
    }


def list_components(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrences = []

    for index in range(root.occurrences.count):
        occurrences.append(serialize_occurrence(root.occurrences.item(index), index))

    return {
        "ok": True,
        "rootComponent": {
            "name": root.name,
            "bodyCount": root.bRepBodies.count,
            "sketchCount": root.sketches.count,
            "occurrenceCount": root.occurrences.count,
        },
        "occurrences": occurrences,
    }


def list_construction_planes(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    origin_planes = [
        {
            "name": "xy",
            "label": root.xYConstructionPlane.name,
            "kind": "origin",
        },
        {
            "name": "xz",
            "label": root.xZConstructionPlane.name,
            "kind": "origin",
        },
        {
            "name": "yz",
            "label": root.yZConstructionPlane.name,
            "kind": "origin",
        },
    ]
    custom_planes = []

    for index in range(root.constructionPlanes.count):
        custom_planes.append(serialize_construction_plane(root.constructionPlanes.item(index), index))

    return {
        "ok": True,
        "originPlanes": origin_planes,
        "customPlanes": custom_planes,
    }


def list_construction_geometry(_: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    origin_axes = [
        {"name": "x", "label": root.xConstructionAxis.name, "kind": "origin"},
        {"name": "y", "label": root.yConstructionAxis.name, "kind": "origin"},
        {"name": "z", "label": root.zConstructionAxis.name, "kind": "origin"},
    ]
    custom_axes = [
        serialize_construction_axis(root.constructionAxes.item(index), index)
        for index in range(root.constructionAxes.count)
    ]
    custom_points = [
        serialize_construction_point(root.constructionPoints.item(index), index)
        for index in range(root.constructionPoints.count)
    ]
    return {
        "ok": True,
        "originAxes": origin_axes,
        "originPoint": {
            "name": root.originConstructionPoint.name,
            "kind": "origin",
            "positionCm": point3d_data(root.originConstructionPoint.geometry),
        },
        "customAxes": custom_axes,
        "customPoints": custom_points,
    }


def list_appearances(payload: dict[str, Any]) -> dict[str, Any]:
    max_items = max(1, payload_int(payload, "max_items", 100))
    library_name_filter = str(payload.get("library_name", "")).strip().lower()
    appearances = []
    total_matches = 0

    material_libraries = APP.materialLibraries
    for library_index in range(material_libraries.count):
        library = material_libraries.item(library_index)
        if library_name_filter and library.name.lower() != library_name_filter:
            continue

        for appearance_index in range(library.appearances.count):
            appearance = library.appearances.item(appearance_index)
            total_matches += 1
            if len(appearances) >= max_items:
                continue
            appearances.append(
                {
                    "library": library.name,
                    "name": appearance.name,
                }
            )

    return {
        "ok": True,
        "appearanceCount": total_matches,
        "returnedCount": len(appearances),
        "appearances": appearances,
    }


def list_body_topology(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    max_items = max(1, payload_int(payload, "max_items", 50))

    faces = []
    for index in range(min(body.faces.count, max_items)):
        faces.append(serialize_face(body.faces.item(index), index))

    edges = []
    for index in range(min(body.edges.count, max_items)):
        edges.append(serialize_edge(body.edges.item(index), index))

    return {
        "ok": True,
        "body": body.name,
        "faceCount": body.faces.count,
        "edgeCount": body.edges.count,
        "faces": faces,
        "edges": edges,
    }


def upsert_user_parameter(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    name = str(payload.get("name", "")).strip()
    expression = str(payload.get("expression", "")).strip()
    units = str(payload.get("units", "")).strip()
    comment = str(payload.get("comment", "")).strip()

    if not name:
        raise RuntimeError("Parameter name is required.")
    if not expression:
        raise RuntimeError("Parameter expression is required.")

    existing = design.userParameters.itemByName(name)
    action = "updated"

    if existing:
        existing.expression = expression
        try:
            existing.comment = comment
        except Exception:
            pass
        parameter = existing
    else:
        parameter_units = units or design.unitsManager.defaultLengthUnits
        value_input = adsk.core.ValueInput.createByString(expression)
        parameter = design.userParameters.add(name, value_input, parameter_units, comment)
        action = "created"

    return {
        "ok": True,
        "action": action,
        "parameter": serialize_parameter(parameter),
    }


def delete_user_parameter(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("Parameter name is required.")

    parameter = design.userParameters.itemByName(name)
    if parameter is None:
        raise RuntimeError(f"User parameter not found: {name}")
    if not bool(getattr(parameter, "isDeletable", False)):
        dependents = getattr(parameter, "dependentParameters", [])
        try:
            dependent_names = [item.name for item in dependents]
        except Exception:
            dependent_names = []
        suffix = f" Dependents: {', '.join(dependent_names)}." if dependent_names else ""
        raise RuntimeError(f"User parameter '{name}' is referenced and cannot be deleted.{suffix}")

    deleted = bool(parameter.deleteMe())
    return {
        "ok": deleted,
        "deleted": deleted,
        "parameterName": name,
        "remainingUserParameterCount": design.userParameters.count,
    }


def create_rectangle_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    width_cm = payload_float(payload, "width_cm")
    depth_cm = payload_float(payload, "depth_cm")
    name = str(payload.get("name", "Rectangle sketch")).strip() or "Rectangle sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    if width_cm <= 0 or depth_cm <= 0:
        raise RuntimeError("width_cm and depth_cm must be positive.")

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    sketch.sketchCurves.sketchLines.addTwoPointRectangle(
        adsk.core.Point3D.create(-width_cm / 2.0, -depth_cm / 2.0, 0),
        adsk.core.Point3D.create(width_cm / 2.0, depth_cm / 2.0, 0),
    )

    return {
        "ok": True,
        "created": "rectangle_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "profileCount": sketch.profiles.count,
    }


def create_circle_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    radius_cm = payload_float(payload, "radius_cm")
    name = str(payload.get("name", "Circle sketch")).strip() or "Circle sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    if radius_cm <= 0:
        raise RuntimeError("radius_cm must be positive.")

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    sketch.sketchCurves.sketchCircles.addByCenterRadius(
        adsk.core.Point3D.create(0, 0, 0),
        radius_cm,
    )

    return {
        "ok": True,
        "created": "circle_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "profileCount": sketch.profiles.count,
    }


def create_line_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    start_x_cm = payload_float(payload, "start_x_cm")
    start_y_cm = payload_float(payload, "start_y_cm")
    end_x_cm = payload_float(payload, "end_x_cm")
    end_y_cm = payload_float(payload, "end_y_cm")
    name = str(payload.get("name", "Line sketch")).strip() or "Line sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    line = sketch.sketchCurves.sketchLines.addByTwoPoints(
        adsk.core.Point3D.create(start_x_cm, start_y_cm, 0),
        adsk.core.Point3D.create(end_x_cm, end_y_cm, 0),
    )

    return {
        "ok": True,
        "created": "line_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "curve": serialize_sketch_curve(line, sketch.sketchCurves.count - 1),
        "profileCount": sketch.profiles.count,
    }


def create_arc_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    start_x_cm = payload_float(payload, "start_x_cm")
    start_y_cm = payload_float(payload, "start_y_cm")
    mid_x_cm = payload_float(payload, "mid_x_cm")
    mid_y_cm = payload_float(payload, "mid_y_cm")
    end_x_cm = payload_float(payload, "end_x_cm")
    end_y_cm = payload_float(payload, "end_y_cm")
    name = str(payload.get("name", "Arc sketch")).strip() or "Arc sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    arc = sketch.sketchCurves.sketchArcs.addByThreePoints(
        adsk.core.Point3D.create(start_x_cm, start_y_cm, 0),
        adsk.core.Point3D.create(mid_x_cm, mid_y_cm, 0),
        adsk.core.Point3D.create(end_x_cm, end_y_cm, 0),
    )

    return {
        "ok": True,
        "created": "arc_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "curve": serialize_sketch_curve(arc, sketch.sketchCurves.count - 1),
        "profileCount": sketch.profiles.count,
    }


def create_polyline_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    raw_points = payload.get("points_cm", [])
    is_closed = payload_bool(payload, "is_closed", False)
    name = str(payload.get("name", "Polyline sketch")).strip() or "Polyline sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    if not isinstance(raw_points, list) or len(raw_points) < 2:
        raise RuntimeError("points_cm must contain at least two [x, y] points.")

    points: list[tuple[float, float]] = []
    for raw_point in raw_points:
        if not isinstance(raw_point, list) or len(raw_point) != 2:
            raise RuntimeError("Each item in points_cm must be a two-item list: [x, y].")
        try:
            points.append((float(raw_point[0]), float(raw_point[1])))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Each coordinate in points_cm must be numeric.") from exc

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name

    created_curves = []
    for index in range(len(points) - 1):
        start_x_cm, start_y_cm = points[index]
        end_x_cm, end_y_cm = points[index + 1]
        line = sketch.sketchCurves.sketchLines.addByTwoPoints(
            adsk.core.Point3D.create(start_x_cm, start_y_cm, 0),
            adsk.core.Point3D.create(end_x_cm, end_y_cm, 0),
        )
        created_curves.append(serialize_sketch_curve(line, sketch.sketchCurves.count - 1))

    if is_closed:
        start_x_cm, start_y_cm = points[-1]
        end_x_cm, end_y_cm = points[0]
        line = sketch.sketchCurves.sketchLines.addByTwoPoints(
            adsk.core.Point3D.create(start_x_cm, start_y_cm, 0),
            adsk.core.Point3D.create(end_x_cm, end_y_cm, 0),
        )
        created_curves.append(serialize_sketch_curve(line, sketch.sketchCurves.count - 1))

    return {
        "ok": True,
        "created": "polyline_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "curveCount": sketch.sketchCurves.count,
        "curves": created_curves,
        "profileCount": sketch.profiles.count,
        "isClosed": is_closed,
    }


def create_polygon_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sides = payload_int(payload, "sides")
    radius_cm = payload_float(payload, "radius_cm")
    center_x_cm = payload_float(payload, "center_x_cm", 0.0)
    center_y_cm = payload_float(payload, "center_y_cm", 0.0)
    rotation_deg = payload_float(payload, "rotation_deg", 0.0)
    name = str(payload.get("name", "Polygon sketch")).strip() or "Polygon sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    if sides < 3 or sides > 360:
        raise RuntimeError("sides must be between 3 and 360.")
    if radius_cm <= 0:
        raise RuntimeError("radius_cm must be greater than zero.")

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    rotation_rad = math.radians(rotation_deg)
    points = [
        adsk.core.Point3D.create(
            center_x_cm + radius_cm * math.cos(rotation_rad + 2.0 * math.pi * index / sides),
            center_y_cm + radius_cm * math.sin(rotation_rad + 2.0 * math.pi * index / sides),
            0,
        )
        for index in range(sides)
    ]
    for index in range(sides):
        sketch.sketchCurves.sketchLines.addByTwoPoints(points[index], points[(index + 1) % sides])

    return {
        "ok": True,
        "created": "polygon_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "sides": sides,
        "radiusCm": radius_cm,
        "curveCount": sketch.sketchCurves.count,
        "profileCount": sketch.profiles.count,
    }


def create_slot_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    length_cm = payload_float(payload, "length_cm")
    width_cm = payload_float(payload, "width_cm")
    center_x_cm = payload_float(payload, "center_x_cm", 0.0)
    center_y_cm = payload_float(payload, "center_y_cm", 0.0)
    angle_deg = payload_float(payload, "angle_deg", 0.0)
    name = str(payload.get("name", "Slot sketch")).strip() or "Slot sketch"
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)

    if length_cm <= 0 or width_cm <= 0:
        raise RuntimeError("length_cm and width_cm must be greater than zero.")
    if length_cm <= width_cm:
        raise RuntimeError("length_cm must be greater than width_cm for a valid slot.")

    sketch = root.sketches.add(resolve_sketch_plane(root, plane_name, construction_plane_index))
    sketch.name = name
    angle_rad = math.radians(angle_deg)
    center = adsk.core.Point3D.create(center_x_cm, center_y_cm, 0)
    direction = adsk.core.Point3D.create(
        center_x_cm + (length_cm / 2.0) * math.cos(angle_rad),
        center_y_cm + (length_cm / 2.0) * math.sin(angle_rad),
        0,
    )
    entities = sketch.addCenterPointSlot(
        center,
        direction,
        adsk.core.ValueInput.createByReal(width_cm),
        True,
    )

    return {
        "ok": True,
        "created": "slot_sketch",
        "sketchName": sketch.name,
        "sketchIndex": root.sketches.count - 1,
        "lengthCm": length_cm,
        "widthCm": width_cm,
        "createdEntityCount": len(entities),
        "curveCount": sketch.sketchCurves.count,
        "profileCount": sketch.profiles.count,
    }


def offset_sketch_curves(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    offset_cm = payload_float(payload, "offset_cm")
    direction_x_cm = payload_float(payload, "direction_x_cm", 0.0)
    direction_y_cm = payload_float(payload, "direction_y_cm", 0.0)
    raw_indices = payload.get("curve_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("curve_indices must be a non-empty list.")
    if offset_cm == 0:
        raise RuntimeError("offset_cm must not be zero.")

    sketch = root_sketch_by_index(root, sketch_index)
    curves = adsk.core.ObjectCollection.create()
    for raw_index in raw_indices:
        curves.add(sketch_curve_by_index(sketch, int(raw_index)))
    direction_point = adsk.core.Point3D.create(direction_x_cm, direction_y_cm, 0)
    created = sketch.offset(curves, direction_point, offset_cm)

    return {
        "ok": True,
        "created": "sketch_offset",
        "sketchName": sketch.name,
        "offsetCm": offset_cm,
        "createdCurveCount": created.count,
        "curveCount": sketch.sketchCurves.count,
        "profileCount": sketch.profiles.count,
    }


def add_sketch_constraint(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    constraint_type = str(payload.get("constraint_type", "")).strip().lower()
    primary_index = payload_int(payload, "primary_curve_index")
    secondary_index = payload_int(payload, "secondary_curve_index", -1)
    sketch = root_sketch_by_index(root, sketch_index)
    primary = sketch_curve_by_index(sketch, primary_index)
    constraints = sketch.geometricConstraints

    single_methods = {
        "horizontal": constraints.addHorizontal,
        "vertical": constraints.addVertical,
    }
    pair_methods = {
        "parallel": constraints.addParallel,
        "perpendicular": constraints.addPerpendicular,
        "equal": constraints.addEqual,
        "tangent": constraints.addTangent,
        "concentric": constraints.addConcentric,
        "collinear": constraints.addCollinear,
    }
    if constraint_type in single_methods:
        constraint = single_methods[constraint_type](primary)
    elif constraint_type in pair_methods:
        if secondary_index < 0:
            raise RuntimeError(f"secondary_curve_index is required for {constraint_type}.")
        secondary = sketch_curve_by_index(sketch, secondary_index)
        constraint = pair_methods[constraint_type](primary, secondary)
    else:
        raise RuntimeError(
            "constraint_type must be one of: horizontal, vertical, parallel, perpendicular, equal, tangent, concentric, collinear."
        )

    return {
        "ok": constraint is not None,
        "created": "sketch_constraint",
        "constraintType": constraint_type,
        "objectType": getattr(constraint, "objectType", ""),
        "constraintCount": constraints.count,
        "isFullyConstrained": bool(getattr(sketch, "isFullyConstrained", False)),
    }


def add_sketch_dimension(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    curve_index = payload_int(payload, "curve_index")
    dimension_type = str(payload.get("dimension_type", "")).strip().lower()
    expression = str(payload.get("expression", "")).strip()
    text_x_cm = payload_float(payload, "text_x_cm", 1.0)
    text_y_cm = payload_float(payload, "text_y_cm", 1.0)
    if not expression:
        raise RuntimeError("expression is required.")

    sketch = root_sketch_by_index(root, sketch_index)
    curve = sketch_curve_by_index(sketch, curve_index)
    dimensions = sketch.sketchDimensions
    text_point = adsk.core.Point3D.create(text_x_cm, text_y_cm, 0)
    if dimension_type == "line_length":
        if curve.objectType != adsk.fusion.SketchLine.classType():
            raise RuntimeError("line_length requires a SketchLine curve.")
        dimension = dimensions.addDistanceDimension(
            curve.startSketchPoint,
            curve.endSketchPoint,
            adsk.fusion.DimensionOrientations.AlignedDimensionOrientation,
            text_point,
        )
    elif dimension_type == "diameter":
        dimension = dimensions.addDiameterDimension(curve, text_point)
    elif dimension_type == "radius":
        dimension = dimensions.addRadialDimension(curve, text_point)
    else:
        raise RuntimeError("dimension_type must be one of: line_length, diameter, radius.")

    dimension.parameter.expression = expression
    return {
        "ok": True,
        "created": "sketch_dimension",
        "dimensionType": dimension_type,
        "objectType": getattr(dimension, "objectType", ""),
        "dimensionCount": dimensions.count,
        "parameter": serialize_parameter(dimension.parameter),
    }


def create_offset_construction_plane(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    offset_cm = payload_float(payload, "offset_cm")
    name = str(payload.get("name", "Offset plane")).strip() or "Offset plane"
    reference_plane_index = payload_int(payload, "reference_plane_index", -1)
    reference_plane_name = str(payload.get("reference_plane_name", "xy")).strip().lower() or "xy"

    if reference_plane_index >= 0:
        reference_plane = custom_construction_plane_by_index(root, reference_plane_index)
    else:
        reference_plane = root_plane_by_name(root, reference_plane_name)

    construction_planes = root.constructionPlanes
    input_ = construction_planes.createInput()
    input_.setByOffset(reference_plane, adsk.core.ValueInput.createByReal(offset_cm))
    plane = construction_planes.add(input_)
    plane.name = name

    return {
        "ok": True,
        "created": "offset_construction_plane",
        "constructionPlane": serialize_construction_plane(plane, root.constructionPlanes.count - 1),
        "offsetCm": offset_cm,
        "referencePlaneName": reference_plane_name if reference_plane_index < 0 else None,
        "referencePlaneIndex": reference_plane_index if reference_plane_index >= 0 else None,
    }


def create_midplane(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    name = str(payload.get("name", "Midplane")).strip() or "Midplane"
    first_plane_name = str(payload.get("first_plane_name", "xy")).strip().lower() or "xy"
    first_plane_index = payload_int(payload, "first_plane_index", -1)
    second_plane_name = str(payload.get("second_plane_name", "xy")).strip().lower() or "xy"
    second_plane_index = payload_int(payload, "second_plane_index", -1)

    first_plane = resolve_construction_plane(root, first_plane_name, first_plane_index)
    second_plane = resolve_construction_plane(root, second_plane_name, second_plane_index)
    construction_planes = root.constructionPlanes
    input_ = construction_planes.createInput()
    if not input_.setByTwoPlanes(first_plane, second_plane):
        raise RuntimeError("Fusion rejected the two selected planes for midplane creation.")
    plane = construction_planes.add(input_)
    plane.name = name

    return {
        "ok": True,
        "created": "midplane",
        "constructionPlane": serialize_construction_plane(plane, root.constructionPlanes.count - 1),
    }


def create_angled_construction_plane(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    angle_deg = payload_float(payload, "angle_deg")
    name = str(payload.get("name", "Angled plane")).strip() or "Angled plane"
    axis_name = str(payload.get("axis_name", "x")).strip().lower() or "x"
    reference_plane_name = str(payload.get("reference_plane_name", "xy")).strip().lower() or "xy"
    reference_plane_index = payload_int(payload, "reference_plane_index", -1)

    axis = root_axis_by_name(root, axis_name)
    reference_plane = resolve_construction_plane(root, reference_plane_name, reference_plane_index)
    construction_planes = root.constructionPlanes
    input_ = construction_planes.createInput()
    angle = adsk.core.ValueInput.createByString(f"{angle_deg} deg")
    if not input_.setByAngle(axis, angle, reference_plane):
        raise RuntimeError(
            "Fusion rejected the angled plane. Verify that the selected origin axis lies on the reference plane."
        )
    plane = construction_planes.add(input_)
    plane.name = name

    return {
        "ok": True,
        "created": "angled_construction_plane",
        "constructionPlane": serialize_construction_plane(plane, root.constructionPlanes.count - 1),
        "angleDeg": angle_deg,
        "axisName": axis_name,
    }


def create_construction_point_from_sketch_point(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch = root_sketch_by_index(root, payload_int(payload, "sketch_index"))
    sketch_point = sketch_point_by_index(sketch, payload_int(payload, "sketch_point_index"))
    name = str(payload.get("name", "Construction point")).strip() or "Construction point"
    points = root.constructionPoints
    input_ = points.createInput()
    if not input_.setByPoint(sketch_point):
        raise RuntimeError("Fusion rejected the selected sketch point for construction point creation.")
    point = points.add(input_)
    point.name = name
    return {
        "ok": True,
        "created": "construction_point",
        "constructionPoint": serialize_construction_point(point, points.count - 1),
        "sourceSketchName": sketch.name,
    }


def create_construction_axis_by_two_points(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch = root_sketch_by_index(root, payload_int(payload, "sketch_index"))
    first_point = sketch_point_by_index(sketch, payload_int(payload, "first_point_index"))
    second_point = sketch_point_by_index(sketch, payload_int(payload, "second_point_index"))
    name = str(payload.get("name", "Construction axis")).strip() or "Construction axis"
    axes = root.constructionAxes
    input_ = axes.createInput()
    if not input_.setByTwoPoints(first_point, second_point):
        raise RuntimeError("Fusion rejected the selected points. Verify that they are not coincident.")
    axis = axes.add(input_)
    axis.name = name
    return {
        "ok": True,
        "created": "construction_axis",
        "constructionAxis": serialize_construction_axis(axis, axes.count - 1),
        "sourceSketchName": sketch.name,
    }


def create_construction_plane_by_three_points(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch = root_sketch_by_index(root, payload_int(payload, "sketch_index"))
    raw_indices = payload.get("point_indices")
    if not isinstance(raw_indices, list) or len(raw_indices) != 3:
        raise RuntimeError("point_indices must contain exactly three sketch point indices.")
    points = [sketch_point_by_index(sketch, int(index)) for index in raw_indices]
    name = str(payload.get("name", "Three point plane")).strip() or "Three point plane"
    planes = root.constructionPlanes
    input_ = planes.createInput()
    if not input_.setByThreePoints(points[0], points[1], points[2]):
        raise RuntimeError("Fusion rejected the selected points. Verify that they are distinct and non-collinear.")
    plane = planes.add(input_)
    plane.name = name
    return {
        "ok": True,
        "created": "three_point_construction_plane",
        "constructionPlane": serialize_construction_plane(plane, planes.count - 1),
        "sourceSketchName": sketch.name,
    }


def rename_construction_entity(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    entity_type = str(payload.get("entity_type", "")).strip().lower()
    index = payload_int(payload, "index")
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    entity = custom_construction_entity(root, entity_type, index)
    old_name = entity.name
    entity.name = name
    return {"ok": True, "entityType": entity_type, "index": index, "oldName": old_name, "name": entity.name}


def delete_construction_entity(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    entity_type = str(payload.get("entity_type", "")).strip().lower()
    index = payload_int(payload, "index")
    entity = custom_construction_entity(root, entity_type, index)
    name = entity.name
    deleted = bool(entity.deleteMe())
    return {"ok": deleted, "deleted": deleted, "entityType": entity_type, "index": index, "name": name}


def revolve_profile(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index")
    profile_index = payload_int(payload, "profile_index", 0)
    axis_name = str(payload.get("axis_name", "y")).strip().lower() or "y"
    angle_deg = payload_float(payload, "angle_deg", 360.0)
    is_symmetric = payload_bool(payload, "is_symmetric", False)
    operation = str(payload.get("operation", "new_body")).strip().lower() or "new_body"
    name = str(payload.get("name", "")).strip()

    sketch = root_sketch_by_index(root, sketch_index)
    if profile_index < 0 or profile_index >= sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {sketch.profiles.count}.")

    axis = root_axis_by_name(root, axis_name)
    revolves = root.features.revolveFeatures
    input_ = revolves.createInput(
        sketch.profiles.item(profile_index),
        axis,
        feature_operation_from_name(operation),
    )
    input_.setAngleExtent(
        is_symmetric,
        adsk.core.ValueInput.createByString(f"{angle_deg} deg"),
    )
    feature = revolves.add(input_)

    body = feature.bodies.item(0) if feature.bodies and feature.bodies.count else None
    if body and name:
        body.name = name

    return {
        "ok": True,
        "created": "revolve",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)) if body else None,
        "axisName": axis_name,
        "angleDeg": angle_deg,
        "isSymmetric": is_symmetric,
        "operation": operation,
    }


def sweep_profile(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    profile_sketch_index = payload_int(payload, "profile_sketch_index")
    profile_index = payload_int(payload, "profile_index", 0)
    path_sketch_index = payload_int(payload, "path_sketch_index")
    path_curve_index = payload_int(payload, "path_curve_index", 0)
    operation = str(payload.get("operation", "new_body")).strip().lower() or "new_body"
    is_chain = payload_bool(payload, "is_chain", True)
    name = str(payload.get("name", "")).strip()

    profile_sketch = root_sketch_by_index(root, profile_sketch_index)
    if profile_index < 0 or profile_index >= profile_sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {profile_sketch.profiles.count}.")

    path_sketch = root_sketch_by_index(root, path_sketch_index)
    path_curve = sketch_curve_by_index(path_sketch, path_curve_index)
    path = root.features.createPath(path_curve, is_chain)

    sweeps = root.features.sweepFeatures
    input_ = sweeps.createInput(
        profile_sketch.profiles.item(profile_index),
        path,
        feature_operation_from_name(operation),
    )
    feature = sweeps.add(input_)

    body = feature.bodies.item(0) if feature.bodies and feature.bodies.count else None
    if body and name:
        body.name = name

    return {
        "ok": True,
        "created": "sweep",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)) if body else None,
        "operation": operation,
        "isChain": is_chain,
    }


def create_box(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    width_cm = payload_float(payload, "width_cm")
    depth_cm = payload_float(payload, "depth_cm")
    height_cm = payload_float(payload, "height_cm")
    name = str(payload.get("name", "Box")).strip() or "Box"

    if width_cm <= 0 or depth_cm <= 0 or height_cm == 0:
        raise RuntimeError("width_cm and depth_cm must be positive, and height_cm must be non-zero.")

    sketches = root.sketches
    sketch = sketches.add(root.xYConstructionPlane)
    sketch.name = f"{name} sketch"

    half_width = width_cm / 2.0
    half_depth = depth_cm / 2.0
    lines = sketch.sketchCurves.sketchLines
    lines.addTwoPointRectangle(
        adsk.core.Point3D.create(-half_width, -half_depth, 0),
        adsk.core.Point3D.create(half_width, half_depth, 0),
    )

    if sketch.profiles.count < 1:
        raise RuntimeError("Failed to create a closed rectangle profile.")

    extrude = add_extrude_from_profile(root, sketch.profiles.item(0), height_cm)
    body = extrude.bodies.item(0)
    body.name = name

    return {
        "ok": True,
        "created": "box",
        "body": serialize_body(body, root.bRepBodies.count - 1),
    }


def create_plate_with_holes(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    width_cm = payload_float(payload, "width_cm")
    depth_cm = payload_float(payload, "depth_cm")
    height_cm = payload_float(payload, "height_cm")
    hole_diameter_cm = payload_float(payload, "hole_diameter_cm")
    raw_centers = payload.get("hole_centers_cm")
    name = str(payload.get("name", "Plate")).strip() or "Plate"
    if width_cm <= 0 or depth_cm <= 0 or height_cm <= 0 or hole_diameter_cm <= 0:
        raise RuntimeError("Plate dimensions and hole_diameter_cm must be greater than zero.")
    if not isinstance(raw_centers, list) or not raw_centers:
        raise RuntimeError("hole_centers_cm must be a non-empty list of [x, y] coordinates.")

    centers = []
    for raw_center in raw_centers:
        if not isinstance(raw_center, list) or len(raw_center) != 2:
            raise RuntimeError("Each hole center must be a two-item list: [x, y].")
        centers.append((float(raw_center[0]), float(raw_center[1])))

    plate_result = create_box(
        {"width_cm": width_cm, "depth_cm": depth_cm, "height_cm": height_cm, "name": name}
    )
    plate_body = root_body_by_index(root, int(plate_result["body"]["index"]))
    sketch = root.sketches.add(root.xYConstructionPlane)
    sketch.name = f"{name} holes"
    for x_cm, y_cm in centers:
        sketch.sketchCurves.sketchCircles.addByCenterRadius(
            adsk.core.Point3D.create(x_cm, y_cm, 0),
            hole_diameter_cm / 2.0,
        )
    if sketch.profiles.count != len(centers):
        raise RuntimeError(
            "Hole profiles overlap or fall outside the plate boundary. Use separated centers inside the plate."
        )
    profiles = adsk.core.ObjectCollection.create()
    for index in range(sketch.profiles.count):
        profiles.add(sketch.profiles.item(index))
    extrudes = root.features.extrudeFeatures
    input_ = extrudes.createInput(profiles, adsk.fusion.FeatureOperations.CutFeatureOperation)
    input_.setDistanceExtent(False, adsk.core.ValueInput.createByReal(height_cm))
    cut_feature = extrudes.add(input_)
    return {
        "ok": True,
        "created": "plate_with_holes",
        "body": serialize_body(plate_body, body_index_from_reference(root, plate_body)),
        "holeCount": len(centers),
        "holeDiameterCm": hole_diameter_cm,
        "cutFeatureName": cut_feature.name,
    }


def create_printable_svg_plate(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))
    if not input_path or not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")
    if os.path.splitext(input_path)[1].lower() != ".svg":
        raise RuntimeError("input_path must point to an .svg file.")

    plate_width_cm = payload_float(payload, "plate_width_cm", 20.0)
    plate_depth_cm = payload_float(payload, "plate_depth_cm", 10.0)
    plate_thickness_cm = payload_float(payload, "plate_thickness_cm", 0.3)
    feature_height_cm = payload_float(payload, "feature_height_cm", 0.08)
    svg_scale = payload_float(payload, "svg_scale", 1.0)
    svg_x_cm = payload_float(payload, "svg_x_cm", 0.0)
    svg_y_cm = payload_float(payload, "svg_y_cm", 0.0)
    min_profile_area_cm2 = payload_float(payload, "min_profile_area_cm2", 0.0)
    max_profiles = payload_int(payload, "max_profiles", 200)
    name = str(payload.get("name", "Printable SVG Plate")).strip() or "Printable SVG Plate"
    mode = str(payload.get("mode", "raised_join")).strip().lower() or "raised_join"
    profile_selection = str(payload.get("profile_selection", "all")).strip().lower() or "all"

    if plate_width_cm <= 0 or plate_depth_cm <= 0 or plate_thickness_cm <= 0:
        raise RuntimeError("plate_width_cm, plate_depth_cm, and plate_thickness_cm must be greater than zero.")
    if feature_height_cm <= 0:
        raise RuntimeError("feature_height_cm must be greater than zero.")
    if svg_scale <= 0:
        raise RuntimeError("svg_scale must be greater than zero.")
    if max_profiles <= 0:
        raise RuntimeError("max_profiles must be greater than zero.")
    if min_profile_area_cm2 < 0:
        raise RuntimeError("min_profile_area_cm2 must be greater than or equal to zero.")

    modes = {
        "raised_join": ("join", feature_height_cm),
        "raised_new_body": ("new_body", feature_height_cm),
        "engrave_cut": ("cut", -feature_height_cm),
        "cut_through": ("cut", -(plate_thickness_cm + 0.01)),
    }
    if mode not in modes:
        raise RuntimeError("mode must be one of: raised_join, raised_new_body, engrave_cut, cut_through.")
    operation, distance_cm = modes[mode]
    if profile_selection not in {"all", "largest", "area_desc", "outer_only"}:
        raise RuntimeError("profile_selection must be one of: all, largest, area_desc, outer_only.")

    plate_result = create_box(
        {
            "width_cm": plate_width_cm,
            "depth_cm": plate_depth_cm,
            "height_cm": plate_thickness_cm,
            "name": name,
        }
    )
    plate_body = root_body_by_index(root, int(plate_result["body"]["index"]))

    planes = root.constructionPlanes
    plane_input = planes.createInput()
    plane_input.setByOffset(
        root.xYConstructionPlane,
        adsk.core.ValueInput.createByReal(plate_thickness_cm),
    )
    top_plane = planes.add(plane_input)
    top_plane.name = f"{name} SVG plane"
    try:
        top_plane.isVisible = False
    except Exception:
        pass

    sketch = root.sketches.add(top_plane)
    sketch.name = f"{name} SVG"
    imported = bool(sketch.importSVG(input_path, svg_x_cm, svg_y_cm, svg_scale))
    if not imported:
        try:
            sketch.deleteMe()
        except Exception:
            pass
        raise RuntimeError("Fusion failed to import the SVG file.")

    profile_count = sketch.profiles.count
    if profile_count < 1:
        raise RuntimeError("The imported SVG did not create any closed profiles to extrude.")

    raw_profile_indices = payload.get("profile_indices")
    if raw_profile_indices is None:
        profile_infos = [serialize_profile(sketch.profiles.item(index), index) for index in range(profile_count)]
        selectable_profiles = [
            profile
            for profile in profile_infos
            if numeric_volume_cm3(profile.get("areaCm2")) >= min_profile_area_cm2
        ]
        if profile_selection == "outer_only":
            selectable_profiles = [profile for profile in selectable_profiles if int(profile.get("innerLoopCount") or 0) == 0]
        if profile_selection in {"largest", "area_desc"}:
            selectable_profiles.sort(
                key=lambda profile: numeric_volume_cm3(profile.get("areaCm2")),
                reverse=True,
            )
        if profile_selection == "largest":
            selectable_profiles = selectable_profiles[:1]

        selected_indices = [int(profile["index"]) for profile in selectable_profiles]
        if not selected_indices:
            raise RuntimeError(
                "No SVG profiles matched profile_selection and min_profile_area_cm2. "
                "Inspect the sketch with fusion_list_sketch_profiles or lower min_profile_area_cm2."
            )
    else:
        if not isinstance(raw_profile_indices, list) or not raw_profile_indices:
            raise RuntimeError("profile_indices must be a non-empty list of profile indexes when supplied.")
        selected_indices = []
        for raw_index in raw_profile_indices:
            try:
                selected_indices.append(int(raw_index))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("profile_indices must contain integers.") from exc

    if len(selected_indices) > max_profiles:
        raise RuntimeError(
            f"Selected {len(selected_indices)} profiles, which is greater than max_profiles {max_profiles}."
        )

    profiles = adsk.core.ObjectCollection.create()
    for profile_index in selected_indices:
        if profile_index < 0 or profile_index >= profile_count:
            raise RuntimeError(f"profile index out of range. Available profiles: {profile_count}.")
        profiles.add(sketch.profiles.item(profile_index))

    extrudes = root.features.extrudeFeatures
    extrude_input = extrudes.createInput(profiles, feature_operation_from_name(operation))
    extrude_input.setDistanceExtent(False, adsk.core.ValueInput.createByReal(distance_cm))
    feature = extrudes.add(extrude_input)
    feature.name = f"{name} SVG {mode}"

    result_bodies = []
    for index in range(feature.bodies.count):
        body = feature.bodies.item(index)
        if mode == "raised_new_body":
            body.name = f"{name} relief {index + 1}"
        result_bodies.append(serialize_body(body, body_index_from_reference(root, body)))

    return {
        "ok": True,
        "created": "printable_svg_plate",
        "mode": mode,
        "operation": operation,
        "inputPath": input_path,
        "plateBody": serialize_body(plate_body, body_index_from_reference(root, plate_body)),
        "sketch": serialize_sketch(sketch, root.sketches.count - 1),
        "constructionPlane": serialize_construction_plane(top_plane, root.constructionPlanes.count - 1),
        "profileCount": profile_count,
        "extrudedProfileCount": len(selected_indices),
        "selectedProfileIndices": selected_indices,
        "profileSelection": "manual" if raw_profile_indices is not None else profile_selection,
        "minProfileAreaCm2": min_profile_area_cm2,
        "featureName": feature.name,
        "resultBodies": result_bodies,
        "printabilityReport": basic_printability_report({"min_volume_cm3": 0.001, "include_hidden": False}),
        "warning": (
            "Nested SVG islands and holes may need profile_indices selection for exact logo semantics."
            if raw_profile_indices is None and profile_count > len(selected_indices)
            else ""
        ),
    }


def create_cylinder(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    radius_cm = payload_float(payload, "radius_cm")
    height_cm = payload_float(payload, "height_cm")
    name = str(payload.get("name", "Cylinder")).strip() or "Cylinder"

    if radius_cm <= 0 or height_cm == 0:
        raise RuntimeError("radius_cm must be positive, and height_cm must be non-zero.")

    sketch = root.sketches.add(root.xYConstructionPlane)
    sketch.name = f"{name} sketch"
    sketch.sketchCurves.sketchCircles.addByCenterRadius(
        adsk.core.Point3D.create(0, 0, 0),
        radius_cm,
    )

    if sketch.profiles.count < 1:
        raise RuntimeError("Failed to create a closed circle profile.")

    extrude = add_extrude_from_profile(root, sketch.profiles.item(0), height_cm)
    body = extrude.bodies.item(0)
    body.name = name

    return {
        "ok": True,
        "created": "cylinder",
        "body": serialize_body(body, root.bRepBodies.count - 1),
    }


def extrude_profile(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index")
    profile_index = payload_int(payload, "profile_index", 0)
    distance_cm = payload_float(payload, "distance_cm")
    operation = str(payload.get("operation", "new_body")).strip() or "new_body"
    name = str(payload.get("name", "")).strip()

    sketch = root_sketch_by_index(root, sketch_index)
    if profile_index < 0 or profile_index >= sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {sketch.profiles.count}.")

    extrude = add_extrude_from_profile(root, sketch.profiles.item(profile_index), distance_cm, operation)
    body = extrude.bodies.item(0) if extrude.bodies.count else None
    if body and name:
        body.name = name

    return {
        "ok": True,
        "created": "extrude",
        "featureName": extrude.name,
        "body": serialize_body(body, root.bRepBodies.count - 1) if body else None,
    }


def create_hole(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    x_cm = payload_float(payload, "x_cm", 0.0)
    y_cm = payload_float(payload, "y_cm", 0.0)
    diameter_cm = payload_float(payload, "diameter_cm")
    depth_cm = payload_float(payload, "depth_cm")
    name = str(payload.get("name", "Hole")).strip() or "Hole"

    if diameter_cm <= 0 or depth_cm <= 0:
        raise RuntimeError("diameter_cm and depth_cm must be positive.")

    sketch = root.sketches.add(root.xYConstructionPlane)
    sketch.name = f"{name} sketch"
    sketch.sketchCurves.sketchCircles.addByCenterRadius(
        adsk.core.Point3D.create(x_cm, y_cm, 0),
        diameter_cm / 2.0,
    )

    if sketch.profiles.count < 1:
        raise RuntimeError("Failed to create a closed hole profile.")

    extrude = add_extrude_from_profile(root, sketch.profiles.item(0), abs(depth_cm), "cut")

    return {
        "ok": True,
        "created": "hole",
        "featureName": extrude.name,
        "sketchName": sketch.name,
    }


def fillet_edges(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    radius_cm = payload_float(payload, "radius_cm")
    edge_indices = payload.get("edge_indices", [])

    if radius_cm <= 0:
        raise RuntimeError("radius_cm must be positive.")
    if not isinstance(edge_indices, list) or not edge_indices:
        raise RuntimeError("edge_indices must be a non-empty list.")

    edges = adsk.core.ObjectCollection.create()
    for raw_index in edge_indices:
        index = int(raw_index)
        if index < 0 or index >= body.edges.count:
            raise RuntimeError(f"edge index out of range: {index}. Available edges: {body.edges.count}.")
        edges.add(body.edges.item(index))

    fillets = root.features.filletFeatures
    input_ = fillets.createInput()
    input_.addConstantRadiusEdgeSet(edges, adsk.core.ValueInput.createByReal(radius_cm), True)
    feature = fillets.add(input_)

    return {
        "ok": True,
        "created": "fillet",
        "featureName": feature.name,
        "edgeCount": edges.count,
    }


def chamfer_edges(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    distance_cm = payload_float(payload, "distance_cm")
    edge_indices = payload.get("edge_indices", [])

    if distance_cm <= 0:
        raise RuntimeError("distance_cm must be positive.")
    if not isinstance(edge_indices, list) or not edge_indices:
        raise RuntimeError("edge_indices must be a non-empty list.")

    edges = adsk.core.ObjectCollection.create()
    for raw_index in edge_indices:
        index = int(raw_index)
        if index < 0 or index >= body.edges.count:
            raise RuntimeError(f"edge index out of range: {index}. Available edges: {body.edges.count}.")
        edges.add(body.edges.item(index))

    chamfers = root.features.chamferFeatures
    input_ = chamfers.createInput(edges, True)
    input_.setToEqualDistance(adsk.core.ValueInput.createByReal(distance_cm))
    feature = chamfers.add(input_)

    return {
        "ok": True,
        "created": "chamfer",
        "featureName": feature.name,
        "edgeCount": edges.count,
    }


def set_body_appearance(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    appearance_name = str(payload.get("appearance_name", "")).strip()

    if not appearance_name:
        raise RuntimeError("appearance_name is required.")

    material_libraries = APP.materialLibraries
    for library_index in range(material_libraries.count):
        library = material_libraries.item(library_index)
        appearance = library.appearances.itemByName(appearance_name)
        if appearance:
            body.appearance = appearance
            return {
                "ok": True,
                "body": body.name,
                "appearance": appearance.name,
                "library": library.name,
            }

    raise RuntimeError(f"Appearance not found: {appearance_name}")


def rename_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    name = str(payload.get("name", "")).strip()

    if not name:
        raise RuntimeError("name is required.")

    body.name = name

    return {
        "ok": True,
        "body": serialize_body(body, payload_int(payload, "body_index", 0)),
    }


def set_body_visibility(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    is_visible = payload_bool(payload, "is_visible")

    body.isVisible = is_visible

    return {
        "ok": True,
        "body": serialize_body(body, body_index),
    }


def combine_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    target_body_index = payload_int(payload, "target_body_index", 0)
    target_body = root_body_by_index(root, target_body_index)
    raw_tool_body_indices = payload.get("tool_body_indices", [])
    keep_tool_bodies = payload_bool(payload, "keep_tool_bodies", False)
    operation_name = str(payload.get("operation", "join")).strip().lower() or "join"

    if operation_name not in {"join", "cut", "intersect"}:
        raise RuntimeError("operation must be one of: join, cut, intersect.")

    if not isinstance(raw_tool_body_indices, list) or not raw_tool_body_indices:
        raise RuntimeError("tool_body_indices must be a non-empty list.")

    tool_bodies = adsk.core.ObjectCollection.create()
    for raw_index in raw_tool_body_indices:
        tool_index = int(raw_index)
        if tool_index == target_body_index:
            raise RuntimeError("tool_body_indices cannot include the target_body_index.")
        tool_bodies.add(root_body_by_index(root, tool_index))

    combines = root.features.combineFeatures
    input_ = combines.createInput(target_body, tool_bodies)
    input_.operation = feature_operation_from_name(operation_name)
    input_.isKeepToolBodies = keep_tool_bodies
    feature = combines.add(input_)

    return {
        "ok": True,
        "created": "combine",
        "featureName": feature.name,
        "operation": operation_name,
        "keepToolBodies": keep_tool_bodies,
        "bodyCount": root.bRepBodies.count,
        "targetBody": serialize_body(target_body, body_index_from_reference(root, target_body)),
    }


def shell_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    inside_thickness_cm = payload_float(payload, "inside_thickness_cm", 0.0)
    outside_thickness_cm = payload_float(payload, "outside_thickness_cm", 0.0)
    is_tangent_chain = payload_bool(payload, "is_tangent_chain", True)
    raw_remove_face_indices = payload.get("remove_face_indices", [])

    if inside_thickness_cm <= 0 and outside_thickness_cm <= 0:
        raise RuntimeError("At least one of inside_thickness_cm or outside_thickness_cm must be positive.")
    if not isinstance(raw_remove_face_indices, list):
        raise RuntimeError("remove_face_indices must be a list.")

    input_entities = adsk.core.ObjectCollection.create()
    if raw_remove_face_indices:
        for raw_face_index in raw_remove_face_indices:
            input_entities.add(body_face_by_index(body, int(raw_face_index)))
    else:
        input_entities.add(body)

    shells = root.features.shellFeatures
    input_ = shells.createInput(input_entities, is_tangent_chain)
    if inside_thickness_cm > 0:
        input_.insideThickness = adsk.core.ValueInput.createByReal(inside_thickness_cm)
    if outside_thickness_cm > 0:
        input_.outsideThickness = adsk.core.ValueInput.createByReal(outside_thickness_cm)
    feature = shells.add(input_)

    return {
        "ok": True,
        "created": "shell",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)),
        "insideThicknessCm": inside_thickness_cm,
        "outsideThicknessCm": outside_thickness_cm,
    }


def mirror_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    plane_name = str(payload.get("plane_name", "yz")).strip().lower() or "yz"
    body_indices = payload.get("body_indices", [])
    is_combine = payload_bool(payload, "is_combine", False)

    bodies = collect_root_bodies(root, body_indices)
    mirror_plane = root_plane_by_name(root, plane_name)

    mirrors = root.features.mirrorFeatures
    input_ = mirrors.createInput(bodies, mirror_plane)
    input_.isCombine = is_combine
    feature = mirrors.add(input_)

    return {
        "ok": True,
        "created": "mirror",
        "featureName": feature.name,
        "planeName": plane_name,
        "isCombine": is_combine,
        "bodyCount": root.bRepBodies.count,
    }


def rectangular_pattern_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    direction_one_axis = str(payload.get("direction_one_axis", "x")).strip().lower() or "x"
    quantity_one = payload_int(payload, "quantity_one")
    distance_one_cm = payload_float(payload, "distance_one_cm")
    distance_type_name = str(payload.get("distance_type", "spacing")).strip().lower() or "spacing"
    direction_two_axis = str(payload.get("direction_two_axis", "")).strip().lower()
    quantity_two = payload_int(payload, "quantity_two", 1)
    distance_two_cm = payload_float(payload, "distance_two_cm", 0.0)

    if quantity_one < 1:
        raise RuntimeError("quantity_one must be at least 1.")
    if direction_two_axis and quantity_two < 1:
        raise RuntimeError("quantity_two must be at least 1 when direction_two_axis is provided.")

    bodies = collect_root_bodies(root, body_indices)
    direction_one = root_axis_by_name(root, direction_one_axis)
    patterns = root.features.rectangularPatternFeatures
    input_ = patterns.createInput(
        bodies,
        direction_one,
        adsk.core.ValueInput.createByString(str(quantity_one)),
        adsk.core.ValueInput.createByReal(distance_one_cm),
        pattern_distance_type_from_name(distance_type_name),
    )

    if direction_two_axis:
        input_.directionTwoEntity = root_axis_by_name(root, direction_two_axis)
        input_.quantityTwo = adsk.core.ValueInput.createByString(str(quantity_two))
        input_.distanceTwo = adsk.core.ValueInput.createByReal(distance_two_cm)

    feature = patterns.add(input_)

    return {
        "ok": True,
        "created": "rectangular_pattern",
        "featureName": feature.name,
        "distanceType": distance_type_name,
        "directionOneAxis": direction_one_axis,
        "directionTwoAxis": direction_two_axis or None,
        "bodyCount": root.bRepBodies.count,
    }


def loft_profiles(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    raw_sketch_indices = payload.get("sketch_indices", [])
    raw_profile_indices = payload.get("profile_indices", [])
    operation = str(payload.get("operation", "new_body")).strip().lower() or "new_body"
    is_closed = payload_bool(payload, "is_closed", False)
    name = str(payload.get("name", "")).strip()

    if not isinstance(raw_sketch_indices, list) or len(raw_sketch_indices) < 2:
        raise RuntimeError("sketch_indices must contain at least two sketches.")
    if raw_profile_indices and len(raw_profile_indices) != len(raw_sketch_indices):
        raise RuntimeError("profile_indices must have the same length as sketch_indices when provided.")

    lofts = root.features.loftFeatures
    input_ = lofts.createInput(feature_operation_from_name(operation))
    sections = input_.loftSections

    for position, raw_sketch_index in enumerate(raw_sketch_indices):
        sketch = root_sketch_by_index(root, int(raw_sketch_index))
        profile_index = int(raw_profile_indices[position]) if raw_profile_indices else 0
        if profile_index < 0 or profile_index >= sketch.profiles.count:
            raise RuntimeError(
                f"profile_index out of range for sketch {raw_sketch_index}. Available profiles: {sketch.profiles.count}."
            )
        sections.add(sketch.profiles.item(profile_index))

    input_.isClosed = is_closed
    feature = lofts.add(input_)

    body = feature.bodies.item(0) if feature.bodies and feature.bodies.count else None
    if body and name:
        body.name = name

    return {
        "ok": True,
        "created": "loft",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)) if body else None,
        "operation": operation,
        "isClosed": is_closed,
    }


def scale_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    scale_factor = payload_float(payload, "scale_factor")

    if scale_factor <= 0:
        raise RuntimeError("scale_factor must be positive.")

    bodies = collect_root_bodies(root, body_indices)
    scales = root.features.scaleFeatures
    input_ = scales.createInput(
        bodies,
        root.originConstructionPoint,
        adsk.core.ValueInput.createByReal(scale_factor),
    )
    feature = scales.add(input_)

    scaled_bodies = []
    for raw_index in body_indices:
        body_index = int(raw_index)
        scaled_bodies.append(serialize_body(root_body_by_index(root, body_index), body_index))

    return {
        "ok": True,
        "created": "scale",
        "featureName": feature.name if feature else None,
        "scaleFactor": scale_factor,
        "bodies": scaled_bodies,
    }


def split_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)
    is_splitting_tool_extended = payload_bool(payload, "is_splitting_tool_extended", True)

    if not isinstance(body_indices, list) or not body_indices:
        raise RuntimeError("body_indices must be a non-empty list.")

    if len(body_indices) == 1:
        split_bodies: Any = root_body_by_index(root, int(body_indices[0]))
    else:
        split_bodies = collect_root_bodies(root, body_indices)

    splitting_tool = resolve_sketch_plane(root, plane_name, construction_plane_index)
    splits = root.features.splitBodyFeatures
    input_ = splits.createInput(
        split_bodies,
        splitting_tool,
        is_splitting_tool_extended,
    )
    feature = splits.add(input_)

    bodies = []
    for index in range(root.bRepBodies.count):
        bodies.append(serialize_body(root.bRepBodies.item(index), index))

    return {
        "ok": True,
        "created": "split_body",
        "featureName": feature.name if feature else None,
        "planeName": plane_name if construction_plane_index < 0 else None,
        "constructionPlaneIndex": construction_plane_index if construction_plane_index >= 0 else None,
        "isSplittingToolExtended": is_splitting_tool_extended,
        "bodyCount": root.bRepBodies.count,
        "bodies": bodies,
    }


def draft_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    face_indices = payload.get("face_indices", [])
    plane_name = str(payload.get("plane_name", "xy")).strip().lower() or "xy"
    construction_plane_index = payload_int(payload, "construction_plane_index", -1)
    angle_deg = payload_float(payload, "angle_deg")
    is_tangent_chain = payload_bool(payload, "is_tangent_chain", True)
    is_direction_flipped = payload_bool(payload, "is_direction_flipped", False)
    is_symmetric = payload_bool(payload, "is_symmetric", False)

    if not isinstance(face_indices, list) or not face_indices:
        raise RuntimeError("face_indices must be a non-empty list.")

    input_faces = []
    for raw_index in face_indices:
        input_faces.append(body_face_by_index(body, int(raw_index)))

    draft_plane = resolve_sketch_plane(root, plane_name, construction_plane_index)
    drafts = root.features.draftFeatures
    input_ = drafts.createInput(input_faces, draft_plane, is_tangent_chain)
    input_.setSingleAngle(
        is_symmetric,
        adsk.core.ValueInput.createByString(f"{angle_deg} deg"),
    )
    input_.isDirectionFlipped = is_direction_flipped
    feature = drafts.add(input_)

    return {
        "ok": True,
        "created": "draft",
        "featureName": feature.name if feature else None,
        "body": serialize_body(body, body_index_from_reference(root, body)),
        "faceCount": len(input_faces),
        "angleDeg": angle_deg,
        "isTangentChain": is_tangent_chain,
        "isDirectionFlipped": is_direction_flipped,
        "isSymmetric": is_symmetric,
        "planeName": plane_name if construction_plane_index < 0 else None,
        "constructionPlaneIndex": construction_plane_index if construction_plane_index >= 0 else None,
    }


def thread_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    raw_face_indices = payload.get("face_indices")
    if not isinstance(raw_face_indices, list) or not raw_face_indices:
        raise RuntimeError("face_indices must be a non-empty list.")

    faces = adsk.core.ObjectCollection.create()
    selected_faces = []
    for raw_index in raw_face_indices:
        face = body_face_by_index(body, int(raw_index))
        geometry = face.geometry
        if getattr(geometry, "surfaceType", None) != adsk.core.SurfaceTypes.CylinderSurfaceType:
            raise RuntimeError(f"Face {raw_index} is not cylindrical and cannot receive a straight thread.")
        faces.add(face)
        selected_faces.append(face)

    is_internal = payload_bool(payload, "is_internal", False)
    is_right_handed = payload_bool(payload, "is_right_handed", True)
    thread_type = str(payload.get("thread_type", "")).strip()
    designation = str(payload.get("thread_designation", "")).strip()
    thread_class = str(payload.get("thread_class", "")).strip()
    thread_features = root.features.threadFeatures

    try:
        query = adsk.fusion.ThreadDataQuery.create()
    except Exception:
        query = thread_features.threadDataQuery

    if not thread_type:
        thread_types = query.allThreadTypes
        if not thread_types:
            raise RuntimeError("Fusion returned no installed thread types.")
        thread_type = thread_types[0]

    if not designation or not thread_class:
        model_diameter = float(selected_faces[0].geometry.radius) * 2.0
        recommended, recommended_designation, recommended_class = query.recommendThreadData(
            model_diameter,
            is_internal,
            thread_type,
        )
        if not recommended:
            raise RuntimeError(
                "Fusion could not recommend thread data for the selected face. Supply thread_type, thread_designation, and thread_class explicitly."
            )
        designation = designation or recommended_designation
        thread_class = thread_class or recommended_class

    try:
        thread_info = adsk.fusion.ThreadInfo.create(
            False,
            is_internal,
            thread_type,
            designation,
            thread_class,
            is_right_handed,
        )
    except Exception:
        thread_info = thread_features.createThreadInfo(
            is_internal,
            thread_type,
            designation,
            thread_class,
        )

    if thread_info is None:
        raise RuntimeError("Fusion could not create ThreadInfo from the selected thread data.")
    input_ = thread_features.createInput(faces, thread_info)
    is_modeled = payload_bool(payload, "is_modeled", False)
    input_.isModeled = is_modeled
    input_.isFullLength = payload_bool(payload, "is_full_length", True)
    if hasattr(input_, "isRightHanded"):
        try:
            input_.isRightHanded = is_right_handed
        except Exception:
            pass
    if not input_.isFullLength:
        thread_length_cm = payload_float(payload, "thread_length_cm", 0.0)
        if thread_length_cm <= 0:
            raise RuntimeError("thread_length_cm must be greater than zero when is_full_length is false.")
        input_.threadLength = adsk.core.ValueInput.createByReal(thread_length_cm)
        input_.threadOffset = adsk.core.ValueInput.createByReal(payload_float(payload, "thread_offset_cm", 0.0))

    feature = thread_features.add(input_)
    return {
        "ok": feature is not None,
        "created": "thread",
        "featureName": feature.name,
        "body": serialize_body(body, body_index),
        "faceIndices": [int(index) for index in raw_face_indices],
        "threadType": thread_type,
        "threadDesignation": designation,
        "threadClass": thread_class,
        "isInternal": is_internal,
        "isModeled": is_modeled,
    }


def thicken_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    raw_face_indices = payload.get("face_indices")
    if not isinstance(raw_face_indices, list) or not raw_face_indices:
        raise RuntimeError("face_indices must be a non-empty list.")
    thickness_cm = payload_float(payload, "thickness_cm")
    if thickness_cm == 0:
        raise RuntimeError("thickness_cm must not be zero.")

    faces = adsk.core.ObjectCollection.create()
    for raw_index in raw_face_indices:
        faces.add(body_face_by_index(body, int(raw_index)))
    thicken_features = root.features.thickenFeatures
    input_ = thicken_features.createInput(
        faces,
        adsk.core.ValueInput.createByReal(thickness_cm),
        payload_bool(payload, "is_symmetric", False),
        feature_operation_from_name(str(payload.get("operation", "new_body"))),
        payload_bool(payload, "is_chain_selection", True),
    )
    feature = thicken_features.add(input_)
    result_bodies = [
        serialize_body(feature.bodies.item(index), body_index_from_reference(root, feature.bodies.item(index)))
        for index in range(feature.bodies.count)
    ]
    return {
        "ok": feature is not None,
        "created": "thicken",
        "featureName": feature.name,
        "thicknessCm": thickness_cm,
        "resultBodies": result_bodies,
    }


def replace_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    source_body_index = payload_int(payload, "source_body_index", 0)
    target_body_index = payload_int(payload, "target_body_index", 1)
    source_body = root_body_by_index(root, source_body_index)
    target_body = root_body_by_index(root, target_body_index)
    raw_source_indices = payload.get("source_face_indices")
    if not isinstance(raw_source_indices, list) or not raw_source_indices:
        raise RuntimeError("source_face_indices must be a non-empty list.")

    source_faces = adsk.core.ObjectCollection.create()
    for raw_index in raw_source_indices:
        source_faces.add(body_face_by_index(source_body, int(raw_index)))
    target_face = body_face_by_index(target_body, payload_int(payload, "target_face_index"))
    replace_features = root.features.replaceFaceFeatures
    input_ = replace_features.createInput(
        source_faces,
        payload_bool(payload, "is_tangent_chain", True),
        target_face,
    )
    feature = replace_features.add(input_)
    return {
        "ok": feature is not None,
        "created": "replace_face",
        "featureName": feature.name,
        "sourceBody": serialize_body(source_body, source_body_index),
        "targetBody": serialize_body(target_body, target_body_index),
    }


def patch_profile(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch = root_sketch_by_index(root, payload_int(payload, "sketch_index"))
    profile_index = payload_int(payload, "profile_index", 0)
    if profile_index < 0 or profile_index >= sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {sketch.profiles.count}.")
    patches = root.features.patchFeatures
    input_ = patches.createInput(
        sketch.profiles.item(profile_index),
        adsk.fusion.FeatureOperations.NewBodyFeatureOperation,
    )
    feature = patches.add(input_)
    body = feature.bodies.item(0) if feature.bodies.count else None
    name = str(payload.get("name", "")).strip()
    if body and name:
        body.name = name
    return {
        "ok": True,
        "created": "patch_surface",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)) if body else None,
    }


def stitch_surface_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    raw_indices = payload.get("body_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("body_indices must be a non-empty list.")
    surfaces = adsk.core.ObjectCollection.create()
    for raw_index in raw_indices:
        body = root_body_by_index(root, int(raw_index))
        if body.isSolid:
            raise RuntimeError(f"Body {raw_index} is solid; stitch requires open surface bodies.")
        surfaces.add(body)
    tolerance_cm = payload_float(payload, "tolerance_cm", 0.001)
    if tolerance_cm <= 0:
        raise RuntimeError("tolerance_cm must be greater than zero.")
    stitches = root.features.stitchFeatures
    input_ = stitches.createInput(
        surfaces,
        adsk.core.ValueInput.createByReal(tolerance_cm),
        adsk.fusion.FeatureOperations.NewBodyFeatureOperation,
    )
    feature = stitches.add(input_)
    bodies = [
        serialize_body(feature.bodies.item(index), body_index_from_reference(root, feature.bodies.item(index)))
        for index in range(feature.bodies.count)
    ]
    return {"ok": True, "created": "stitch", "featureName": feature.name, "resultBodies": bodies}


def unstitch_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    raw_indices = payload.get("face_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("face_indices must be a non-empty list.")
    faces = adsk.core.ObjectCollection.create()
    for raw_index in raw_indices:
        faces.add(body_face_by_index(body, int(raw_index)))
    feature = root.features.unstitchFeatures.add(
        faces,
        payload_bool(payload, "is_chain_selection", True),
    )
    bodies = [
        serialize_body(feature.bodies.item(index), body_index_from_reference(root, feature.bodies.item(index)))
        for index in range(feature.bodies.count)
    ]
    return {"ok": True, "created": "unstitch", "featureName": feature.name, "resultBodies": bodies}


def extend_surface_edges(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    if body.isSolid:
        raise RuntimeError("Extend requires an open surface body.")
    raw_indices = payload.get("edge_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("edge_indices must be a non-empty list.")
    edges = adsk.core.ObjectCollection.create()
    for raw_index in raw_indices:
        edges.add(body_edge_by_index(body, int(raw_index)))
    extend_type_name = str(payload.get("extend_type", "natural")).strip().lower()
    extend_types = {
        "natural": adsk.fusion.SurfaceExtendTypes.NaturalSurfaceExtendType,
        "tangent": adsk.fusion.SurfaceExtendTypes.TangentSurfaceExtendType,
        "perpendicular": adsk.fusion.SurfaceExtendTypes.PerpendicularSurfaceExtendType,
    }
    extend_type = extend_types.get(extend_type_name)
    if extend_type is None:
        raise RuntimeError("extend_type must be one of: natural, tangent, perpendicular.")
    distance_cm = payload_float(payload, "distance_cm")
    if extend_type_name != "perpendicular" and distance_cm <= 0:
        raise RuntimeError("distance_cm must be greater than zero for natural or tangent extension.")
    features = root.features.extendFeatures
    input_ = features.createInput(
        edges,
        adsk.core.ValueInput.createByReal(distance_cm),
        extend_type,
        payload_bool(payload, "is_chain_selection", True),
    )
    feature = features.add(input_)
    return {"ok": True, "created": "surface_extend", "featureName": feature.name, "extendType": extend_type_name}


def create_ruled_surface(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch = root_sketch_by_index(root, payload_int(payload, "sketch_index"))
    profile_index = payload_int(payload, "profile_index", 0)
    if profile_index < 0 or profile_index >= sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {sketch.profiles.count}.")
    ruled_type_name = str(payload.get("ruled_type", "normal")).strip().lower()
    ruled_types = {
        "normal": adsk.fusion.RuledSurfaceTypes.NormalRuledSurfaceType,
        "tangent": adsk.fusion.RuledSurfaceTypes.TangentRuledSurfaceType,
        "direction": adsk.fusion.RuledSurfaceTypes.DirectionRuledSurfaceType,
    }
    ruled_type = ruled_types.get(ruled_type_name)
    if ruled_type is None:
        raise RuntimeError("ruled_type must be one of: normal, tangent, direction.")
    features = root.features.ruledSurfaceFeatures
    arguments = [
        sketch.profiles.item(profile_index),
        adsk.core.ValueInput.createByReal(payload_float(payload, "distance_cm")),
        adsk.core.ValueInput.createByString(f"{payload_float(payload, 'angle_deg', 0.0)} deg"),
        ruled_type,
    ]
    if ruled_type_name == "direction":
        arguments.append(root_axis_by_name(root, str(payload.get("direction_axis_name", "z"))))
    input_ = features.createInput(*arguments)
    feature = features.add(input_)
    body = feature.bodies.item(0) if feature.bodies.count else None
    name = str(payload.get("name", "")).strip()
    if body and name:
        body.name = name
    return {
        "ok": True,
        "created": "ruled_surface",
        "featureName": feature.name,
        "body": serialize_body(body, body_index_from_reference(root, body)) if body else None,
        "ruledType": ruled_type_name,
    }


def untrim_surface_faces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    if body.isSolid:
        raise RuntimeError("Untrim requires faces from an open surface body.")
    raw_indices = payload.get("face_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("face_indices must be a non-empty list.")
    faces = [body_face_by_index(body, int(index)) for index in raw_indices]
    loop_type_name = str(payload.get("loop_type", "all")).strip().lower()
    loop_types = {
        "all": adsk.fusion.UntrimLoopTypes.AllLoopsUntrimType,
        "external": adsk.fusion.UntrimLoopTypes.ExternalLoopsUntrimType,
        "internal": adsk.fusion.UntrimLoopTypes.InternalLoopsUntrimType,
    }
    loop_type = loop_types.get(loop_type_name)
    if loop_type is None:
        raise RuntimeError("loop_type must be one of: all, external, internal.")
    extension_cm = payload_float(payload, "extension_distance_cm", 0.0)
    extension = adsk.core.ValueInput.createByReal(extension_cm) if extension_cm != 0 else None
    features = root.features.untrimFeatures
    if extension is None:
        input_ = features.createInputFromFaces(faces, loop_type)
    else:
        input_ = features.createInputFromFaces(faces, loop_type, extension)
    feature = features.add(input_)
    return {"ok": True, "created": "surface_untrim", "featureName": feature.name, "loopType": loop_type_name}


def trim_surfaces(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    trim_tool = root_body_by_index(root, payload_int(payload, "trim_tool_body_index"))
    selected_indices = payload.get("selected_cell_indices")
    if not isinstance(selected_indices, list):
        raise RuntimeError("selected_cell_indices must be a list.")
    features = root.features.trimFeatures
    input_ = features.createInput(trim_tool)
    try:
        cell_count = input_.bRepCells.count
        if not selected_indices:
            input_.cancel()
            return {
                "ok": True,
                "preview": True,
                "cellCount": cell_count,
                "availableCellIndices": list(range(cell_count)),
            }
        for raw_index in selected_indices:
            index = int(raw_index)
            if index < 0 or index >= cell_count:
                raise RuntimeError(f"cell index out of range. Available cells: {cell_count}.")
            input_.bRepCells.item(index).isSelected = True
        feature = features.add(input_)
    except Exception:
        try:
            if input_.isValid:
                input_.cancel()
        except Exception:
            pass
        raise
    return {
        "ok": True,
        "created": "surface_trim",
        "featureName": feature.name,
        "selectedCellIndices": [int(index) for index in selected_indices],
    }


def rename_mesh_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    old_name = mesh.name
    mesh.name = name
    return {"ok": True, "oldName": old_name, "meshBody": serialize_mesh_body(mesh, mesh_index)}


def set_mesh_body_visibility(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    mesh.isLightBulbOn = payload_bool(payload, "is_visible")
    return {"ok": True, "meshBody": serialize_mesh_body(mesh, mesh_index)}


def set_mesh_body_appearance(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    appearance_name = str(payload.get("appearance_name", "")).strip()

    if not appearance_name:
        raise RuntimeError("appearance_name is required.")

    material_libraries = APP.materialLibraries
    for library_index in range(material_libraries.count):
        library = material_libraries.item(library_index)
        appearance = library.appearances.itemByName(appearance_name)
        if appearance:
            mesh.appearance = appearance
            return {
                "ok": True,
                "meshBody": serialize_mesh_body(mesh, mesh_index),
                "appearance": appearance.name,
                "library": library.name,
            }

    design_appearance = design.appearances.itemByName(appearance_name)
    if design_appearance:
        mesh.appearance = design_appearance
        return {
            "ok": True,
            "meshBody": serialize_mesh_body(mesh, mesh_index),
            "appearance": design_appearance.name,
            "library": "document",
        }

    raise RuntimeError(f"Appearance not found: {appearance_name}")


def delete_mesh_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    name = mesh.name
    deleted = bool(mesh.deleteMe())
    return {
        "ok": deleted,
        "deleted": deleted,
        "meshBodyName": name,
        "remainingMeshBodyCount": root.meshBodies.count,
    }


def require_preview_feature_collection(root: adsk.fusion.Component, property_name: str) -> Any:
    try:
        collection = getattr(root.features, property_name)
    except Exception as exc:
        raise RuntimeError(
            f"Fusion preview API '{property_name}' is not available in this installation. Update Fusion or enable the corresponding preview feature."
        ) from exc
    if collection is None:
        raise RuntimeError(f"Fusion preview API '{property_name}' is not available in this installation.")
    return collection


def import_mesh(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))
    if not input_path or not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")
    units_name = str(payload.get("units", "mm")).strip().lower()
    units_map = {
        "mm": adsk.fusion.MeshUnits.MillimeterMeshUnit,
        "cm": adsk.fusion.MeshUnits.CentimeterMeshUnit,
        "m": adsk.fusion.MeshUnits.MeterMeshUnit,
        "in": adsk.fusion.MeshUnits.InchMeshUnit,
        "ft": adsk.fusion.MeshUnits.FootMeshUnit,
    }
    units = units_map.get(units_name)
    if units is None:
        raise RuntimeError("units must be one of: mm, cm, m, in, ft.")

    if design.designType == adsk.fusion.DesignTypes.ParametricDesignType:
        base_feature = root.features.baseFeatures.add()
        if not base_feature.startEdit():
            raise RuntimeError("Fusion could not start editing the base feature required for mesh import.")
        try:
            imported = root.meshBodies.add(input_path, units, base_feature)
        finally:
            base_feature.finishEdit()
    else:
        imported = root.meshBodies.add(input_path, units)
    if imported is None:
        raise RuntimeError("Fusion failed to import the mesh file.")
    meshes = [serialize_mesh_body(imported.item(index), root.meshBodies.count - imported.count + index) for index in range(imported.count)]
    return {"ok": True, "imported": True, "inputPath": input_path, "units": units_name, "meshBodies": meshes}


def convert_mesh_to_brep(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    raw_indices = payload.get("mesh_indices")
    if not isinstance(raw_indices, list) or not raw_indices:
        raise RuntimeError("mesh_indices must be a non-empty list.")
    meshes = [root_mesh_by_index(root, int(index)) for index in raw_indices]
    method_name = str(payload.get("method", "faceted")).strip().lower()
    methods = {
        "faceted": adsk.fusion.MeshConvertMethodTypes.FacetedMeshConvertMethodType,
        "prismatic": adsk.fusion.MeshConvertMethodTypes.PrismaticMeshConvertMethodType,
        "organic": adsk.fusion.MeshConvertMethodTypes.OrganicMeshConvertMethodType,
    }
    method = methods.get(method_name)
    if method is None:
        raise RuntimeError("method must be one of: faceted, prismatic, organic.")
    features = require_preview_feature_collection(root, "meshConvertFeatures")
    input_ = features.createInput(meshes)
    input_.meshConvertMethodType = method
    feature = features.add(input_)
    bodies = [
        serialize_body(feature.bodies.item(index), body_index_from_reference(root, feature.bodies.item(index)))
        for index in range(feature.bodies.count)
    ]
    return {"ok": True, "created": "mesh_convert", "featureName": feature.name, "method": method_name, "bodies": bodies}


def reduce_mesh(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    proportion = payload_float(payload, "proportion_percent", 50.0)
    if proportion <= 0 or proportion > 100:
        raise RuntimeError("proportion_percent must be greater than 0 and at most 100.")
    method_name = str(payload.get("method", "adaptive")).strip().lower()
    methods = {
        "adaptive": adsk.fusion.MeshReduceMethodTypes.AdaptiveReduceType,
        "uniform": adsk.fusion.MeshReduceMethodTypes.UniformReduceType,
    }
    method = methods.get(method_name)
    if method is None:
        raise RuntimeError("method must be one of: adaptive, uniform.")
    features = require_preview_feature_collection(root, "meshReduceFeatures")
    input_ = features.createInput(mesh)
    input_.meshReduceTargetType = adsk.fusion.MeshReduceTargetTypes.ProportionMeshReduceTargetType
    input_.meshReduceMethodType = method
    input_.proportion = proportion
    feature = features.add(input_)
    return {"ok": True, "created": "mesh_reduce", "featureName": feature.name, "meshIndex": mesh_index, "proportionPercent": proportion}


def repair_mesh(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    mesh_index = payload_int(payload, "mesh_index", 0)
    mesh = root_mesh_by_index(root, mesh_index)
    repair_name = str(payload.get("repair_type", "one_touch")).strip().lower()
    repair_types = {
        "close_holes": adsk.fusion.MeshRepairTypes.CloseHolesMeshRepairType,
        "stitch_remove": adsk.fusion.MeshRepairTypes.StitchAndRemoveMeshRepairType,
        "wrap": adsk.fusion.MeshRepairTypes.WrapMeshRepairType,
        "rebuild": adsk.fusion.MeshRepairTypes.RebuildMeshRepairType,
        "one_touch": adsk.fusion.MeshRepairTypes.OneTouchFixMeshRepairType,
    }
    repair_type = repair_types.get(repair_name)
    if repair_type is None:
        raise RuntimeError("repair_type must be one of: close_holes, stitch_remove, wrap, rebuild, one_touch.")
    features = require_preview_feature_collection(root, "meshRepairFeatures")
    input_ = features.createInput(mesh)
    input_.meshRepairType = repair_type
    if repair_name == "rebuild":
        density = payload_int(payload, "density", 128)
        if density < 8 or density > 256:
            raise RuntimeError("density must be between 8 and 256.")
        input_.density = density
    feature = features.add(input_)
    return {"ok": True, "created": "mesh_repair", "featureName": feature.name, "meshIndex": mesh_index, "repairType": repair_name}


def combine_mesh_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    target_index = payload_int(payload, "target_mesh_index")
    target = root_mesh_by_index(root, target_index)
    raw_tool_indices = payload.get("tool_mesh_indices")
    if not isinstance(raw_tool_indices, list) or not raw_tool_indices:
        raise RuntimeError("tool_mesh_indices must be a non-empty list.")
    tools = [root_mesh_by_index(root, int(index)) for index in raw_tool_indices]
    features = require_preview_feature_collection(root, "meshCombineFeatures")
    input_ = features.createInput(target, tools)
    feature = features.add(input_)
    return {"ok": True, "created": "mesh_combine", "featureName": feature.name, "targetMeshIndex": target_index}


def serialize_sheet_metal_rule(rule: Any, index: int, source: str) -> dict[str, Any]:
    return {
        "index": index,
        "source": source,
        "name": rule.name,
        "units": safe_attr(rule, "units", ""),
        "isDefault": bool(safe_attr(rule, "isDefault", False)),
        "isUsed": bool(safe_attr(rule, "isUsed", False)),
        "thicknessExpression": safe_attr(safe_attr(rule, "thickness"), "expression", ""),
        "bendRadiusExpression": safe_attr(safe_attr(rule, "bendRadius"), "expression", ""),
        "gapExpression": safe_attr(safe_attr(rule, "gap"), "expression", ""),
        "kFactor": safe_attr(rule, "kFactor", None),
    }


def list_sheet_metal_rules(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    max_items = max(1, payload_int(payload, "max_items", 200))
    design_rules = [
        serialize_sheet_metal_rule(design.designSheetMetalRules.item(index), index, "design")
        for index in range(min(design.designSheetMetalRules.count, max_items))
    ]
    remaining = max(0, max_items - len(design_rules))
    library_rules = [
        serialize_sheet_metal_rule(design.librarySheetMetalRules.item(index), index, "library")
        for index in range(min(design.librarySheetMetalRules.count, remaining))
    ]
    active_rule = root.activeSheetMetalRule
    return {
        "ok": True,
        "activeRuleName": active_rule.name if active_rule else None,
        "designRuleCount": design.designSheetMetalRules.count,
        "libraryRuleCount": design.librarySheetMetalRules.count,
        "designRules": design_rules,
        "libraryRules": library_rules,
    }


def create_sheet_metal_rule(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    source_index = payload_int(payload, "library_rule_index", 0)
    if source_index < 0 or source_index >= design.librarySheetMetalRules.count:
        raise RuntimeError(f"library_rule_index out of range. Available rules: {design.librarySheetMetalRules.count}.")
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    source = design.librarySheetMetalRules.item(source_index)
    rule = design.designSheetMetalRules.addByCopy(source, name)
    thickness = str(payload.get("thickness_expression", "")).strip()
    bend_radius = str(payload.get("bend_radius_expression", "")).strip()
    if thickness:
        rule.thickness.expression = thickness
    if bend_radius:
        rule.bendRadius.expression = bend_radius
    k_factor = payload_float(payload, "k_factor", -1.0)
    if k_factor >= 0:
        if k_factor > 1:
            raise RuntimeError("k_factor must be between 0 and 1.")
        rule.kFactor = k_factor
    if payload_bool(payload, "activate", True):
        root.activeSheetMetalRule = rule
    return {
        "ok": True,
        "created": "sheet_metal_rule",
        "rule": serialize_sheet_metal_rule(rule, design.designSheetMetalRules.count - 1, "design"),
        "isActive": root.activeSheetMetalRule == rule,
    }


def activate_sheet_metal_rule(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    rule_index = payload_int(payload, "rule_index", 0)
    if rule_index < 0 or rule_index >= design.designSheetMetalRules.count:
        raise RuntimeError(f"rule_index out of range. Available design rules: {design.designSheetMetalRules.count}.")
    rule = design.designSheetMetalRules.item(rule_index)
    root.activeSheetMetalRule = rule
    return {"ok": True, "activated": True, "rule": serialize_sheet_metal_rule(rule, rule_index, "design")}


def create_open_hem(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    edge = body_edge_by_index(body, payload_int(payload, "edge_index"))
    length_cm = payload_float(payload, "length_cm")
    gap_cm = payload_float(payload, "gap_cm")
    if length_cm <= 0 or gap_cm < 0:
        raise RuntimeError("length_cm must be positive and gap_cm must not be negative.")
    hem_features = root.features.hemFeatures
    input_ = hem_features.createHemFeatureInput()
    if not input_.setOpenHem(
        edge,
        adsk.core.ValueInput.createByReal(length_cm),
        adsk.core.ValueInput.createByReal(gap_cm),
        payload_bool(payload, "is_flipped", False),
        adsk.fusion.BendPositionTypes.StartEdgeBendPositionType,
    ):
        raise RuntimeError("Fusion rejected the selected edge for an open hem.")
    feature = hem_features.add(input_)
    return {"ok": True, "created": "open_hem", "featureName": feature.name}


def create_sheet_metal_rip(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body = root_body_by_index(root, payload_int(payload, "body_index", 0))
    edge = body_edge_by_index(body, payload_int(payload, "edge_index"))
    gap_cm = payload_float(payload, "gap_cm")
    if gap_cm < 0:
        raise RuntimeError("gap_cm must not be negative.")
    rip_features = root.features.ripFeatures
    input_ = rip_features.createRipFeatureInput()
    if not input_.setAlongEdge(edge, adsk.core.ValueInput.createByReal(gap_cm)):
        raise RuntimeError("Fusion rejected the selected edge for a rip.")
    feature = rip_features.add(input_)
    return {"ok": True, "created": "sheet_metal_rip", "featureName": feature.name}


def circular_pattern_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    axis_name = str(payload.get("axis_name", "z")).strip().lower() or "z"
    quantity = payload_int(payload, "quantity")
    total_angle_deg = payload_float(payload, "total_angle_deg", 360.0)

    if quantity < 1:
        raise RuntimeError("quantity must be at least 1.")

    bodies = collect_root_bodies(root, body_indices)
    axis = root_axis_by_name(root, axis_name)
    patterns = root.features.circularPatternFeatures
    input_ = patterns.createInput(bodies, axis)
    input_.quantity = adsk.core.ValueInput.createByString(str(quantity))
    input_.totalAngle = adsk.core.ValueInput.createByString(f"{total_angle_deg} deg")
    feature = patterns.add(input_)

    return {
        "ok": True,
        "created": "circular_pattern",
        "featureName": feature.name,
        "axisName": axis_name,
        "quantity": quantity,
        "totalAngleDeg": total_angle_deg,
        "bodyCount": root.bRepBodies.count,
    }


def translate_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    x_cm = payload_float(payload, "x_cm", 0.0)
    y_cm = payload_float(payload, "y_cm", 0.0)
    z_cm = payload_float(payload, "z_cm", 0.0)
    is_design_space = payload_bool(payload, "is_design_space", True)

    bodies = collect_root_bodies(root, body_indices)
    moves = root.features.moveFeatures
    input_ = moves.createInput2(bodies)
    input_.defineAsTranslateXYZ(
        adsk.core.ValueInput.createByReal(x_cm),
        adsk.core.ValueInput.createByReal(y_cm),
        adsk.core.ValueInput.createByReal(z_cm),
        is_design_space,
    )
    feature = moves.add(input_)

    return {
        "ok": True,
        "created": "translate_bodies",
        "featureName": feature.name if feature else "",
        "xCm": x_cm,
        "yCm": y_cm,
        "zCm": z_cm,
        "isDesignSpace": is_design_space,
    }


def rotate_bodies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_indices = payload.get("body_indices", [])
    axis_name = str(payload.get("axis_name", "z")).strip().lower() or "z"
    angle_deg = payload_float(payload, "angle_deg")

    bodies = collect_root_bodies(root, body_indices)
    axis = root_axis_by_name(root, axis_name)
    moves = root.features.moveFeatures
    input_ = moves.createInput2(bodies)
    input_.defineAsRotate(
        axis,
        adsk.core.ValueInput.createByString(f"{angle_deg} deg"),
    )
    feature = moves.add(input_)

    return {
        "ok": True,
        "created": "rotate_bodies",
        "featureName": feature.name if feature else "",
        "axisName": axis_name,
        "angleDeg": angle_deg,
    }


def rename_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    sketch = root_sketch_by_index(root, sketch_index)
    name = str(payload.get("name", "")).strip()

    if not name:
        raise RuntimeError("name is required.")

    sketch.name = name

    return {
        "ok": True,
        "sketch": serialize_sketch(sketch, sketch_index),
    }


def set_sketch_visibility(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    sketch = root_sketch_by_index(root, sketch_index)
    is_visible = payload_bool(payload, "is_visible")

    sketch.isVisible = is_visible

    return {
        "ok": True,
        "sketch": serialize_sketch(sketch, sketch_index),
    }


def delete_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    sketch = root_sketch_by_index(root, sketch_index)
    sketch_name = sketch.name
    deleted = bool(sketch.deleteMe())

    return {
        "ok": deleted,
        "deleted": deleted,
        "sketchIndex": sketch_index,
        "sketchName": sketch_name,
        "remainingSketchCount": root.sketches.count,
    }


def delete_body(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    body_index = payload_int(payload, "body_index", 0)
    body = root_body_by_index(root, body_index)
    body_name = body.name
    deleted = bool(body.deleteMe())

    return {
        "ok": deleted,
        "deleted": deleted,
        "bodyIndex": body_index,
        "bodyName": body_name,
        "remainingBodyCount": root.bRepBodies.count,
    }


def rename_construction_plane(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    construction_plane_index = payload_int(payload, "construction_plane_index", 0)
    construction_plane = custom_construction_plane_by_index(root, construction_plane_index)
    name = str(payload.get("name", "")).strip()

    if not name:
        raise RuntimeError("name is required.")

    construction_plane.name = name

    return {
        "ok": True,
        "constructionPlane": serialize_construction_plane(construction_plane, construction_plane_index),
    }


def delete_construction_plane(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    construction_plane_index = payload_int(payload, "construction_plane_index", 0)
    construction_plane = custom_construction_plane_by_index(root, construction_plane_index)
    construction_plane_name = construction_plane.name
    deleted = bool(construction_plane.deleteMe())

    return {
        "ok": deleted,
        "deleted": deleted,
        "constructionPlaneIndex": construction_plane_index,
        "constructionPlaneName": construction_plane_name,
        "remainingConstructionPlaneCount": root.constructionPlanes.count,
    }


def create_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    name = str(payload.get("name", "Component")).strip() or "Component"
    transform = adsk.core.Matrix3D.create()
    occurrence = root.occurrences.addNewComponent(transform)
    component = occurrence.component
    component.name = name

    return {
        "ok": True,
        "created": "component",
        "componentName": component.name,
        "occurrenceName": occurrence.name,
        "occurrenceCount": root.occurrences.count,
    }


def list_component_entities(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    occurrence = root_occurrence_by_index(root, occurrence_index)
    component = occurrence.component
    bodies = [serialize_body(component.bRepBodies.item(i), i) for i in range(component.bRepBodies.count)]
    sketches = [serialize_sketch(component.sketches.item(i), i) for i in range(component.sketches.count)]

    return {
        "ok": True,
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
        "bodies": bodies,
        "sketches": sketches,
    }


def rename_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("Component name is required.")

    occurrence = root_occurrence_by_index(root, occurrence_index)
    old_name = occurrence.component.name
    occurrence.component.name = name
    return {
        "ok": True,
        "oldName": old_name,
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
    }


def set_component_visibility(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    occurrence = root_occurrence_by_index(root, occurrence_index)
    occurrence.isLightBulbOn = payload_bool(payload, "is_visible")
    return {
        "ok": True,
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
    }


def activate_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    occurrence = root_occurrence_by_index(root, occurrence_index)
    activated = bool(occurrence.activate())
    return {
        "ok": activated,
        "activated": activated,
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
    }


def delete_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    occurrence = root_occurrence_by_index(root, occurrence_index)
    component_name = occurrence.component.name
    deleted = bool(occurrence.deleteMe())
    return {
        "ok": deleted,
        "deleted": deleted,
        "componentName": component_name,
        "remainingOccurrenceCount": root.occurrences.count,
    }


def translate_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index", 0)
    occurrence = root_occurrence_by_index(root, occurrence_index)
    x_cm = payload_float(payload, "x_cm", 0.0)
    y_cm = payload_float(payload, "y_cm", 0.0)
    z_cm = payload_float(payload, "z_cm", 0.0)
    transform = occurrence.transform2
    current = transform.translation
    transform.translation = adsk.core.Vector3D.create(
        current.x + x_cm,
        current.y + y_cm,
        current.z + z_cm,
    )
    occurrence.transform2 = transform
    return {
        "ok": True,
        "moved": "component",
        "translationCm": {"x": x_cm, "y": y_cm, "z": z_cm},
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
    }


def create_box_in_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index")
    occurrence = root_occurrence_by_index(root, occurrence_index)
    component = occurrence.component
    width_cm = payload_float(payload, "width_cm")
    depth_cm = payload_float(payload, "depth_cm")
    height_cm = payload_float(payload, "height_cm")
    name = str(payload.get("name", "Box")).strip() or "Box"
    if width_cm <= 0 or depth_cm <= 0 or height_cm == 0:
        raise RuntimeError("width_cm and depth_cm must be positive, and height_cm must be non-zero.")

    sketch = component.sketches.add(component.xYConstructionPlane)
    sketch.name = f"{name} sketch"
    sketch.sketchCurves.sketchLines.addTwoPointRectangle(
        adsk.core.Point3D.create(-width_cm / 2.0, -depth_cm / 2.0, 0),
        adsk.core.Point3D.create(width_cm / 2.0, depth_cm / 2.0, 0),
    )
    if sketch.profiles.count < 1:
        raise RuntimeError("Failed to create a closed rectangle profile in the component.")
    feature = add_extrude_from_profile(component, sketch.profiles.item(0), height_cm)
    body = feature.bodies.item(0)
    body.name = name
    return {
        "ok": True,
        "created": "component_box",
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
        "body": serialize_body(body, body_index_from_reference(component, body)),
    }


def create_cylinder_in_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index")
    occurrence = root_occurrence_by_index(root, occurrence_index)
    component = occurrence.component
    radius_cm = payload_float(payload, "radius_cm")
    height_cm = payload_float(payload, "height_cm")
    name = str(payload.get("name", "Cylinder")).strip() or "Cylinder"
    if radius_cm <= 0 or height_cm == 0:
        raise RuntimeError("radius_cm must be positive, and height_cm must be non-zero.")

    sketch = component.sketches.add(component.xYConstructionPlane)
    sketch.name = f"{name} sketch"
    sketch.sketchCurves.sketchCircles.addByCenterRadius(adsk.core.Point3D.create(0, 0, 0), radius_cm)
    if sketch.profiles.count < 1:
        raise RuntimeError("Failed to create a closed circle profile in the component.")
    feature = add_extrude_from_profile(component, sketch.profiles.item(0), height_cm)
    body = feature.bodies.item(0)
    body.name = name
    return {
        "ok": True,
        "created": "component_cylinder",
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
        "body": serialize_body(body, body_index_from_reference(component, body)),
    }


def extrude_component_profile(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence_index = payload_int(payload, "occurrence_index")
    occurrence = root_occurrence_by_index(root, occurrence_index)
    component = occurrence.component
    sketch = root_sketch_by_index(component, payload_int(payload, "sketch_index"))
    profile_index = payload_int(payload, "profile_index", 0)
    if profile_index < 0 or profile_index >= sketch.profiles.count:
        raise RuntimeError(f"profile_index out of range. Available profiles: {sketch.profiles.count}.")
    feature = add_extrude_from_profile(
        component,
        sketch.profiles.item(profile_index),
        payload_float(payload, "distance_cm"),
        str(payload.get("operation", "new_body")),
    )
    body = feature.bodies.item(0) if feature.bodies.count else None
    name = str(payload.get("name", "")).strip()
    if body and name:
        body.name = name
    return {
        "ok": True,
        "created": "component_extrude",
        "featureName": feature.name,
        "occurrence": serialize_occurrence(occurrence, occurrence_index),
        "body": serialize_body(body, body_index_from_reference(component, body)) if body else None,
    }


def serialize_assembly_node(
    occurrence: adsk.fusion.Occurrence,
    sibling_index: int,
    depth: int,
    max_depth: int,
) -> dict[str, Any]:
    data = serialize_occurrence(occurrence, sibling_index)
    data["depth"] = depth
    if depth >= max_depth:
        data["childrenTruncated"] = occurrence.childOccurrences.count > 0
        data["children"] = []
        return data
    data["children"] = [
        serialize_assembly_node(occurrence.childOccurrences.item(index), index, depth + 1, max_depth)
        for index in range(occurrence.childOccurrences.count)
    ]
    return data


def list_assembly_tree(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    max_depth = payload_int(payload, "max_depth", 20)
    if max_depth < 1 or max_depth > 100:
        raise RuntimeError("max_depth must be between 1 and 100.")
    tree = [
        serialize_assembly_node(root.occurrences.item(index), index, 1, max_depth)
        for index in range(root.occurrences.count)
    ]
    return {
        "ok": True,
        "rootComponentName": root.name,
        "totalOccurrenceCount": root.allOccurrences.count,
        "tree": tree,
    }


def list_occurrence_entities(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence = occurrence_by_full_path(root, str(payload.get("occurrence_path", "")))
    component = occurrence.component
    bodies = [serialize_body(component.bRepBodies.item(index), index) for index in range(component.bRepBodies.count)]
    sketches = [serialize_sketch(component.sketches.item(index), index) for index in range(component.sketches.count)]
    children = [serialize_occurrence(occurrence.childOccurrences.item(index), index) for index in range(occurrence.childOccurrences.count)]
    return {
        "ok": True,
        "occurrence": serialize_occurrence(occurrence, -1),
        "bodies": bodies,
        "sketches": sketches,
        "children": children,
    }


def create_nested_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    parent = occurrence_by_full_path(root, str(payload.get("parent_occurrence_path", "")))
    name = str(payload.get("name", "Component")).strip() or "Component"
    child_native = parent.component.occurrences.addNewComponent(adsk.core.Matrix3D.create())
    child_native.component.name = name
    try:
        child = child_native.createForAssemblyContext(parent)
    except Exception:
        child = child_native
    return {
        "ok": True,
        "created": "nested_component",
        "parentOccurrencePath": parent.fullPathName,
        "occurrence": serialize_occurrence(child, parent.childOccurrences.count - 1),
    }


def move_occurrence_to_component(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    source = occurrence_by_full_path(root, str(payload.get("source_occurrence_path", "")))
    target = occurrence_by_full_path(root, str(payload.get("target_occurrence_path", "")))
    source_path = source.fullPathName
    moved_occurrence = source.moveToComponent(target)
    if moved_occurrence is None:
        raise RuntimeError("Fusion could not move the occurrence. Verify that source and target share an assembly context.")
    return {
        "ok": True,
        "moved": True,
        "oldPath": source_path,
        "targetPath": target.fullPathName,
        "occurrence": serialize_occurrence(moved_occurrence, -1),
    }


def translate_occurrence(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    occurrence = occurrence_by_full_path(root, str(payload.get("occurrence_path", "")))
    x_cm = payload_float(payload, "x_cm", 0.0)
    y_cm = payload_float(payload, "y_cm", 0.0)
    z_cm = payload_float(payload, "z_cm", 0.0)
    transform = occurrence.transform2
    current = transform.translation
    transform.translation = adsk.core.Vector3D.create(current.x + x_cm, current.y + y_cm, current.z + z_cm)
    occurrence.transform2 = transform
    return {
        "ok": True,
        "moved": True,
        "translationCm": {"x": x_cm, "y": y_cm, "z": z_cm},
        "occurrence": serialize_occurrence(occurrence, -1),
    }


def cam_for_active_document(required: bool = True) -> adsk.cam.CAM | None:
    if not APP or not APP.activeDocument:
        if required:
            raise RuntimeError("No active Fusion document is available.")
        return None
    cam = adsk.cam.CAM.cast(APP.activeDocument.products.itemByProductType("CAMProductType"))
    if not cam and required:
        raise RuntimeError(
            "The active document has no CAM product. Run fusion_activate_manufacture_workspace first."
        )
    return cam


def cam_setup_by_index(cam: adsk.cam.CAM, setup_index: int) -> adsk.cam.Setup:
    if setup_index < 0 or setup_index >= cam.setups.count:
        raise RuntimeError(f"setup_index out of range. Available setups: {cam.setups.count}.")
    return cam.setups.item(setup_index)


def serialize_cam_operation(operation: adsk.cam.Operation, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "id": safe_attr(operation, "operationId", ""),
        "name": safe_attr(operation, "name", ""),
        "strategy": safe_attr(operation, "strategy", ""),
        "hasToolpath": bool(safe_attr(operation, "hasToolpath", False)),
        "isToolpathValid": bool(safe_attr(operation, "isToolpathValid", False)),
        "isGenerating": bool(safe_attr(operation, "isGenerating", False)),
        "isSuppressed": bool(safe_attr(operation, "isSuppressed", False)),
        "hasError": bool(safe_attr(operation, "hasError", False)),
        "error": safe_attr(operation, "error", ""),
        "hasWarning": bool(safe_attr(operation, "hasWarning", False)),
        "warning": safe_attr(operation, "warning", ""),
    }


def serialize_cam_setup(setup: adsk.cam.Setup, index: int) -> dict[str, Any]:
    all_operations = setup.allOperations
    operations = [
        serialize_cam_operation(adsk.cam.Operation.cast(all_operations.item(i)), i)
        for i in range(all_operations.count)
    ]
    return {
        "index": index,
        "name": setup.name,
        "operationType": str(setup.operationType),
        "stockMode": str(safe_attr(setup, "stockMode", "")),
        "modelCount": setup.models.count,
        "operationCount": len(operations),
        "operations": operations,
    }


def activate_manufacture_workspace(_: dict[str, Any]) -> dict[str, Any]:
    if not UI:
        raise RuntimeError("Fusion user interface is not available.")
    workspace = UI.workspaces.itemById("CAMEnvironment")
    if not workspace:
        raise RuntimeError("Fusion's Manufacture workspace (CAMEnvironment) is not available.")
    activated = bool(workspace.activate())
    cam = cam_for_active_document(False)
    return {
        "ok": activated and cam is not None,
        "activated": activated,
        "workspaceId": workspace.id,
        "workspaceName": workspace.name,
        "camAvailable": cam is not None,
        "setupCount": cam.setups.count if cam else 0,
    }


def manufacture_status(_: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document(False)
    setup_count = cam.setups.count if cam else 0
    operation_count = 0
    valid_toolpath_count = 0
    if cam:
        for setup_index in range(setup_count):
            operations = cam.setups.item(setup_index).allOperations
            operation_count += operations.count
            for operation_index in range(operations.count):
                operation = adsk.cam.Operation.cast(operations.item(operation_index))
                if operation and operation.hasToolpath and operation.isToolpathValid:
                    valid_toolpath_count += 1
    active_workspace = UI.activeWorkspace if UI else None
    return {
        "ok": True,
        "camAvailable": cam is not None,
        "activeWorkspaceId": active_workspace.id if active_workspace else None,
        "activeWorkspaceName": active_workspace.name if active_workspace else None,
        "setupCount": setup_count,
        "operationCount": operation_count,
        "validToolpathCount": valid_toolpath_count,
    }


def list_cam_setups(_: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setups = [serialize_cam_setup(cam.setups.item(index), index) for index in range(cam.setups.count)]
    return {"ok": True, "setupCount": len(setups), "setups": setups}


def create_milling_setup(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    name = str(payload.get("name", "Setup")).strip() or "Setup"
    raw_indices = payload.get("body_indices", [])
    if not isinstance(raw_indices, list) or any(isinstance(value, bool) or not isinstance(value, int) for value in raw_indices):
        raise RuntimeError("body_indices must be a list of integer CAM root body indices.")
    bodies = cam.designRootOccurrence.bRepBodies
    indices = raw_indices or list(range(bodies.count))
    if not indices:
        raise RuntimeError("The active design has no B-Rep bodies available for a milling setup.")
    if len(set(indices)) != len(indices):
        raise RuntimeError("body_indices must not contain duplicate indices.")
    for index in indices:
        if index < 0 or index >= bodies.count:
            raise RuntimeError(f"Body index {index} is out of range. Available CAM root bodies: {bodies.count}.")
    setup_input = cam.setups.createInput(adsk.cam.OperationTypes.MillingOperation)
    setup_input.name = name
    setup_input.models = [bodies.item(index) for index in indices]
    setup = cam.setups.add(setup_input)
    if not setup:
        raise RuntimeError("Fusion could not create the milling setup.")
    return {
        "ok": True,
        "created": "milling_setup",
        "bodyIndices": indices,
        "setup": serialize_cam_setup(setup, cam.setups.count - 1),
    }


def list_cam_strategies(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup_index = payload_int(payload, "setup_index", 0)
    setup = cam_setup_by_index(cam, setup_index)
    strategies = list(setup.operations.compatibleStrategies)
    return {
        "ok": True,
        "setupIndex": setup_index,
        "setupName": setup.name,
        "strategyCount": len(strategies),
        "strategies": strategies,
    }


def generate_toolpaths(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup_index = payload_int(payload, "setup_index", -1)
    if setup_index == -1:
        future = cam.generateAllToolpaths(payload_bool(payload, "skip_valid", True))
        target = "all_setups"
    else:
        setup = cam_setup_by_index(cam, setup_index)
        future = cam.generateToolpath(setup)
        target = setup.name
    if not future:
        raise RuntimeError("Fusion could not start toolpath generation.")
    return {
        "ok": True,
        "started": True,
        "asynchronous": True,
        "target": target,
        "numberOfOperations": future.numberOfOperations,
        "numberOfCompleted": future.numberOfCompleted,
        "isGenerationCompleted": bool(future.isGenerationCompleted),
    }


def cam_operation_by_index(setup: adsk.cam.Setup, operation_index: int) -> adsk.cam.Operation:
    operations = setup.allOperations
    if operation_index < 0 or operation_index >= operations.count:
        raise RuntimeError(f"operation_index out of range. Available operations: {operations.count}.")
    operation = adsk.cam.Operation.cast(operations.item(operation_index))
    if not operation:
        raise RuntimeError(f"Item {operation_index} is not an editable CAM operation.")
    return operation


def cam_parameter_target(payload: dict[str, Any]) -> tuple[adsk.cam.Setup, adsk.cam.Operation | None, Any]:
    cam = cam_for_active_document()
    setup = cam_setup_by_index(cam, payload_int(payload, "setup_index", 0))
    operation_index = payload_int(payload, "operation_index", -1)
    operation = cam_operation_by_index(setup, operation_index) if operation_index >= 0 else None
    return setup, operation, operation.parameters if operation else setup.parameters


def serialize_cam_parameter(parameter: adsk.cam.CAMParameter, index: int) -> dict[str, Any]:
    value = safe_attr(parameter, "value")
    return {
        "index": index,
        "name": parameter.name,
        "title": safe_attr(parameter, "title", ""),
        "expression": safe_attr(parameter, "expression", ""),
        "valueType": safe_attr(value, "objectType", ""),
        "value": json_safe(safe_attr(value, "value")),
        "isEditable": bool(safe_attr(parameter, "isEditable", False)),
        "isEnabled": bool(safe_attr(parameter, "isEnabled", False)),
        "isDeprecated": bool(safe_attr(parameter, "isDeprecated", False)),
        "error": safe_attr(parameter, "error", ""),
        "warning": safe_attr(parameter, "warning", ""),
    }


def list_cam_parameters(payload: dict[str, Any]) -> dict[str, Any]:
    setup, operation, parameters = cam_parameter_target(payload)
    max_items = payload_int(payload, "max_items", 500)
    if max_items < 1 or max_items > 5000:
        raise RuntimeError("max_items must be between 1 and 5000.")
    items = [
        serialize_cam_parameter(parameters.item(index), index)
        for index in range(min(parameters.count, max_items))
    ]
    return {
        "ok": True,
        "setupName": setup.name,
        "operationName": operation.name if operation else None,
        "parameterCount": parameters.count,
        "truncated": parameters.count > max_items,
        "parameters": items,
    }


def set_cam_parameter(payload: dict[str, Any]) -> dict[str, Any]:
    setup, operation, parameters = cam_parameter_target(payload)
    parameter_name = str(payload.get("parameter_name", "")).strip()
    if not parameter_name:
        raise RuntimeError("parameter_name is required.")
    expression = str(payload.get("expression", ""))
    parameter = parameters.itemByName(parameter_name)
    if not parameter:
        available = [parameters.item(index).name for index in range(min(parameters.count, 30))]
        raise RuntimeError(
            f"CAM parameter not found: {parameter_name}. Available parameters include: {', '.join(available)}"
        )
    if not parameter.isEditable:
        raise RuntimeError(f"CAM parameter is read-only: {parameter_name}.")
    old_expression = parameter.expression
    parameter.expression = expression
    return {
        "ok": True,
        "setupName": setup.name,
        "operationName": operation.name if operation else None,
        "oldExpression": old_expression,
        "parameter": serialize_cam_parameter(parameter, -1),
    }


def rename_cam_setup(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup_index = payload_int(payload, "setup_index", 0)
    setup = cam_setup_by_index(cam, setup_index)
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    old_name = setup.name
    setup.name = name
    return {"ok": True, "oldName": old_name, "setup": serialize_cam_setup(setup, setup_index)}


def delete_cam_setup(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup_index = payload_int(payload, "setup_index", 0)
    setup = cam_setup_by_index(cam, setup_index)
    name = setup.name
    deleted = bool(setup.deleteMe())
    return {"ok": deleted, "deleted": deleted, "setupName": name, "remainingSetupCount": cam.setups.count}


def rename_cam_operation(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup = cam_setup_by_index(cam, payload_int(payload, "setup_index", 0))
    operation_index = payload_int(payload, "operation_index", 0)
    operation = cam_operation_by_index(setup, operation_index)
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    old_name = operation.name
    operation.name = name
    return {"ok": True, "oldName": old_name, "operation": serialize_cam_operation(operation, operation_index)}


def set_cam_operation_suppression(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup = cam_setup_by_index(cam, payload_int(payload, "setup_index", 0))
    operation_index = payload_int(payload, "operation_index", 0)
    operation = cam_operation_by_index(setup, operation_index)
    operation.isSuppressed = payload_bool(payload, "is_suppressed")
    return {"ok": True, "operation": serialize_cam_operation(operation, operation_index)}


def delete_cam_operation(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup = cam_setup_by_index(cam, payload_int(payload, "setup_index", 0))
    operation_index = payload_int(payload, "operation_index", 0)
    operation = cam_operation_by_index(setup, operation_index)
    name = operation.name
    deleted = bool(operation.deleteMe())
    return {
        "ok": deleted,
        "deleted": deleted,
        "operationName": name,
        "remainingOperationCount": setup.allOperations.count,
    }


def cam_parameter_value(parameters: Any, name: str, default: Any = None) -> Any:
    parameter = parameters.itemByName(name)
    if not parameter:
        return default
    return safe_attr(safe_attr(parameter, "value"), "value", default)


def serialize_cam_tool(tool: adsk.cam.Tool, index: int) -> dict[str, Any]:
    parameters = tool.parameters
    return {
        "index": index,
        "type": cam_parameter_value(parameters, "tool_type", ""),
        "description": cam_parameter_value(parameters, "tool_description", ""),
        "vendor": cam_parameter_value(parameters, "tool_vendor", ""),
        "productId": cam_parameter_value(parameters, "tool_productId", ""),
        "number": cam_parameter_value(parameters, "tool_number"),
        "diameterCm": cam_parameter_value(parameters, "tool_diameter"),
        "fluteLengthCm": cam_parameter_value(parameters, "tool_fluteLength"),
        "overallLengthCm": cam_parameter_value(parameters, "tool_overallLength"),
        "parameterCount": parameters.count,
    }


def validate_max_items(payload: dict[str, Any], default: int = 500) -> int:
    max_items = payload_int(payload, "max_items", default)
    if max_items < 1 or max_items > 5000:
        raise RuntimeError("max_items must be between 1 and 5000.")
    return max_items


def list_document_cam_tools(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    library = cam.documentToolLibrary
    max_items = validate_max_items(payload)
    tools = [serialize_cam_tool(library.item(index), index) for index in range(min(library.count, max_items))]
    return {
        "ok": True,
        "source": "document",
        "toolCount": library.count,
        "truncated": library.count > max_items,
        "tools": tools,
    }


def cam_tool_library_at_url(library_url: str) -> adsk.cam.ToolLibrary:
    normalized = library_url.strip()
    if not normalized:
        raise RuntimeError("library_url is required.")
    manager = adsk.cam.CAMManager.get()
    library = manager.libraryManager.toolLibraries.toolLibraryAtURL(adsk.core.URL.create(normalized))
    if not library:
        raise RuntimeError(f"CAM tool library could not be loaded: {normalized}")
    return library


def list_cam_tool_library(payload: dict[str, Any]) -> dict[str, Any]:
    library_url = str(payload.get("library_url", "")).strip()
    library = cam_tool_library_at_url(library_url)
    max_items = validate_max_items(payload)
    tools = [serialize_cam_tool(library.item(index), index) for index in range(min(library.count, max_items))]
    return {
        "ok": True,
        "source": "library",
        "libraryUrl": library_url,
        "toolCount": library.count,
        "truncated": library.count > max_items,
        "tools": tools,
    }


def cam_tool_for_input(cam: adsk.cam.CAM, tool_index: int, library_url: str) -> adsk.cam.Tool:
    library = cam_tool_library_at_url(library_url) if library_url else cam.documentToolLibrary
    if tool_index < 0 or tool_index >= library.count:
        raise RuntimeError(f"tool_index out of range. Available tools: {library.count}.")
    return library.item(tool_index)


def create_cam_operation(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    setup_index = payload_int(payload, "setup_index", 0)
    setup = cam_setup_by_index(cam, setup_index)
    strategy = str(payload.get("strategy", "")).strip()
    if not strategy:
        raise RuntimeError("strategy is required. Use fusion_list_cam_strategies to discover compatible values.")
    compatible = list(setup.operations.compatibleStrategies)
    if strategy not in compatible:
        raise RuntimeError(
            f"Strategy '{strategy}' is not compatible with this setup or license. Available: {', '.join(compatible)}"
        )
    operation_input = setup.operations.createInput(strategy)
    if not operation_input:
        raise RuntimeError(f"Fusion could not create an OperationInput for strategy: {strategy}.")
    tool_index = payload_int(payload, "tool_index", -1)
    library_url = str(payload.get("tool_library_url", "")).strip()
    selected_tool = None
    if tool_index >= 0:
        selected_tool = cam_tool_for_input(cam, tool_index, library_url)
        operation_input.tool = selected_tool
    name = str(payload.get("name", "")).strip()
    if name:
        operation_input.displayName = name
    expressions = payload.get("parameter_expressions", {})
    if not isinstance(expressions, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in expressions.items()):
        raise RuntimeError("parameter_expressions must be an object whose keys and values are strings.")
    applied = {}
    for parameter_name, expression in expressions.items():
        parameter = operation_input.parameters.itemByName(parameter_name)
        if not parameter:
            raise RuntimeError(f"CAM operation parameter not found for strategy '{strategy}': {parameter_name}.")
        parameter.expression = expression
        applied[parameter_name] = expression
    operation = setup.operations.add(operation_input)
    if not operation:
        raise RuntimeError("Fusion could not create the CAM operation.")
    operation_index = setup.allOperations.count - 1
    future = None
    if payload_bool(payload, "generate_toolpath", False):
        future = cam.generateToolpath(operation)
    return {
        "ok": True,
        "created": "cam_operation",
        "setupIndex": setup_index,
        "tool": serialize_cam_tool(selected_tool, tool_index) if selected_tool else None,
        "appliedParameterExpressions": applied,
        "operation": serialize_cam_operation(operation, operation_index),
        "toolpathGeneration": {
            "started": future is not None,
            "numberOfOperations": future.numberOfOperations if future else 0,
            "isGenerationCompleted": bool(future.isGenerationCompleted) if future else False,
        },
    }


POST_LIBRARY_LOCATIONS = {
    "local": adsk.cam.LibraryLocations.LocalLibraryLocation,
    "cloud": adsk.cam.LibraryLocations.CloudLibraryLocation,
    "online_samples": adsk.cam.LibraryLocations.OnlineSamplesLibraryLocation,
    "external": adsk.cam.LibraryLocations.ExternalLibraryLocation,
    "fusion": adsk.cam.LibraryLocations.Fusion360LibraryLocation,
    "hub": adsk.cam.LibraryLocations.HubLibraryLocation,
}

POST_CAPABILITIES = {
    "undefined": adsk.cam.PostCapabilities.Undefined,
    "milling": adsk.cam.PostCapabilities.Milling,
    "turning": adsk.cam.PostCapabilities.Turning,
    "setup_sheet": adsk.cam.PostCapabilities.SetupSheet,
    "intermediate": adsk.cam.PostCapabilities.Intermediate,
    "jet": adsk.cam.PostCapabilities.Jet,
    "additive": adsk.cam.PostCapabilities.Additive,
    "inspection": adsk.cam.PostCapabilities.Inspection,
    "machine_simulation": adsk.cam.PostCapabilities.MachineSimulation,
}


def query_post_processors(location_name: str, capability_name: str, vendor: str, search: str = "") -> list[Any]:
    location = POST_LIBRARY_LOCATIONS.get(location_name.strip().lower())
    if location is None:
        raise RuntimeError(f"Unsupported post location. Use one of: {', '.join(POST_LIBRARY_LOCATIONS)}.")
    capability = POST_CAPABILITIES.get(capability_name.strip().lower())
    if capability is None:
        raise RuntimeError(f"Unsupported post capability. Use one of: {', '.join(POST_CAPABILITIES)}.")
    post_library = adsk.cam.CAMManager.get().libraryManager.postLibrary
    query = post_library.createQuery(location)
    query.capability = capability
    query.vendor = vendor.strip()
    configurations = list(query.execute())
    normalized_search = search.strip().casefold()
    if normalized_search:
        configurations = [
            config for config in configurations
            if normalized_search in config.description.casefold() or normalized_search in config.vendor.casefold()
        ]
    return configurations


def serialize_post_configuration(configuration: Any, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "description": configuration.description,
        "vendor": configuration.vendor,
        "version": configuration.version,
        "extension": configuration.extension,
        "capability": str(configuration.capability),
    }


def list_cam_post_processors(payload: dict[str, Any]) -> dict[str, Any]:
    location = str(payload.get("location", "fusion"))
    capability = str(payload.get("capability", "milling"))
    vendor = str(payload.get("vendor", ""))
    search = str(payload.get("search", ""))
    configurations = query_post_processors(location, capability, vendor, search)
    max_items = validate_max_items(payload, 200)
    return {
        "ok": True,
        "location": location,
        "capability": capability,
        "postCount": len(configurations),
        "truncated": len(configurations) > max_items,
        "posts": [serialize_post_configuration(config, index) for index, config in enumerate(configurations[:max_items])],
    }


def serialize_nc_program(program: adsk.cam.NCProgram, index: int) -> dict[str, Any]:
    post = safe_attr(program, "postConfiguration")
    operations = program.operations
    return {
        "index": index,
        "id": program.operationId,
        "name": program.name,
        "operationCount": len(operations),
        "filteredOperationCount": len(program.filteredOperations),
        "hasError": bool(program.hasError),
        "error": program.error,
        "hasWarning": bool(program.hasWarning),
        "warning": program.warning,
        "post": serialize_post_configuration(post, -1) if post else None,
        "filename": cam_parameter_value(program.parameters, "nc_program_filename", ""),
        "outputFolder": cam_parameter_value(program.parameters, "nc_program_output_folder", ""),
    }


def list_nc_programs(_: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    programs = [serialize_nc_program(cam.ncPrograms.item(index), index) for index in range(cam.ncPrograms.count)]
    return {"ok": True, "ncProgramCount": len(programs), "ncPrograms": programs}


def set_cam_plain_value(parameters: Any, name: str, value: Any) -> None:
    parameter = parameters.itemByName(name)
    if not parameter:
        raise RuntimeError(f"Required CAM parameter is unavailable: {name}.")
    parameter_value = parameter.value
    parameter_value.value = value


def select_post_processor(payload: dict[str, Any]) -> Any:
    description = str(payload.get("post_description", "")).strip()
    if not description:
        return None
    configurations = query_post_processors(
        str(payload.get("post_location", "fusion")),
        str(payload.get("post_capability", "milling")),
        str(payload.get("post_vendor", "")),
    )
    matches = [config for config in configurations if config.description.casefold() == description.casefold()]
    if not matches:
        raise RuntimeError(f"Post processor not found by exact description: {description}.")
    if len(matches) > 1:
        vendors = ", ".join(sorted({config.vendor for config in matches}))
        raise RuntimeError(f"Multiple posts are named '{description}'. Narrow post_vendor. Matches: {vendors}.")
    return matches[0]


def create_nc_program(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    display_name = str(payload.get("display_name", "")).strip()
    filename = str(payload.get("filename", "")).strip()
    if not display_name or not filename:
        raise RuntimeError("display_name and filename are required.")
    if os.path.basename(filename) != filename:
        raise RuntimeError("filename must not contain a directory path.")
    output_folder = os.path.abspath(os.path.expanduser(str(payload.get("output_folder", "")).strip()))
    if not output_folder or not os.path.isdir(output_folder):
        raise RuntimeError(f"Output folder does not exist: {output_folder}")
    raw_indices = payload.get("setup_indices", [])
    if not isinstance(raw_indices, list) or any(isinstance(value, bool) or not isinstance(value, int) for value in raw_indices):
        raise RuntimeError("setup_indices must be a list of integers.")
    indices = raw_indices or list(range(cam.setups.count))
    if not indices:
        raise RuntimeError("At least one CAM setup is required to create an NC Program.")
    if len(set(indices)) != len(indices):
        raise RuntimeError("setup_indices must not contain duplicates.")
    setups = [cam_setup_by_index(cam, index) for index in indices]
    post = select_post_processor(payload)
    nc_input = cam.ncPrograms.createInput()
    nc_input.displayName = display_name
    nc_input.operations = setups
    set_cam_plain_value(nc_input.parameters, "nc_program_filename", filename)
    set_cam_plain_value(nc_input.parameters, "nc_program_output_folder", output_folder.replace("\\", "/"))
    set_cam_plain_value(nc_input.parameters, "nc_program_openInEditor", payload_bool(payload, "open_in_editor", False))
    if post:
        set_cam_plain_value(nc_input.parameters, "nc_program_nc_extension", post.extension)
    program = cam.ncPrograms.add(nc_input)
    if not program:
        raise RuntimeError("Fusion could not create the NC Program.")
    if post:
        program.postConfiguration = post
    return {
        "ok": True,
        "created": "nc_program",
        "setupIndices": indices,
        "ncProgram": serialize_nc_program(program, cam.ncPrograms.count - 1),
    }


def nc_program_by_index(cam: adsk.cam.CAM, index: int) -> adsk.cam.NCProgram:
    if index < 0 or index >= cam.ncPrograms.count:
        raise RuntimeError(f"nc_program_index out of range. Available NC Programs: {cam.ncPrograms.count}.")
    return cam.ncPrograms.item(index)


def postprocess_nc_program(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    index = payload_int(payload, "nc_program_index", 0)
    program = nc_program_by_index(cam, index)
    if not program.postConfiguration:
        raise RuntimeError("The NC Program has no post processor assigned.")
    if len(program.filteredOperations) < 1:
        raise RuntimeError("The NC Program has no valid generated toolpaths to post-process.")
    output_folder = str(cam_parameter_value(program.parameters, "nc_program_output_folder", ""))
    if not output_folder or not os.path.isdir(output_folder):
        raise RuntimeError(f"NC Program output folder does not exist: {output_folder}")
    options = adsk.cam.NCProgramPostProcessOptions.create()
    options.isFailOnToolNumberDuplication = payload_bool(payload, "fail_on_duplicate_tools", True)
    success = bool(program.postProcess(options))
    return {
        "ok": success,
        "postProcessed": success,
        "ncProgram": serialize_nc_program(program, index),
        "fusionHasActiveJobs": bool(APP.hasActiveJobs),
    }


def query_cam_machines(location_name: str, vendor: str, model: str, search: str = "") -> list[Any]:
    location = POST_LIBRARY_LOCATIONS.get(location_name.strip().lower())
    if location is None:
        raise RuntimeError(f"Unsupported machine location. Use one of: {', '.join(POST_LIBRARY_LOCATIONS)}.")
    machine_library = adsk.cam.CAMManager.get().libraryManager.machineLibrary
    query = machine_library.createQuery(location, vendor.strip(), model.strip())
    machines = list(query.execute())
    normalized_search = search.strip().casefold()
    if normalized_search:
        machines = [
            machine for machine in machines
            if normalized_search in machine.vendor.casefold()
            or normalized_search in machine.model.casefold()
            or normalized_search in machine.description.casefold()
        ]
    return machines


def serialize_cam_machine(machine: adsk.cam.Machine, index: int) -> dict[str, Any]:
    post_url = safe_attr(machine, "postURL")
    return {
        "index": index,
        "id": machine.id,
        "vendor": machine.vendor,
        "model": machine.model,
        "description": machine.description,
        "capabilities": str(machine.capabilities),
        "hasPost": bool(machine.hasPost),
        "postUrl": str(post_url) if post_url else None,
    }


def list_cam_machines(payload: dict[str, Any]) -> dict[str, Any]:
    location = str(payload.get("location", "fusion"))
    vendor = str(payload.get("vendor", ""))
    model = str(payload.get("model", ""))
    search = str(payload.get("search", ""))
    machines = query_cam_machines(location, vendor, model, search)
    max_items = validate_max_items(payload, 200)
    return {
        "ok": True,
        "location": location,
        "machineCount": len(machines),
        "truncated": len(machines) > max_items,
        "machines": [serialize_cam_machine(machine, index) for index, machine in enumerate(machines[:max_items])],
    }


def assign_cam_machine(payload: dict[str, Any]) -> dict[str, Any]:
    cam = cam_for_active_document()
    machine_id = str(payload.get("machine_id", "")).strip()
    if not machine_id:
        raise RuntimeError("machine_id is required. Use fusion_list_cam_machines to discover it.")
    machines = query_cam_machines(
        str(payload.get("location", "fusion")),
        str(payload.get("vendor", "")),
        str(payload.get("model", "")),
    )
    matches = [machine for machine in machines if machine.id == machine_id]
    if not matches:
        raise RuntimeError(f"Machine not found in the selected library query: {machine_id}.")
    if len(matches) > 1:
        raise RuntimeError(f"Machine ID is ambiguous in the selected library query: {machine_id}.")
    machine = matches[0]
    target = str(payload.get("target", "setup")).strip().lower()
    target_index = payload_int(payload, "target_index", 0)
    if target == "setup":
        item = cam_setup_by_index(cam, target_index)
        item.machine = machine
        target_name = item.name
    elif target in {"nc_program", "nc-program"}:
        item = nc_program_by_index(cam, target_index)
        item.machine = machine
        target_name = item.name
    else:
        raise RuntimeError("target must be 'setup' or 'nc_program'.")
    return {
        "ok": True,
        "assigned": True,
        "target": target,
        "targetIndex": target_index,
        "targetName": target_name,
        "machine": serialize_cam_machine(machine, -1),
    }


def active_drawing_document() -> adsk.drawing.DrawingDocument:
    if not APP or not APP.activeDocument:
        raise RuntimeError("No active Fusion document is available.")
    drawing_document = adsk.drawing.DrawingDocument.cast(APP.activeDocument)
    if not drawing_document:
        raise RuntimeError("The active document is not a Fusion drawing document.")
    return drawing_document


def drawing_status(_: dict[str, Any]) -> dict[str, Any]:
    document = active_drawing_document()
    drawing = document.drawing
    sheet = drawing.activeSheet
    return {
        "ok": True,
        "documentName": document.name,
        "isSaved": bool(document.isSaved),
        "isModified": bool(document.isModified),
        "isUpToDate": bool(document.isUpToDate),
        "activeSheet": {
            "name": safe_attr(sheet, "name", ""),
            "objectType": safe_attr(sheet, "objectType", ""),
        } if sheet else None,
    }


def export_drawing_pdf(payload: dict[str, Any]) -> dict[str, Any]:
    document = active_drawing_document()
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    if not output_path:
        raise RuntimeError("output_path is required.")
    if not output_path.lower().endswith(".pdf"):
        output_path += ".pdf"
    if os.path.exists(output_path) and not payload_bool(payload, "overwrite", False):
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.isdir(output_dir):
        raise RuntimeError(f"Output directory does not exist: {output_dir}")
    manager = document.drawing.exportManager
    options = manager.createPDFExportOptions(output_path)
    if not options:
        raise RuntimeError("Fusion could not create PDF export options.")
    options.openPDF = False
    options.useLineWeights = payload_bool(payload, "use_line_weights", True)
    sheet_range = str(payload.get("sheet_range", "")).strip()
    if sheet_range:
        options.sheetRange = sheet_range
    exported = bool(manager.execute(options))
    return {
        "ok": exported,
        "exported": exported,
        "format": "PDF",
        "outputPath": output_path,
        "sheetRange": sheet_range or "all",
    }


def list_workspaces(_: dict[str, Any]) -> dict[str, Any]:
    if not UI:
        raise RuntimeError("Fusion user interface is not available.")
    active = UI.activeWorkspace
    workspaces = []
    for index in range(UI.workspaces.count):
        workspace = UI.workspaces.item(index)
        workspaces.append(
            {
                "index": index,
                "id": workspace.id,
                "name": workspace.name,
                "isActive": bool(active and workspace.id == active.id),
                "isVisible": bool(safe_attr(workspace, "isVisible", True)),
                "productType": safe_attr(workspace, "productType", ""),
            }
        )
    return {"ok": True, "workspaceCount": len(workspaces), "workspaces": workspaces}


def activate_workspace(payload: dict[str, Any]) -> dict[str, Any]:
    if not UI:
        raise RuntimeError("Fusion user interface is not available.")
    workspace_id = str(payload.get("workspace_id", "")).strip()
    if not workspace_id:
        raise RuntimeError("workspace_id is required. Use fusion_list_workspaces to discover IDs.")
    workspace = UI.workspaces.itemById(workspace_id)
    if not workspace:
        raise RuntimeError(f"Workspace not found: {workspace_id}. Use fusion_list_workspaces to discover IDs.")
    activated = bool(workspace.activate())
    return {
        "ok": activated,
        "activated": activated,
        "workspaceId": workspace.id,
        "workspaceName": workspace.name,
    }


def serialize_camera(camera: adsk.core.Camera) -> dict[str, Any]:
    up = camera.upVector
    return {
        "eyeCm": point3d_data(camera.eye),
        "targetCm": point3d_data(camera.target),
        "upVector": {"x": up.x, "y": up.y, "z": up.z},
        "cameraType": str(camera.cameraType),
        "perspectiveAngleRadians": safe_attr(camera, "perspectiveAngle"),
        "isFitView": bool(camera.isFitView),
        "isSmoothTransition": bool(camera.isSmoothTransition),
    }


def viewport_status(_: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeViewport:
        raise RuntimeError("No active Fusion viewport is available.")
    viewport = APP.activeViewport
    return {
        "ok": True,
        "widthPx": viewport.width,
        "heightPx": viewport.height,
        "visualStyle": str(viewport.visualStyle),
        "isFullScreen": bool(viewport.isFullScreen),
        "camera": serialize_camera(viewport.camera),
    }


def set_camera(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeViewport:
        raise RuntimeError("No active Fusion viewport is available.")
    eye = adsk.core.Point3D.create(
        payload_float(payload, "eye_x_cm"),
        payload_float(payload, "eye_y_cm"),
        payload_float(payload, "eye_z_cm"),
    )
    target = adsk.core.Point3D.create(
        payload_float(payload, "target_x_cm", 0.0),
        payload_float(payload, "target_y_cm", 0.0),
        payload_float(payload, "target_z_cm", 0.0),
    )
    up = adsk.core.Vector3D.create(
        payload_float(payload, "up_x", 0.0),
        payload_float(payload, "up_y", 0.0),
        payload_float(payload, "up_z", 1.0),
    )
    if eye.distanceTo(target) <= 1e-9:
        raise RuntimeError("Camera eye and target must be different points.")
    if up.length <= 1e-9:
        raise RuntimeError("Camera up vector must be non-zero.")
    camera = APP.activeViewport.camera
    camera.eye = eye
    camera.target = target
    camera.upVector = up
    camera.isSmoothTransition = payload_bool(payload, "smooth_transition", False)
    APP.activeViewport.camera = camera
    return {"ok": True, "camera": serialize_camera(APP.activeViewport.camera)}


def set_viewport_visual_style(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeViewport:
        raise RuntimeError("No active Fusion viewport is available.")
    style_name = str(payload.get("style", "")).strip().lower()
    style_map = {
        "shaded": adsk.core.VisualStyles.ShadedVisualStyle,
        "shaded_with_hidden_edges": adsk.core.VisualStyles.ShadedWithHiddenEdgesVisualStyle,
        "shaded_with_visible_edges": adsk.core.VisualStyles.ShadedWithVisibleEdgesOnlyVisualStyle,
        "wireframe": adsk.core.VisualStyles.WireframeVisualStyle,
        "wireframe_with_hidden_edges": adsk.core.VisualStyles.WireframeWithHiddenEdgesVisualStyle,
        "wireframe_with_visible_edges": adsk.core.VisualStyles.WireframeWithVisibleEdgesOnlyVisualStyle,
    }
    style = style_map.get(style_name)
    if style is None:
        raise RuntimeError(
            "style must be one of: shaded, shaded_with_hidden_edges, shaded_with_visible_edges, "
            "wireframe, wireframe_with_hidden_edges, wireframe_with_visible_edges."
        )
    APP.activeViewport.visualStyle = style
    APP.activeViewport.refresh()
    return {
        "ok": True,
        "style": style_name,
        "visualStyle": str(APP.activeViewport.visualStyle),
    }


def toggle_mesh_face_groups(_: dict[str, Any]) -> dict[str, Any]:
    if not UI:
        raise RuntimeError("Fusion user interface is not available.")
    command = UI.commandDefinitions.itemById("FacegroupsToggleCmd")
    if not command:
        raise RuntimeError("Fusion command FacegroupsToggleCmd is not available in this installation.")
    command.execute()
    adsk.doEvents()
    if APP and APP.activeViewport:
        APP.activeViewport.refresh()
    return {
        "ok": True,
        "toggled": True,
        "commandId": "FacegroupsToggleCmd",
        "warning": "Fusion exposes this as a toggle command; query the UI if you need to know the current state.",
    }


def capture_viewport(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeViewport:
        raise RuntimeError("No active Fusion viewport is available.")
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    if not output_path:
        raise RuntimeError("output_path is required.")
    extension = os.path.splitext(output_path)[1].lower()
    if extension not in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}:
        raise RuntimeError("Viewport output must use .png, .jpg, .jpeg, .tif, .tiff, or .bmp.")
    if os.path.exists(output_path) and not payload_bool(payload, "overwrite", False):
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.isdir(output_dir):
        raise RuntimeError(f"Output directory does not exist: {output_dir}")
    width = payload_int(payload, "width_px", 0)
    height = payload_int(payload, "height_px", 0)
    if width < 0 or height < 0 or width > 16384 or height > 16384:
        raise RuntimeError("width_px and height_px must be between 0 and 16384.")
    captured = bool(APP.activeViewport.saveAsImageFile(output_path, width, height))
    return {
        "ok": captured,
        "captured": captured,
        "outputPath": output_path,
        "widthPx": width or APP.activeViewport.width,
        "heightPx": height or APP.activeViewport.height,
    }


def serialize_render_future(job_id: str, future: adsk.fusion.RenderFuture) -> dict[str, Any]:
    return {
        "jobId": job_id,
        "filename": safe_attr(future, "filename", ""),
        "progress": safe_attr(future, "progress", 0.0),
        "renderState": str(safe_attr(future, "renderState", "")),
        "imageWidth": safe_attr(future, "imageWidth", 0),
        "imageHeight": safe_attr(future, "imageHeight", 0),
        "isValid": bool(safe_attr(future, "isValid", False)),
    }


def start_local_render(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.splitext(output_path)[1].lower() not in {".png", ".jpg", ".jpeg", ".tiff"}:
        raise RuntimeError("Local render output must use .png, .jpg, .jpeg, or .tiff.")
    if os.path.exists(output_path) and not payload_bool(payload, "overwrite", False):
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    output_dir = os.path.dirname(output_path)
    if output_dir and not os.path.isdir(output_dir):
        raise RuntimeError(f"Output directory does not exist: {output_dir}")
    future = design.renderManager.rendering.startLocalRender(output_path, APP.activeViewport.camera)
    if not future:
        raise RuntimeError("Fusion could not start the local render.")
    job_id = str(uuid.uuid4())
    RENDER_FUTURES[job_id] = future
    return {"ok": True, "started": True, "asynchronous": True, "job": serialize_render_future(job_id, future)}


def list_render_jobs(_: dict[str, Any]) -> dict[str, Any]:
    invalid_ids = [job_id for job_id, future in RENDER_FUTURES.items() if not safe_attr(future, "isValid", False)]
    jobs = [serialize_render_future(job_id, future) for job_id, future in RENDER_FUTURES.items()]
    for job_id in invalid_ids:
        RENDER_FUTURES.pop(job_id, None)
    return {"ok": True, "jobCount": len(jobs), "jobs": jobs}


def capture_parameter_animation(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    if not APP.activeViewport:
        raise RuntimeError("No active Fusion viewport is available.")
    output_folder = os.path.abspath(os.path.expanduser(str(payload.get("output_folder", "")).strip()))
    if not output_folder or not os.path.isdir(output_folder):
        raise RuntimeError(f"Output folder does not exist: {output_folder}")
    parameter_name = str(payload.get("parameter_name", "")).strip()
    parameter = design.allParameters.itemByName(parameter_name)
    if not parameter:
        raise RuntimeError(f"Fusion parameter not found: {parameter_name}.")
    start_expression = str(payload.get("start_expression", "")).strip()
    end_expression = str(payload.get("end_expression", "")).strip()
    if not start_expression or not end_expression:
        raise RuntimeError("start_expression and end_expression are required.")
    start_value = design.unitsManager.evaluateExpression(start_expression, parameter.unit)
    end_value = design.unitsManager.evaluateExpression(end_expression, parameter.unit)
    if not math.isfinite(start_value) or not math.isfinite(end_value):
        raise RuntimeError("Animation expressions must evaluate to finite values with units compatible with the parameter.")
    frame_count = payload_int(payload, "frame_count", 10)
    if frame_count < 2 or frame_count > 300:
        raise RuntimeError("frame_count must be between 2 and 300.")
    width = payload_int(payload, "width_px", 0)
    height = payload_int(payload, "height_px", 0)
    if width < 0 or height < 0 or width > 16384 or height > 16384:
        raise RuntimeError("width_px and height_px must be between 0 and 16384.")
    prefix = str(payload.get("filename_prefix", "Frame")).strip() or "Frame"
    if any(character in prefix for character in '<>:"/\\|?*'):
        raise RuntimeError("filename_prefix contains characters that are invalid in Windows filenames.")
    paths = [os.path.join(output_folder, f"{prefix}{index:05d}.png") for index in range(frame_count)]
    if not payload_bool(payload, "overwrite", False):
        existing = [path for path in paths if os.path.exists(path)]
        if existing:
            raise RuntimeError(f"Refusing to overwrite existing animation frame: {existing[0]}")
    viewport = APP.activeViewport
    original_expression = parameter.expression
    original_camera = viewport.camera
    orbit_degrees = payload_float(payload, "orbit_degrees", 0.0)
    base_eye = original_camera.eye.copy()
    target = original_camera.target.copy()
    up = original_camera.upVector.copy()
    frames = []
    try:
        for index, path in enumerate(paths):
            fraction = index / (frame_count - 1)
            parameter.value = start_value + ((end_value - start_value) * fraction)
            if orbit_degrees:
                camera = viewport.camera
                eye = base_eye.copy()
                rotation = adsk.core.Matrix3D.create()
                rotation.setToRotation(math.radians(orbit_degrees * fraction), up, target)
                eye.transformBy(rotation)
                camera.eye = eye
                camera.target = target
                camera.upVector = up
                camera.isSmoothTransition = False
                viewport.camera = camera
            viewport.refresh()
            adsk.doEvents()
            captured = bool(viewport.saveAsImageFile(path, width, height))
            if not captured:
                raise RuntimeError(f"Fusion failed to capture animation frame {index}: {path}")
            frames.append(path)
    finally:
        parameter.expression = original_expression
        viewport.camera = original_camera
        viewport.refresh()
    return {
        "ok": True,
        "captured": True,
        "parameterName": parameter_name,
        "frameCount": len(frames),
        "outputFolder": output_folder,
        "filenamePrefix": prefix,
        "orbitDegrees": orbit_degrees,
        "restoredOriginalState": True,
        "firstFrame": frames[0],
        "lastFrame": frames[-1],
    }


def create_document(_: dict[str, Any]) -> dict[str, Any]:
    if not APP:
        raise RuntimeError("Fusion application is not available.")
    document = APP.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    return {
        "ok": document is not None,
        "created": "fusion_design_document",
        "documentName": document.name if document else None,
        "documentCount": APP.documents.count,
    }


def serialize_data_folder(folder: adsk.core.DataFolder, depth: int, max_depth: int) -> dict[str, Any]:
    data = {
        "id": folder.id,
        "name": folder.name,
        "isRoot": bool(folder.isRoot),
        "fileCount": folder.dataFiles.count,
    }
    if depth >= max_depth:
        data["foldersTruncated"] = folder.dataFolders.count > 0
        data["folders"] = []
    else:
        data["folders"] = [
            serialize_data_folder(folder.dataFolders.item(index), depth + 1, max_depth)
            for index in range(folder.dataFolders.count)
        ]
    return data


def list_cloud_projects(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.data:
        raise RuntimeError("Fusion cloud data is not available. Verify that Fusion is online and signed in.")
    max_depth = payload_int(payload, "max_depth", 5)
    if max_depth < 0 or max_depth > 20:
        raise RuntimeError("max_depth must be between 0 and 20.")
    projects = []
    data_projects = APP.data.dataProjects
    active_project = APP.data.activeProject
    for index in range(data_projects.count):
        project = data_projects.item(index)
        projects.append(
            {
                "index": index,
                "id": project.id,
                "name": project.name,
                "isActive": bool(active_project and project.id == active_project.id),
                "rootFolder": serialize_data_folder(project.rootFolder, 0, max_depth),
            }
        )
    active_hub = APP.data.activeHub
    return {
        "ok": True,
        "activeHub": {
            "id": safe_attr(active_hub, "id", ""),
            "name": safe_attr(active_hub, "name", ""),
        } if active_hub else None,
        "projectCount": len(projects),
        "projects": projects,
    }


def data_project_by_id(project_id: str) -> adsk.core.DataProject:
    if not APP or not APP.data:
        raise RuntimeError("Fusion cloud data is not available. Verify that Fusion is online and signed in.")
    normalized = project_id.strip()
    if not normalized:
        raise RuntimeError("project_id is required. Use fusion_list_cloud_projects to discover it.")
    project = APP.data.dataProjects.itemById(normalized)
    if not project:
        raise RuntimeError(f"Project not found in the active hub: {normalized}.")
    return project


def resolve_data_folder(project: adsk.core.DataProject, folder_path: str) -> adsk.core.DataFolder:
    folder = project.rootFolder
    segments = [segment.strip() for segment in folder_path.replace("\\", "/").split("/") if segment.strip()]
    for segment in segments:
        child = folder.dataFolders.itemByName(segment)
        if not child:
            available = [folder.dataFolders.item(index).name for index in range(folder.dataFolders.count)]
            raise RuntimeError(
                f"Cloud folder '{segment}' was not found below '{folder.name}'. Available: {', '.join(available) or '(none)'}"
            )
        folder = child
    return folder


def save_document_as(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeDocument:
        raise RuntimeError("No active Fusion document is available.")
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("name is required.")
    project = data_project_by_id(str(payload.get("project_id", "")))
    folder_path = str(payload.get("folder_path", "")).strip()
    folder = resolve_data_folder(project, folder_path)
    description = str(payload.get("description", "Saved by Fusion MCP"))
    tag = str(payload.get("tag", ""))
    saved = bool(APP.activeDocument.saveAs(name, folder, description, tag))
    return {
        "ok": saved,
        "saved": saved,
        "documentName": APP.activeDocument.name,
        "projectId": project.id,
        "projectName": project.name,
        "folderId": folder.id,
        "folderName": folder.name,
        "folderPath": folder_path or "/",
    }


def activate_document(payload: dict[str, Any]) -> dict[str, Any]:
    document_index = payload_int(payload, "document_index", 0)
    document = document_by_index(document_index)
    activated = bool(document.activate())
    return {
        "ok": activated,
        "activated": activated,
        "documentIndex": document_index,
        "documentName": document.name,
    }


def save_document(payload: dict[str, Any]) -> dict[str, Any]:
    if not APP or not APP.activeDocument:
        raise RuntimeError("No active Fusion document is available.")
    document = APP.activeDocument
    if not bool(document.isSaved):
        raise RuntimeError(
            "The active document has never been saved. Use Fusion's Save As dialog once before fusion_save_document."
        )
    comment = str(payload.get("comment", "Saved by Fusion MCP")).strip() or "Saved by Fusion MCP"
    saved = bool(document.save(comment))
    return {
        "ok": saved,
        "saved": saved,
        "documentName": document.name,
        "comment": comment,
    }


def close_document(payload: dict[str, Any]) -> dict[str, Any]:
    document_index = payload_int(payload, "document_index", 0)
    save_changes = payload_bool(payload, "save_changes", False)
    document = document_by_index(document_index)
    document_name = document.name
    closed = bool(document.close(save_changes))
    return {
        "ok": closed,
        "closed": closed,
        "documentName": document_name,
        "savedChanges": save_changes,
    }


def serialize_timeline_object(timeline_object: adsk.fusion.TimelineObject) -> dict[str, Any]:
    entity = timeline_object.entity
    return {
        "index": timeline_object.index,
        "name": timeline_object.name,
        "isGroup": bool(timeline_object.isGroup),
        "isSuppressed": bool(timeline_object.isSuppressed),
        "isRolledBack": bool(timeline_object.isRolledBack),
        "healthState": str(timeline_object.healthState),
        "errorOrWarningMessage": timeline_object.errorOrWarningMessage,
        "entityObjectType": getattr(entity, "objectType", "") if entity else None,
    }


def list_timeline(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    timeline = design.timeline
    max_items = max(1, payload_int(payload, "max_items", 500))
    items = [
        serialize_timeline_object(timeline.item(index))
        for index in range(min(timeline.count, max_items))
    ]
    return {
        "ok": True,
        "timelineCount": timeline.count,
        "markerPosition": timeline.markerPosition,
        "returnedCount": len(items),
        "timeline": items,
    }


def parameter_collection_names(collection: Any) -> list[str]:
    if collection is None:
        return []
    try:
        return [collection.item(index).name for index in range(collection.count)]
    except Exception:
        try:
            return [item.name for item in collection]
        except Exception:
            return []


def inspect_timeline_dependencies(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    timeline_index = payload_int(payload, "timeline_index", 0)
    timeline_object = timeline_object_by_index(design, timeline_index)
    entity = timeline_object.entity
    if entity is None:
        return {
            "ok": True,
            "timelineObject": serialize_timeline_object(timeline_object),
            "linkedFeatures": [],
            "parameters": [],
        }

    linked_features = []
    linked = getattr(entity, "linkedFeatures", None)
    if linked is not None:
        try:
            for index in range(linked.count):
                feature = linked.item(index)
                linked_features.append(
                    {
                        "name": getattr(feature, "name", ""),
                        "objectType": getattr(feature, "objectType", ""),
                        "timelineIndex": getattr(getattr(feature, "timelineObject", None), "index", -1),
                    }
                )
        except Exception:
            pass

    parameters = []
    for index in range(design.allParameters.count):
        parameter = design.allParameters.item(index)
        created_by = getattr(parameter, "createdBy", None)
        try:
            belongs_to_entity = created_by == entity
        except Exception:
            belongs_to_entity = False
        if not belongs_to_entity:
            continue
        data = serialize_parameter(parameter)
        data["dependencyParameters"] = parameter_collection_names(
            getattr(parameter, "dependencyParameters", None)
        )
        data["dependentParameters"] = parameter_collection_names(
            getattr(parameter, "dependentParameters", None)
        )
        parameters.append(data)

    return {
        "ok": True,
        "timelineObject": serialize_timeline_object(timeline_object),
        "linkedFeatures": linked_features,
        "parameters": parameters,
    }


def rename_timeline_object(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    timeline_index = payload_int(payload, "timeline_index", 0)
    name = str(payload.get("name", "")).strip()
    if not name:
        raise RuntimeError("Timeline object name is required.")
    timeline_object = timeline_object_by_index(design, timeline_index)
    old_name = timeline_object.name
    timeline_object.name = name
    return {
        "ok": True,
        "oldName": old_name,
        "timelineObject": serialize_timeline_object(timeline_object),
    }


def set_timeline_suppression(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    timeline_index = payload_int(payload, "timeline_index", 0)
    timeline_object = timeline_object_by_index(design, timeline_index)
    timeline_object.isSuppressed = payload_bool(payload, "is_suppressed")
    return {
        "ok": True,
        "timelineObject": serialize_timeline_object(timeline_object),
    }


def delete_timeline_object(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    timeline_index = payload_int(payload, "timeline_index", 0)
    timeline_object = timeline_object_by_index(design, timeline_index)
    entity = timeline_object.entity
    if entity is None or not hasattr(entity, "deleteMe"):
        raise RuntimeError("This timeline object has no deletable entity.")
    name = timeline_object.name
    object_type = getattr(entity, "objectType", "")
    deleted = bool(entity.deleteMe())
    return {
        "ok": deleted,
        "deleted": deleted,
        "name": name,
        "entityObjectType": object_type,
        "remainingTimelineCount": design.timeline.count,
    }


def export_step(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    overwrite = bool(payload.get("overwrite", False))

    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.exists(output_path) and not overwrite:
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")

    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    export_manager = design.exportManager
    options = export_manager.createSTEPExportOptions(output_path)
    success = bool(export_manager.execute(options))

    return {
        "ok": success,
        "outputPath": output_path,
        "exported": success,
    }


def export_stl(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    overwrite = bool(payload.get("overwrite", False))

    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.exists(output_path) and not overwrite:
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")

    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    export_manager = design.exportManager
    options = export_manager.createSTLExportOptions(root, output_path)
    options.sendToPrintUtility = False
    success = bool(export_manager.execute(options))

    return {
        "ok": success,
        "outputPath": output_path,
        "exported": success,
    }


def export_printable_stl(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    overwrite = payload_bool(payload, "overwrite", False)
    body_index = payload_int(payload, "body_index", -1)
    allow_non_printable = payload_bool(payload, "allow_non_printable", False)
    min_volume_cm3 = payload_float(payload, "min_volume_cm3", 0.001)

    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.splitext(output_path)[1].lower() != ".stl":
        raise RuntimeError("output_path must end with .stl.")
    if os.path.exists(output_path) and not overwrite:
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    if min_volume_cm3 < 0:
        raise RuntimeError("min_volume_cm3 must be greater than or equal to zero.")

    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    if body_index >= 0:
        body = root_body_by_index(root, body_index)
        body_data = serialize_body(body, body_index)
        issues = []
        volume_cm3 = numeric_volume_cm3(body_data.get("volumeCm3"))
        if not body_data["isSolid"]:
            issues.append("Selected body is not a closed solid.")
        if volume_cm3 <= min_volume_cm3:
            issues.append(
                f"Selected body volume {volume_cm3:.6g} cm^3 is not greater than min_volume_cm3 {min_volume_cm3:.6g}."
            )
        printability_report = {
            "ok": True,
            "scope": "body",
            "body": body_data,
            "overallStatus": "basic_checks_pass" if not issues else "not_printable",
            "isLikelyPrintable": not issues,
            "blockingIssueCount": len(issues),
            "issues": issues,
            "note": "This is a basic geometry check only; final printability must be verified in a slicer.",
        }
        export_target: Any = body
    else:
        printability_report = basic_printability_report(
            {
                "min_volume_cm3": min_volume_cm3,
                "include_hidden": False,
            }
        )
        export_target = root

    if not bool(printability_report.get("isLikelyPrintable", False)) and not allow_non_printable:
        raise RuntimeError(
            "Printability checks did not pass. Re-run with allow_non_printable=true to export anyway. "
            f"Status: {printability_report.get('overallStatus')}"
        )

    export_manager = design.exportManager
    options = export_manager.createSTLExportOptions(export_target, output_path)
    options.sendToPrintUtility = False
    success = bool(export_manager.execute(options))

    return {
        "ok": success,
        "exported": success,
        "format": "stl",
        "outputPath": output_path,
        "target": "body" if body_index >= 0 else "root_component",
        "bodyIndex": body_index if body_index >= 0 else None,
        "allowNonPrintable": allow_non_printable,
        "printabilityReport": printability_report,
    }


def import_step(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))

    if not input_path:
        raise RuntimeError("input_path is required.")
    if not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")

    import_manager = APP.importManager
    options = import_manager.createSTEPImportOptions(input_path)
    success = bool(import_manager.importToTarget(options, design.rootComponent))

    return {
        "ok": success,
        "inputPath": input_path,
        "imported": success,
    }


def export_sketch_dxf(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    sketch_index = payload_int(payload, "sketch_index", 0)
    sketch = root_sketch_by_index(root, sketch_index)
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    overwrite = payload_bool(payload, "overwrite", False)
    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.exists(output_path) and not overwrite:
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)

    try:
        options = design.exportManager.createDXFSketchExportOptions(output_path, sketch)
        success = bool(design.exportManager.execute(options))
    except Exception:
        success = bool(sketch.saveAsDXF(output_path))
    return {
        "ok": success,
        "exported": success,
        "format": "dxf",
        "outputPath": output_path,
        "sketch": serialize_sketch(sketch, sketch_index),
    }


def import_dxf(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))
    if not input_path or not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")
    plane = resolve_sketch_plane(
        root,
        str(payload.get("plane_name", "xy")),
        payload_int(payload, "construction_plane_index", -1),
    )
    options = APP.importManager.createDXF2DImportOptions(input_path, plane)
    results = APP.importManager.importToTarget2(options, root)
    if results is None:
        raise RuntimeError("Fusion failed to import the DXF file.")
    created = [
        {
            "objectType": getattr(results.item(index), "objectType", ""),
            "name": getattr(results.item(index), "name", ""),
        }
        for index in range(results.count)
    ]
    return {
        "ok": True,
        "imported": True,
        "format": "dxf",
        "inputPath": input_path,
        "createdCount": results.count,
        "created": created,
    }


def import_svg(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))
    if not input_path or not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")
    if os.path.splitext(input_path)[1].lower() != ".svg":
        raise RuntimeError("input_path must point to an .svg file.")
    plane = resolve_sketch_plane(
        root,
        str(payload.get("plane_name", "xy")),
        payload_int(payload, "construction_plane_index", -1),
    )
    name = str(payload.get("name", "Imported SVG")).strip() or "Imported SVG"
    x_cm = payload_float(payload, "x_cm", 0.0)
    y_cm = payload_float(payload, "y_cm", 0.0)
    scale = payload_float(payload, "scale", 1.0)
    if scale <= 0:
        raise RuntimeError("scale must be greater than zero.")

    sketch = root.sketches.add(plane)
    sketch.name = name
    imported = bool(sketch.importSVG(input_path, x_cm, y_cm, scale))
    if not imported:
        try:
            sketch.deleteMe()
        except Exception:
            pass
        raise RuntimeError("Fusion failed to import the SVG file.")
    sketch_index = root.sketches.count - 1
    return {
        "ok": True,
        "imported": True,
        "format": "svg",
        "inputPath": input_path,
        "sketch": serialize_sketch(sketch, sketch_index),
        "curveCount": sketch.sketchCurves.count,
        "profileCount": sketch.profiles.count,
    }


def export_cad(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    format_name = str(payload.get("format", "")).strip().lower()
    factories = {
        "iges": design.exportManager.createIGESExportOptions,
        "sat": design.exportManager.createSATExportOptions,
        "smt": design.exportManager.createSMTExportOptions,
    }
    factory = factories.get(format_name)
    if factory is None:
        raise RuntimeError("format must be one of: iges, sat, smt.")
    output_path = os.path.abspath(os.path.expanduser(str(payload.get("output_path", "")).strip()))
    overwrite = payload_bool(payload, "overwrite", False)
    if not output_path:
        raise RuntimeError("output_path is required.")
    if os.path.exists(output_path) and not overwrite:
        raise RuntimeError(f"Refusing to overwrite existing file: {output_path}")
    output_dir = os.path.dirname(output_path)
    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
    success = bool(design.exportManager.execute(factory(output_path)))
    return {"ok": success, "exported": success, "format": format_name, "outputPath": output_path}


def import_cad(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    format_name = str(payload.get("format", "")).strip().lower()
    factories = {
        "iges": APP.importManager.createIGESImportOptions,
        "sat": APP.importManager.createSATImportOptions,
        "smt": APP.importManager.createSMTImportOptions,
    }
    factory = factories.get(format_name)
    if factory is None:
        raise RuntimeError("format must be one of: iges, sat, smt.")
    input_path = os.path.abspath(os.path.expanduser(str(payload.get("input_path", "")).strip()))
    if not input_path or not os.path.exists(input_path):
        raise RuntimeError(f"Input file not found: {input_path}")
    success = bool(APP.importManager.importToTarget(factory(input_path), design.rootComponent))
    return {"ok": success, "imported": success, "format": format_name, "inputPath": input_path}


def execute_script(payload: dict[str, Any]) -> dict[str, Any]:
    script = str(payload.get("script", ""))
    if not script.strip():
        raise RuntimeError("script is required.")

    design = active_design()
    root = design.rootComponent if design else None
    scope: dict[str, Any] = {
        "__builtins__": __builtins__,
        "adsk": adsk,
        "app": APP,
        "ui": UI,
        "design": design,
        "root": root,
        "result": None,
    }

    exec(script, scope, scope)

    return {
        "ok": True,
        "result": json_safe(scope.get("result")),
    }


class BridgeRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        try:
            if not self.authorize_request():
                return

            if self.path == "/health":
                self.write_json(
                    200,
                    {
                        "ok": True,
                        "bridge": {
                            "host": HOST,
                            "port": PORT,
                            "version": BRIDGE_VERSION,
                            "protocolVersion": BRIDGE_PROTOCOL_VERSION,
                        },
                    },
                )
                return

            if self.path == "/status":
                self.write_json(200, MainThreadDispatcher.invoke(get_status))
                return

            if self.path == "/documents":
                self.write_json(200, MainThreadDispatcher.invoke(list_documents))
                return

            if self.path == "/design/summary":
                self.write_json(200, MainThreadDispatcher.invoke(active_design_summary))
                return

            if self.path == "/parameters":
                self.write_json(200, MainThreadDispatcher.invoke(list_user_parameters))
                return

            if self.path == "/bodies":
                self.write_json(200, MainThreadDispatcher.invoke(list_bodies))
                return

            if self.path == "/surfaces":
                self.write_json(200, MainThreadDispatcher.invoke(list_surface_bodies))
                return

            if self.path == "/meshes":
                self.write_json(200, MainThreadDispatcher.invoke(list_mesh_bodies))
                return

            if self.path == "/sketches":
                self.write_json(200, MainThreadDispatcher.invoke(list_sketches))
                return

            if self.path == "/components":
                self.write_json(200, MainThreadDispatcher.invoke(list_components))
                return

            if self.path == "/construction-planes":
                self.write_json(200, MainThreadDispatcher.invoke(list_construction_planes))
                return

            if self.path == "/construction-geometry":
                self.write_json(200, MainThreadDispatcher.invoke(list_construction_geometry))
                return

            if self.path == "/appearances":
                self.write_json(200, MainThreadDispatcher.invoke(list_appearances))
                return

            self.write_json(404, {"ok": False, "error": f"Unknown endpoint: {self.path}"})
        except Exception as exc:
            self.handle_exception(exc)

    def do_POST(self) -> None:
        try:
            if not self.authorize_request():
                return

            payload = self.read_json()

            if self.path == "/bridge/reload":
                self.write_json(202, schedule_bridge_reload(payload))
                return

            if self.path == "/sketches/curves":
                self.write_json(200, MainThreadDispatcher.invoke(list_sketch_curves, payload))
                return

            if self.path == "/sketches/profiles":
                self.write_json(200, MainThreadDispatcher.invoke(list_sketch_profiles, payload))
                return

            if self.path == "/sketches/inspect":
                self.write_json(200, MainThreadDispatcher.invoke(inspect_sketch, payload))
                return

            if self.path == "/entities/find":
                self.write_json(200, MainThreadDispatcher.invoke(find_entities, payload))
                return

            if self.path == "/entities/resolve-token":
                self.write_json(200, MainThreadDispatcher.invoke(resolve_entity_token, payload))
                return

            if self.path == "/printability/report":
                self.write_json(200, MainThreadDispatcher.invoke(basic_printability_report, payload))
                return

            if self.path == "/parameters/all":
                self.write_json(200, MainThreadDispatcher.invoke(list_all_parameters, payload))
                return

            if self.path == "/parameters/upsert":
                self.write_json(200, MainThreadDispatcher.invoke(upsert_user_parameter, payload))
                return

            if self.path == "/parameters/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_user_parameter, payload))
                return

            if self.path == "/bodies/topology":
                self.write_json(200, MainThreadDispatcher.invoke(list_body_topology, payload))
                return

            if self.path == "/sketches/rectangle":
                self.write_json(200, MainThreadDispatcher.invoke(create_rectangle_sketch, payload))
                return

            if self.path == "/sketches/circle":
                self.write_json(200, MainThreadDispatcher.invoke(create_circle_sketch, payload))
                return

            if self.path == "/sketches/line":
                self.write_json(200, MainThreadDispatcher.invoke(create_line_sketch, payload))
                return

            if self.path == "/sketches/arc":
                self.write_json(200, MainThreadDispatcher.invoke(create_arc_sketch, payload))
                return

            if self.path == "/sketches/polyline":
                self.write_json(200, MainThreadDispatcher.invoke(create_polyline_sketch, payload))
                return

            if self.path == "/sketches/polygon":
                self.write_json(200, MainThreadDispatcher.invoke(create_polygon_sketch, payload))
                return

            if self.path == "/sketches/slot":
                self.write_json(200, MainThreadDispatcher.invoke(create_slot_sketch, payload))
                return

            if self.path == "/sketches/offset":
                self.write_json(200, MainThreadDispatcher.invoke(offset_sketch_curves, payload))
                return

            if self.path == "/sketches/constraints/add":
                self.write_json(200, MainThreadDispatcher.invoke(add_sketch_constraint, payload))
                return

            if self.path == "/sketches/dimensions/add":
                self.write_json(200, MainThreadDispatcher.invoke(add_sketch_dimension, payload))
                return

            if self.path == "/construction-planes/offset":
                self.write_json(200, MainThreadDispatcher.invoke(create_offset_construction_plane, payload))
                return

            if self.path == "/construction-planes/midplane":
                self.write_json(200, MainThreadDispatcher.invoke(create_midplane, payload))
                return

            if self.path == "/construction-planes/angle":
                self.write_json(200, MainThreadDispatcher.invoke(create_angled_construction_plane, payload))
                return

            if self.path == "/construction-points/from-sketch-point":
                self.write_json(200, MainThreadDispatcher.invoke(create_construction_point_from_sketch_point, payload))
                return

            if self.path == "/construction-axes/two-points":
                self.write_json(200, MainThreadDispatcher.invoke(create_construction_axis_by_two_points, payload))
                return

            if self.path == "/construction-planes/three-points":
                self.write_json(200, MainThreadDispatcher.invoke(create_construction_plane_by_three_points, payload))
                return

            if self.path == "/construction-geometry/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_construction_entity, payload))
                return

            if self.path == "/construction-geometry/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_construction_entity, payload))
                return

            if self.path == "/geometry/box":
                self.write_json(200, MainThreadDispatcher.invoke(create_box, payload))
                return

            if self.path == "/helpers/plate-with-holes":
                self.write_json(200, MainThreadDispatcher.invoke(create_plate_with_holes, payload))
                return

            if self.path == "/helpers/printable-svg-plate":
                self.write_json(200, MainThreadDispatcher.invoke(create_printable_svg_plate, payload))
                return

            if self.path == "/geometry/cylinder":
                self.write_json(200, MainThreadDispatcher.invoke(create_cylinder, payload))
                return

            if self.path == "/features/extrude":
                self.write_json(200, MainThreadDispatcher.invoke(extrude_profile, payload))
                return

            if self.path == "/features/revolve":
                self.write_json(200, MainThreadDispatcher.invoke(revolve_profile, payload))
                return

            if self.path == "/features/sweep":
                self.write_json(200, MainThreadDispatcher.invoke(sweep_profile, payload))
                return

            if self.path == "/features/hole":
                self.write_json(200, MainThreadDispatcher.invoke(create_hole, payload))
                return

            if self.path == "/features/fillet":
                self.write_json(200, MainThreadDispatcher.invoke(fillet_edges, payload))
                return

            if self.path == "/features/chamfer":
                self.write_json(200, MainThreadDispatcher.invoke(chamfer_edges, payload))
                return

            if self.path == "/features/combine":
                self.write_json(200, MainThreadDispatcher.invoke(combine_bodies, payload))
                return

            if self.path == "/features/shell":
                self.write_json(200, MainThreadDispatcher.invoke(shell_body, payload))
                return

            if self.path == "/features/mirror":
                self.write_json(200, MainThreadDispatcher.invoke(mirror_bodies, payload))
                return

            if self.path == "/features/pattern/rectangular":
                self.write_json(200, MainThreadDispatcher.invoke(rectangular_pattern_bodies, payload))
                return

            if self.path == "/features/pattern/circular":
                self.write_json(200, MainThreadDispatcher.invoke(circular_pattern_bodies, payload))
                return

            if self.path == "/features/loft":
                self.write_json(200, MainThreadDispatcher.invoke(loft_profiles, payload))
                return

            if self.path == "/features/scale":
                self.write_json(200, MainThreadDispatcher.invoke(scale_bodies, payload))
                return

            if self.path == "/features/split-body":
                self.write_json(200, MainThreadDispatcher.invoke(split_body, payload))
                return

            if self.path == "/features/draft":
                self.write_json(200, MainThreadDispatcher.invoke(draft_faces, payload))
                return

            if self.path == "/features/thread":
                self.write_json(200, MainThreadDispatcher.invoke(thread_faces, payload))
                return

            if self.path == "/features/thicken":
                self.write_json(200, MainThreadDispatcher.invoke(thicken_faces, payload))
                return

            if self.path == "/features/replace-face":
                self.write_json(200, MainThreadDispatcher.invoke(replace_faces, payload))
                return

            if self.path == "/surfaces/patch":
                self.write_json(200, MainThreadDispatcher.invoke(patch_profile, payload))
                return

            if self.path == "/surfaces/stitch":
                self.write_json(200, MainThreadDispatcher.invoke(stitch_surface_bodies, payload))
                return

            if self.path == "/surfaces/unstitch":
                self.write_json(200, MainThreadDispatcher.invoke(unstitch_faces, payload))
                return

            if self.path == "/surfaces/extend":
                self.write_json(200, MainThreadDispatcher.invoke(extend_surface_edges, payload))
                return

            if self.path == "/surfaces/ruled":
                self.write_json(200, MainThreadDispatcher.invoke(create_ruled_surface, payload))
                return

            if self.path == "/surfaces/untrim":
                self.write_json(200, MainThreadDispatcher.invoke(untrim_surface_faces, payload))
                return

            if self.path == "/surfaces/trim":
                self.write_json(200, MainThreadDispatcher.invoke(trim_surfaces, payload))
                return

            if self.path == "/meshes/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_mesh_body, payload))
                return

            if self.path == "/meshes/visibility":
                self.write_json(200, MainThreadDispatcher.invoke(set_mesh_body_visibility, payload))
                return

            if self.path == "/meshes/appearance":
                self.write_json(200, MainThreadDispatcher.invoke(set_mesh_body_appearance, payload))
                return

            if self.path == "/meshes/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_mesh_body, payload))
                return

            if self.path == "/meshes/import":
                self.write_json(200, MainThreadDispatcher.invoke(import_mesh, payload))
                return

            if self.path == "/meshes/convert":
                self.write_json(200, MainThreadDispatcher.invoke(convert_mesh_to_brep, payload))
                return

            if self.path == "/meshes/reduce":
                self.write_json(200, MainThreadDispatcher.invoke(reduce_mesh, payload))
                return

            if self.path == "/meshes/repair":
                self.write_json(200, MainThreadDispatcher.invoke(repair_mesh, payload))
                return

            if self.path == "/meshes/combine":
                self.write_json(200, MainThreadDispatcher.invoke(combine_mesh_bodies, payload))
                return

            if self.path == "/sheet-metal/rules/list":
                self.write_json(200, MainThreadDispatcher.invoke(list_sheet_metal_rules, payload))
                return

            if self.path == "/sheet-metal/rules/create":
                self.write_json(200, MainThreadDispatcher.invoke(create_sheet_metal_rule, payload))
                return

            if self.path == "/sheet-metal/rules/activate":
                self.write_json(200, MainThreadDispatcher.invoke(activate_sheet_metal_rule, payload))
                return

            if self.path == "/sheet-metal/hem/open":
                self.write_json(200, MainThreadDispatcher.invoke(create_open_hem, payload))
                return

            if self.path == "/sheet-metal/rip":
                self.write_json(200, MainThreadDispatcher.invoke(create_sheet_metal_rip, payload))
                return

            if self.path == "/features/move/translate":
                self.write_json(200, MainThreadDispatcher.invoke(translate_bodies, payload))
                return

            if self.path == "/features/move/rotate":
                self.write_json(200, MainThreadDispatcher.invoke(rotate_bodies, payload))
                return

            if self.path == "/appearances/body":
                self.write_json(200, MainThreadDispatcher.invoke(set_body_appearance, payload))
                return

            if self.path == "/appearances/list":
                self.write_json(200, MainThreadDispatcher.invoke(list_appearances, payload))
                return

            if self.path == "/sketches/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_sketch, payload))
                return

            if self.path == "/sketches/visibility":
                self.write_json(200, MainThreadDispatcher.invoke(set_sketch_visibility, payload))
                return

            if self.path == "/sketches/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_sketch, payload))
                return

            if self.path == "/bodies/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_body, payload))
                return

            if self.path == "/bodies/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_body, payload))
                return

            if self.path == "/bodies/visibility":
                self.write_json(200, MainThreadDispatcher.invoke(set_body_visibility, payload))
                return

            if self.path == "/construction-planes/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_construction_plane, payload))
                return

            if self.path == "/construction-planes/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_construction_plane, payload))
                return

            if self.path == "/components":
                self.write_json(200, MainThreadDispatcher.invoke(create_component, payload))
                return

            if self.path == "/components/entities":
                self.write_json(200, MainThreadDispatcher.invoke(list_component_entities, payload))
                return

            if self.path == "/components/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_component, payload))
                return

            if self.path == "/components/visibility":
                self.write_json(200, MainThreadDispatcher.invoke(set_component_visibility, payload))
                return

            if self.path == "/components/activate":
                self.write_json(200, MainThreadDispatcher.invoke(activate_component, payload))
                return

            if self.path == "/components/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_component, payload))
                return

            if self.path == "/components/translate":
                self.write_json(200, MainThreadDispatcher.invoke(translate_component, payload))
                return

            if self.path == "/components/geometry/box":
                self.write_json(200, MainThreadDispatcher.invoke(create_box_in_component, payload))
                return

            if self.path == "/components/geometry/cylinder":
                self.write_json(200, MainThreadDispatcher.invoke(create_cylinder_in_component, payload))
                return

            if self.path == "/components/features/extrude":
                self.write_json(200, MainThreadDispatcher.invoke(extrude_component_profile, payload))
                return

            if self.path == "/assembly/tree":
                self.write_json(200, MainThreadDispatcher.invoke(list_assembly_tree, payload))
                return

            if self.path == "/assembly/entities":
                self.write_json(200, MainThreadDispatcher.invoke(list_occurrence_entities, payload))
                return

            if self.path == "/assembly/components/create":
                self.write_json(200, MainThreadDispatcher.invoke(create_nested_component, payload))
                return

            if self.path == "/assembly/components/move":
                self.write_json(200, MainThreadDispatcher.invoke(move_occurrence_to_component, payload))
                return

            if self.path == "/assembly/translate":
                self.write_json(200, MainThreadDispatcher.invoke(translate_occurrence, payload))
                return

            if self.path == "/manufacture/activate":
                self.write_json(200, MainThreadDispatcher.invoke(activate_manufacture_workspace, payload))
                return

            if self.path == "/manufacture/status":
                self.write_json(200, MainThreadDispatcher.invoke(manufacture_status, payload))
                return

            if self.path == "/manufacture/setups":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_setups, payload))
                return

            if self.path == "/manufacture/setups/create-milling":
                self.write_json(200, MainThreadDispatcher.invoke(create_milling_setup, payload))
                return

            if self.path == "/manufacture/strategies":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_strategies, payload))
                return

            if self.path == "/manufacture/toolpaths/generate":
                self.write_json(200, MainThreadDispatcher.invoke(generate_toolpaths, payload))
                return

            if self.path == "/manufacture/parameters":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_parameters, payload))
                return

            if self.path == "/manufacture/parameters/set":
                self.write_json(200, MainThreadDispatcher.invoke(set_cam_parameter, payload))
                return

            if self.path == "/manufacture/setups/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_cam_setup, payload))
                return

            if self.path == "/manufacture/setups/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_cam_setup, payload))
                return

            if self.path == "/manufacture/operations/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_cam_operation, payload))
                return

            if self.path == "/manufacture/operations/suppression":
                self.write_json(200, MainThreadDispatcher.invoke(set_cam_operation_suppression, payload))
                return

            if self.path == "/manufacture/operations/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_cam_operation, payload))
                return

            if self.path == "/manufacture/tools/document":
                self.write_json(200, MainThreadDispatcher.invoke(list_document_cam_tools, payload))
                return

            if self.path == "/manufacture/tools/library":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_tool_library, payload))
                return

            if self.path == "/manufacture/operations/create":
                self.write_json(200, MainThreadDispatcher.invoke(create_cam_operation, payload))
                return

            if self.path == "/manufacture/posts":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_post_processors, payload))
                return

            if self.path == "/manufacture/nc-programs":
                self.write_json(200, MainThreadDispatcher.invoke(list_nc_programs, payload))
                return

            if self.path == "/manufacture/nc-programs/create":
                self.write_json(200, MainThreadDispatcher.invoke(create_nc_program, payload))
                return

            if self.path == "/manufacture/nc-programs/postprocess":
                self.write_json(200, MainThreadDispatcher.invoke(postprocess_nc_program, payload))
                return

            if self.path == "/manufacture/machines":
                self.write_json(200, MainThreadDispatcher.invoke(list_cam_machines, payload))
                return

            if self.path == "/manufacture/machines/assign":
                self.write_json(200, MainThreadDispatcher.invoke(assign_cam_machine, payload))
                return

            if self.path == "/drawing/status":
                self.write_json(200, MainThreadDispatcher.invoke(drawing_status, payload))
                return

            if self.path == "/drawing/export/pdf":
                self.write_json(200, MainThreadDispatcher.invoke(export_drawing_pdf, payload))
                return

            if self.path == "/workspaces/list":
                self.write_json(200, MainThreadDispatcher.invoke(list_workspaces, payload))
                return

            if self.path == "/workspaces/activate":
                self.write_json(200, MainThreadDispatcher.invoke(activate_workspace, payload))
                return

            if self.path == "/viewport/status":
                self.write_json(200, MainThreadDispatcher.invoke(viewport_status, payload))
                return

            if self.path == "/viewport/camera":
                self.write_json(200, MainThreadDispatcher.invoke(set_camera, payload))
                return

            if self.path == "/viewport/visual-style":
                self.write_json(200, MainThreadDispatcher.invoke(set_viewport_visual_style, payload))
                return

            if self.path == "/viewport/mesh-face-groups/toggle":
                self.write_json(200, MainThreadDispatcher.invoke(toggle_mesh_face_groups, payload))
                return

            if self.path == "/viewport/capture":
                self.write_json(200, MainThreadDispatcher.invoke(capture_viewport, payload))
                return

            if self.path == "/render/start-local":
                self.write_json(200, MainThreadDispatcher.invoke(start_local_render, payload))
                return

            if self.path == "/render/jobs":
                self.write_json(200, MainThreadDispatcher.invoke(list_render_jobs, payload))
                return

            if self.path == "/render/parameter-animation":
                self.write_json(200, MainThreadDispatcher.invoke(capture_parameter_animation, payload))
                return

            if self.path == "/documents/create":
                self.write_json(200, MainThreadDispatcher.invoke(create_document, payload))
                return

            if self.path == "/data/projects":
                self.write_json(200, MainThreadDispatcher.invoke(list_cloud_projects, payload))
                return

            if self.path == "/documents/save-as":
                self.write_json(200, MainThreadDispatcher.invoke(save_document_as, payload))
                return

            if self.path == "/documents/activate":
                self.write_json(200, MainThreadDispatcher.invoke(activate_document, payload))
                return

            if self.path == "/documents/save":
                self.write_json(200, MainThreadDispatcher.invoke(save_document, payload))
                return

            if self.path == "/documents/close":
                self.write_json(200, MainThreadDispatcher.invoke(close_document, payload))
                return

            if self.path == "/timeline/list":
                self.write_json(200, MainThreadDispatcher.invoke(list_timeline, payload))
                return

            if self.path == "/timeline/rename":
                self.write_json(200, MainThreadDispatcher.invoke(rename_timeline_object, payload))
                return

            if self.path == "/timeline/suppression":
                self.write_json(200, MainThreadDispatcher.invoke(set_timeline_suppression, payload))
                return

            if self.path == "/timeline/delete":
                self.write_json(200, MainThreadDispatcher.invoke(delete_timeline_object, payload))
                return

            if self.path == "/timeline/dependencies":
                self.write_json(200, MainThreadDispatcher.invoke(inspect_timeline_dependencies, payload))
                return

            if self.path == "/exports/step":
                self.write_json(200, MainThreadDispatcher.invoke(export_step, payload))
                return

            if self.path == "/exports/stl":
                self.write_json(200, MainThreadDispatcher.invoke(export_stl, payload))
                return

            if self.path == "/exports/printable-stl":
                self.write_json(200, MainThreadDispatcher.invoke(export_printable_stl, payload))
                return

            if self.path == "/imports/step":
                self.write_json(200, MainThreadDispatcher.invoke(import_step, payload))
                return

            if self.path == "/exports/dxf":
                self.write_json(200, MainThreadDispatcher.invoke(export_sketch_dxf, payload))
                return

            if self.path == "/imports/dxf":
                self.write_json(200, MainThreadDispatcher.invoke(import_dxf, payload))
                return

            if self.path == "/imports/svg":
                self.write_json(200, MainThreadDispatcher.invoke(import_svg, payload))
                return

            if self.path == "/exports/cad":
                self.write_json(200, MainThreadDispatcher.invoke(export_cad, payload))
                return

            if self.path == "/imports/cad":
                self.write_json(200, MainThreadDispatcher.invoke(import_cad, payload))
                return

            if self.path == "/scripts/execute":
                self.write_json(200, MainThreadDispatcher.invoke(execute_script, payload))
                return

            self.write_json(404, {"ok": False, "error": f"Unknown endpoint: {self.path}"})
        except Exception as exc:
            self.handle_exception(exc)

    def authorize_request(self) -> bool:
        authorization = self.headers.get("Authorization", "")
        scheme, separator, supplied_token = authorization.partition(" ")
        try:
            expected_token = load_auth_token()
        except RuntimeError as exc:
            self.write_json(503, {"ok": False, "error": str(exc)})
            return False
        if separator and scheme.casefold() == "bearer" and hmac.compare_digest(
            supplied_token.strip(), expected_token
        ):
            return True
        self.write_json(
            401,
            {"ok": False, "error": "Unauthorized Fusion MCP request."},
            {"WWW-Authenticate": "Bearer"},
        )
        return False

    def read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        length = int(raw_length)
        if length <= 0:
            return {}

        body = self.rfile.read(length)
        if not body:
            return {}

        try:
            data = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON request body: {exc}") from exc

        if not isinstance(data, dict):
            raise RuntimeError("Request body must be a JSON object.")

        return data

    def write_json(
        self,
        status_code: int,
        payload: dict[str, Any],
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        content = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(content)

    def handle_exception(self, exc: Exception) -> None:
        log(f"Request failed: {traceback.format_exc()}")
        self.write_json(
            500,
            {
                "ok": False,
                "error": str(exc),
            },
        )

    def log_message(self, fmt: str, *args: Any) -> None:
        log(fmt % args)


def start_server() -> None:
    global HTTP_SERVER, HTTP_THREAD

    if HTTP_SERVER is not None:
        return

    load_auth_token()
    HTTP_SERVER = ThreadingHTTPServer((HOST, PORT), BridgeRequestHandler)
    HTTP_THREAD = threading.Thread(
        target=HTTP_SERVER.serve_forever,
        name="FusionCodexBridgeServer",
        daemon=True,
    )
    HTTP_THREAD.start()
    log(f"HTTP bridge listening on http://{HOST}:{PORT}")


def stop_server() -> None:
    global HTTP_SERVER, HTTP_THREAD

    if HTTP_SERVER is not None:
        HTTP_SERVER.shutdown()
        HTTP_SERVER.server_close()
        HTTP_SERVER = None

    if HTTP_THREAD is not None:
        HTTP_THREAD.join(timeout=5)
        HTTP_THREAD = None

    log("HTTP bridge stopped.")


def run(context: dict[str, Any]) -> None:
    try:
        MainThreadDispatcher.start()
        start_server()
    except Exception:
        log(f"Failed to start add-in:\n{traceback.format_exc()}")
        if UI:
            UI.messageBox("No se pudo iniciar FusionCodexBridge. Revisa el log de Fusion.")


def stop(context: dict[str, Any]) -> None:
    try:
        stop_server()
        MainThreadDispatcher.stop()
    except Exception:
        log(f"Failed to stop add-in:\n{traceback.format_exc()}")
