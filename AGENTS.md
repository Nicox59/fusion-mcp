If the user asks to install, register, or set up this Fusion MCP on Windows, run:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-fusion-mcp.ps1
```

What the installer does:

- Copies this repo into `~/plugins/fusion-mcp`
- Updates `~/.agents/plugins/marketplace.json` with a personal marketplace entry
- Installs Python requirements from `requirements.txt`
- Copies the Fusion add-in into `%APPDATA%\Autodesk\Autodesk Fusion\API\AddIns\FusionCodexBridge`

After the script finishes:

- Tell the user to restart Codex or reopen the plugin picker if needed
- Tell the user to open Fusion 360 and run the `FusionCodexBridge` add-in once
- If the user only wants the Codex-side install, pass `-SkipFusionAddIn`
