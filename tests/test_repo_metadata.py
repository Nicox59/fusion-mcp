from __future__ import annotations

import ast
import json
import re
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def read_text(relative_path: str) -> str:
    return (REPO_ROOT / relative_path).read_text(encoding="utf-8")


def server_tool_names() -> set[str]:
    tree = ast.parse(read_text("server/main.py"))
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name.startswith("fusion_")
    }


def readme_tool_names() -> set[str]:
    readme = read_text("README.md")
    section = readme.split("## Herramientas que expone el MCP", 1)[1]
    section = section.split("Las tools de creacion", 1)[0]
    return set(re.findall(r"^- `(fusion_[^`]+)`", section, flags=re.MULTILINE))


def regex_value(relative_path: str, pattern: str) -> str:
    match = re.search(pattern, read_text(relative_path), flags=re.MULTILINE)
    if not match:
        raise AssertionError(f"Pattern not found in {relative_path}: {pattern}")
    return match.group(1)


class RepositoryMetadataTests(unittest.TestCase):
    def test_readme_tool_list_matches_server_tools(self) -> None:
        self.assertEqual(readme_tool_names(), server_tool_names())

    def test_roadmap_tool_count_matches_server_tools(self) -> None:
        roadmap_count = int(regex_value("ROADMAP.md", r"- \[x\] (\d+) tools MCP unicas"))
        self.assertEqual(roadmap_count, len(server_tool_names()))

    def test_versions_are_synchronized(self) -> None:
        plugin = json.loads(read_text(".codex-plugin/plugin.json"))
        manifest = json.loads(read_text("fusion_addin/FusionCodexBridge/FusionCodexBridge.manifest"))
        bridge_version = regex_value(
            "fusion_addin/FusionCodexBridge/FusionCodexBridge.py",
            r'^BRIDGE_VERSION = "([^"]+)"',
        )
        minimum_bridge_version = regex_value("server/main.py", r'^MINIMUM_BRIDGE_VERSION = "([^"]+)"')
        roadmap_version = regex_value("ROADMAP.md", r"Bridge fuente version `([^`]+)`")

        self.assertEqual(plugin["version"], manifest["version"])
        self.assertEqual(plugin["version"], bridge_version)
        self.assertEqual(plugin["version"], minimum_bridge_version)
        self.assertEqual(plugin["version"], roadmap_version)

    def test_protocol_versions_are_synchronized(self) -> None:
        bridge_protocol = int(
            regex_value(
                "fusion_addin/FusionCodexBridge/FusionCodexBridge.py",
                r"^BRIDGE_PROTOCOL_VERSION = (\d+)",
            )
        )
        expected_protocol = int(regex_value("server/main.py", r"^EXPECTED_BRIDGE_PROTOCOL_VERSION = (\d+)"))
        self.assertEqual(bridge_protocol, expected_protocol)


if __name__ == "__main__":
    unittest.main()
