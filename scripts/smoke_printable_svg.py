from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from server import main as fusion  # noqa: E402


SMOKE_SVG = """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="30mm" height="12mm" viewBox="0 0 30 12">
  <rect x="1" y="1" width="18" height="10" fill="none" stroke="#000000" stroke-width="0.2"/>
  <rect x="22" y="4" width="6" height="4" fill="none" stroke="#000000" stroke-width="0.2"/>
</svg>
"""


def decode(raw: str) -> dict[str, object]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Expected a JSON object response from Fusion MCP.")
    return data


def active_document_index() -> int | None:
    documents = decode(fusion.fusion_list_documents()).get("documents", [])
    if not isinstance(documents, list):
        return None
    for document in documents:
        if isinstance(document, dict) and document.get("isActive"):
            index = document.get("index")
            return int(index) if isinstance(index, int) else None
    return None


def write_smoke_svg(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SMOKE_SVG, encoding="utf-8")


def run_smoke(output_dir: Path) -> dict[str, object]:
    output_dir.mkdir(parents=True, exist_ok=True)
    svg_path = output_dir / "smoke-printable-input.svg"
    stl_path = output_dir / "smoke-printable-output.stl"
    write_smoke_svg(svg_path)

    created_document = False
    try:
        decode(fusion.fusion_create_document())
        created_document = True

        plate = decode(
            fusion.fusion_create_printable_svg_plate(
                input_path=str(svg_path),
                plate_width_cm=5.0,
                plate_depth_cm=2.5,
                plate_thickness_cm=0.3,
                feature_height_cm=0.08,
                mode="raised_join",
                svg_scale=0.12,
                profile_selection="largest",
                min_profile_area_cm2=0.0,
                max_profiles=10,
                name="Smoke Printable SVG Plate",
            )
        )

        if plate.get("profileCount") != 2:
            raise RuntimeError(f"Expected 2 SVG profiles, got {plate.get('profileCount')}.")
        if plate.get("extrudedProfileCount") != 1:
            raise RuntimeError(f"Expected largest selection to extrude 1 profile, got {plate.get('extrudedProfileCount')}.")

        export = decode(
            fusion.fusion_export_printable_stl(
                output_path=str(stl_path),
                body_index=0,
                overwrite=True,
                allow_non_printable=False,
                min_volume_cm3=0.001,
            )
        )

        if not export.get("exported"):
            raise RuntimeError("Fusion did not report a successful STL export.")
        if not stl_path.exists() or stl_path.stat().st_size <= 0:
            raise RuntimeError(f"STL was not written or is empty: {stl_path}")

        report = export.get("printabilityReport", {})
        if not isinstance(report, dict) or report.get("overallStatus") != "basic_checks_pass":
            raise RuntimeError(f"Unexpected printability status: {report}")

        return {
            "ok": True,
            "svgPath": str(svg_path),
            "stlPath": str(stl_path),
            "stlSizeBytes": stl_path.stat().st_size,
            "profileCount": plate.get("profileCount"),
            "extrudedProfileCount": plate.get("extrudedProfileCount"),
            "selectedProfileIndices": plate.get("selectedProfileIndices"),
            "printabilityStatus": report.get("overallStatus"),
        }
    finally:
        if created_document:
            index = active_document_index()
            if index is not None:
                try:
                    decode(fusion.fusion_close_document(document_index=index, save_changes=False))
                except Exception as exc:
                    print(f"warning: failed to close smoke document: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run a real Fusion smoke test for SVG -> printable plate -> checked STL export."
    )
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "scratch" / "fusion-smoke"),
        help="Directory for smoke SVG/STL artifacts. Defaults to scratch/fusion-smoke.",
    )
    args = parser.parse_args()

    summary = run_smoke(Path(args.output_dir).expanduser().resolve())
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
