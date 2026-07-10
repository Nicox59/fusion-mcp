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

            self.write_json(404, {"ok": False, "error": f"Unknown endpoint: {self.path}"})
        except Exception as exc:
            self.handle_exception(exc)

    def do_POST(self) -> None:
        try:
            payload = self.read_json()

            if self.path == "/parameters/upsert":
                self.write_json(200, MainThreadDispatcher.invoke(upsert_user_parameter, payload))
                return

            if self.path == "/exports/step":
                self.write_json(200, MainThreadDispatcher.invoke(export_step, payload))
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
