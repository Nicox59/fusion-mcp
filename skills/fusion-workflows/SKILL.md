---
name: fusion-workflows
description: Use the local Fusion MCP tools when the user wants to inspect or automate Autodesk Fusion 360.
---

# Fusion Workflows

Use this skill when the user asks to inspect, edit, parameterize, or export something from Autodesk Fusion 360.

## Preconditions

- The Fusion add-in at `fusion_addin/FusionCodexBridge` must be running inside Fusion 360.
- If the bridge is not reachable, use `fusion_ping` or `fusion_status` first and tell the user to start the add-in.

## Tool selection

- Use `fusion_status` to orient yourself before making changes.
- Use `fusion_list_documents` when the active file is unclear.
- Use `fusion_active_design_summary` and `fusion_list_user_parameters` for inspection.
- Use `fusion_upsert_user_parameter` for simple parametric edits.
- Use `fusion_export_step` for handoff/export workflows.
- Use `fusion_run_script` only when the dedicated tools are not enough.

## Script guidance

- Keep scripts focused and short.
- The Fusion script environment includes `adsk`, `app`, `ui`, `design`, and `root`.
- Return structured data by assigning it to `result`.
- Prefer reading the current model state before making edits.
