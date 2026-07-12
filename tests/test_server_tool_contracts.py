from __future__ import annotations

import json
import unittest
from unittest.mock import patch

import server.main as server_main


def decoded_tool_response(raw: str) -> dict[str, object]:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise AssertionError("Expected tool response to decode to a JSON object.")
    return data


class ToolContractTests(unittest.TestCase):
    def test_import_svg_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_import_svg(
                        input_path=r"C:\tmp\logo.svg",
                        name="Logo sketch",
                        plane_name="xz",
                        construction_plane_index=2,
                        x_cm=1.25,
                        y_cm=-0.5,
                        scale=0.75,
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/imports/svg",
            {
                "input_path": r"C:\tmp\logo.svg",
                "name": "Logo sketch",
                "plane_name": "xz",
                "construction_plane_index": 2,
                "x_cm": 1.25,
                "y_cm": -0.5,
                "scale": 0.75,
            },
        )

    def test_list_sketch_profiles_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_list_sketch_profiles(
                        sketch_index=4,
                        max_items=25,
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/sketches/profiles",
            {
                "sketch_index": 4,
                "max_items": 25,
            },
        )

    def test_reload_bridge_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(server_main.fusion_reload_bridge(delay_seconds=1.25)),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/bridge/reload",
            {"delay_seconds": 1.25},
        )

    def test_printability_report_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_printability_report(
                        min_volume_cm3=0.05,
                        include_hidden=True,
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/printability/report",
            {
                "min_volume_cm3": 0.05,
                "include_hidden": True,
            },
        )

    def test_create_printable_svg_plate_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_create_printable_svg_plate(
                        input_path=r"C:\tmp\logo.svg",
                        plate_width_cm=10.0,
                        plate_depth_cm=5.0,
                        plate_thickness_cm=0.25,
                        feature_height_cm=0.08,
                        mode="raised_new_body",
                        svg_scale=0.5,
                        svg_x_cm=1.0,
                        svg_y_cm=-1.0,
                        profile_indices=[0, 2],
                        profile_selection="largest",
                        min_profile_area_cm2=0.02,
                        max_profiles=20,
                        name="Logo plaque",
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/helpers/printable-svg-plate",
            {
                "input_path": r"C:\tmp\logo.svg",
                "plate_width_cm": 10.0,
                "plate_depth_cm": 5.0,
                "plate_thickness_cm": 0.25,
                "feature_height_cm": 0.08,
                "mode": "raised_new_body",
                "svg_scale": 0.5,
                "svg_x_cm": 1.0,
                "svg_y_cm": -1.0,
                "profile_indices": [0, 2],
                "profile_selection": "largest",
                "min_profile_area_cm2": 0.02,
                "max_profiles": 20,
                "name": "Logo plaque",
            },
        )

    def test_export_printable_stl_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_export_printable_stl(
                        output_path=r"C:\tmp\part.stl",
                        body_index=2,
                        overwrite=True,
                        allow_non_printable=False,
                        min_volume_cm3=0.05,
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/exports/printable-stl",
            {
                "output_path": r"C:\tmp\part.stl",
                "body_index": 2,
                "overwrite": True,
                "allow_non_printable": False,
                "min_volume_cm3": 0.05,
            },
        )

    def test_mesh_appearance_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_set_mesh_body_appearance(
                        appearance_name="Plastic - Black",
                        mesh_index=3,
                    )
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/meshes/appearance",
            {"mesh_index": 3, "appearance_name": "Plastic - Black"},
        )

    def test_viewport_visual_style_posts_expected_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(
                    server_main.fusion_set_viewport_visual_style("shaded_with_visible_edges")
                ),
                {"ok": True},
            )

        request.assert_called_once_with(
            "POST",
            "/viewport/visual-style",
            {"style": "shaded_with_visible_edges"},
        )

    def test_toggle_mesh_face_groups_posts_empty_payload(self) -> None:
        with patch.object(server_main.client, "request", return_value={"ok": True}) as request:
            self.assertEqual(
                decoded_tool_response(server_main.fusion_toggle_mesh_face_groups()),
                {"ok": True},
            )

        request.assert_called_once_with("POST", "/viewport/mesh-face-groups/toggle", {})


if __name__ == "__main__":
    unittest.main()
