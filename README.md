# Fusion MCP for Codex

This project contains a local Codex plugin and a Fusion 360 add-in so Codex can inspect and automate Autodesk Fusion 360 through MCP.

## Architecture

- `server/main.py`: local MCP server started by Codex over `stdio`
- `fusion_addin/FusionCodexBridge/`: Fusion 360 add-in that exposes a local HTTP bridge on `127.0.0.1:19851`
- `.mcp.json`: tells Codex how to launch the local MCP server

The MCP server talks to the Fusion add-in over HTTP. The add-in marshals all Fusion API work back to Fusion's main thread by using a custom event.

## What the MCP exposes

- `fusion_ping`
- `fusion_status`
- `fusion_list_documents`
- `fusion_active_design_summary`
- `fusion_list_user_parameters`
- `fusion_upsert_user_parameter`
- `fusion_export_step`
- `fusion_run_script`

## Prerequisites

- Windows with Python available as `python`
- Autodesk Fusion 360
- Python packages:

```powershell
pip install -r requirements.txt
```

## Start the Fusion add-in

1. Open Fusion 360.
2. Open **Utilities > Add-Ins > Scripts and Add-Ins**.
3. Add or copy the folder `fusion_addin/FusionCodexBridge/` into Fusion's Add-Ins directory.
   Windows default: `%APPDATA%\Autodesk\Autodesk Fusion\API\AddIns\`
4. Run `FusionCodexBridge`.
5. The bridge listens on `http://127.0.0.1:19851`.

## Install this plugin in Codex

This repository already contains the plugin source. If you want to install it through Codex's local plugin flow, place the folder `fusion-mcp` under your Codex plugins directory and add it to a marketplace, or use the same files as the source for your existing local marketplace setup.

## Notes

- `fusion_run_script` executes Python inside Fusion with full API access. Use only trusted code.
- The script tool returns the value assigned to `result`.
- If the bridge is not running, start with `fusion_ping` or `fusion_status` after launching the add-in.
