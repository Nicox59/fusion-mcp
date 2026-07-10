from __future__ import annotations

import json
import os
import threading
import traceback
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import adsk.core
import adsk.fusion


APP = adsk.core.Application.get()
UI = APP.userInterface if APP else None
HOST = "127.0.0.1"
PORT = 19851
EVENT_ID = "FusionCodexBridge.Dispatch"
BRIDGE_VERSION = "0.1.0"

HTTP_SERVER: ThreadingHTTPServer | None = None
HTTP_THREAD: threading.Thread | None = None
EVENT_HANDLER: adsk.core.CustomEventHandler | None = None
CUSTOM_EVENT: adsk.core.CustomEvent | None = None
HANDLERS: list[Any] = []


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


def root_body_by_index(root: adsk.fusion.Component, body_index: int) -> adsk.fusion.BRepBody:
    if body_index < 0 or body_index >= root.bRepBodies.count:
        raise RuntimeError(f"body_index out of range. Available bodies: {root.bRepBodies.count}.")
    return root.bRepBodies.item(body_index)


def root_sketch_by_index(root: adsk.fusion.Component, sketch_index: int) -> adsk.fusion.Sketch:
    if sketch_index < 0 or sketch_index >= root.sketches.count:
        raise RuntimeError(f"sketch_index out of range. Available sketches: {root.sketches.count}.")
    return root.sketches.item(sketch_index)


def serialize_body(body: adsk.fusion.BRepBody, index: int) -> dict[str, Any]:
    bounding_box = body.boundingBox
    physical = body.physicalProperties

    return {
        "index": index,
        "name": body.name,
        "isSolid": bool(body.isSolid),
        "isVisible": bool(body.isVisible),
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
    }


def serialize_face(face: adsk.fusion.BRepFace, index: int) -> dict[str, Any]:
    return {
        "index": index,
        "objectType": getattr(face, "objectType", ""),
        "areaCm2": face.area,
        "edgeCount": face.edges.count,
    }


def add_extrude_from_profile(
    root: adsk.fusion.Component,
    profile: adsk.fusion.Profile,
    distance_cm: float,
    operation_name: str = "new_body",
) -> adsk.fusion.ExtrudeFeature:
    operation_map = {
        "new_body": adsk.fusion.FeatureOperations.NewBodyFeatureOperation,
        "join": adsk.fusion.FeatureOperations.JoinFeatureOperation,
        "cut": adsk.fusion.FeatureOperations.CutFeatureOperation,
        "intersect": adsk.fusion.FeatureOperations.IntersectFeatureOperation,
    }
    operation = operation_map.get(operation_name)
    if operation is None:
        raise RuntimeError("operation must be one of: new_body, join, cut, intersect.")

    distance = adsk.core.ValueInput.createByReal(distance_cm)
    extrudes = root.features.extrudeFeatures
    input_ = extrudes.createInput(profile, operation)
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


def create_rectangle_sketch(payload: dict[str, Any]) -> dict[str, Any]:
    design = require_design()
    root = design.rootComponent
    width_cm = payload_float(payload, "width_cm")
    depth_cm = payload_float(payload, "depth_cm")
    name = str(payload.get("name", "Rectangle sketch")).strip() or "Rectangle sketch"

    if width_cm <= 0 or depth_cm <= 0:
        raise RuntimeError("width_cm and depth_cm must be positive.")

    sketch = root.sketches.add(root.xYConstructionPlane)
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

    if radius_cm <= 0:
        raise RuntimeError("radius_cm must be positive.")

    sketch = root.sketches.add(root.xYConstructionPlane)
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

    extrude = add_extrude_from_profile(root, sketch.profiles.item(0), -abs(depth_cm), "cut")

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
            if self.path == "/health":
                self.write_json(
                    200,
                    {
                        "ok": True,
                        "bridge": {
                            "host": HOST,
                            "port": PORT,
                            "version": BRIDGE_VERSION,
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

            self.write_json(404, {"ok": False, "error": f"Unknown endpoint: {self.path}"})
        except Exception as exc:
            self.handle_exception(exc)

    def do_POST(self) -> None:
        try:
            payload = self.read_json()

            if self.path == "/parameters/upsert":
                self.write_json(200, MainThreadDispatcher.invoke(upsert_user_parameter, payload))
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

            if self.path == "/geometry/box":
                self.write_json(200, MainThreadDispatcher.invoke(create_box, payload))
                return

            if self.path == "/geometry/cylinder":
                self.write_json(200, MainThreadDispatcher.invoke(create_cylinder, payload))
                return

            if self.path == "/features/extrude":
                self.write_json(200, MainThreadDispatcher.invoke(extrude_profile, payload))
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

            if self.path == "/appearances/body":
                self.write_json(200, MainThreadDispatcher.invoke(set_body_appearance, payload))
                return

            if self.path == "/components":
                self.write_json(200, MainThreadDispatcher.invoke(create_component, payload))
                return

            if self.path == "/exports/step":
                self.write_json(200, MainThreadDispatcher.invoke(export_step, payload))
                return

            if self.path == "/exports/stl":
                self.write_json(200, MainThreadDispatcher.invoke(export_stl, payload))
                return

            if self.path == "/imports/step":
                self.write_json(200, MainThreadDispatcher.invoke(import_step, payload))
                return

            if self.path == "/scripts/execute":
                self.write_json(200, MainThreadDispatcher.invoke(execute_script, payload))
                return

            self.write_json(404, {"ok": False, "error": f"Unknown endpoint: {self.path}"})
        except Exception as exc:
            self.handle_exception(exc)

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

    def write_json(self, status_code: int, payload: dict[str, Any]) -> None:
        content = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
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
