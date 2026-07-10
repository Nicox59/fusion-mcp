[CmdletBinding()]
param(
    [string]$PluginName = "fusion-mcp",
    [string]$MarketplacePath = (Join-Path $HOME ".agents\plugins\marketplace.json"),
    [string]$PluginInstallRoot = (Join-Path $HOME "plugins"),
    [string]$FusionAddInsRoot = "",
    [switch]$SkipPython,
    [switch]$SkipFusionAddIn
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Ensure-Directory {
    param([Parameter(Mandatory = $true)][string]$Path)

    if (-not (Test-Path -LiteralPath $Path)) {
        New-Item -ItemType Directory -Path $Path -Force | Out-Null
    }
}

function Sync-Directory {
    param(
        [Parameter(Mandatory = $true)][string]$Source,
        [Parameter(Mandatory = $true)][string]$Destination,
        [string[]]$ExcludeDirs = @()
    )

    Ensure-Directory -Path $Destination

    $robocopyArgs = @(
        $Source,
        $Destination,
        "/E",
        "/R:1",
        "/W:1",
        "/NFL",
        "/NDL",
        "/NJH",
        "/NJS",
        "/NP",
        "/XF",
        "*.pyc"
    )

    if ($ExcludeDirs.Count -gt 0) {
        $robocopyArgs += "/XD"
        $robocopyArgs += $ExcludeDirs
    }

    & robocopy @robocopyArgs | Out-Null

    if ($LASTEXITCODE -ge 8) {
        throw "robocopy failed while copying '$Source' to '$Destination' (exit code $LASTEXITCODE)."
    }

    $global:LASTEXITCODE = 0
}

function New-MarketplaceObject {
    return [pscustomobject]@{
        name = "personal"
        interface = [pscustomobject]@{
            displayName = "Personal"
        }
        plugins = @()
    }
}

function Resolve-FusionAddInsRoot {
    param([string]$ConfiguredPath)

    if ($ConfiguredPath) {
        return $ConfiguredPath
    }

    $preferredPaths = @(
        (Join-Path $env:APPDATA "Autodesk\Autodesk Fusion 360\API\AddIns"),
        (Join-Path $env:APPDATA "Autodesk\Autodesk Fusion\API\AddIns")
    )

    foreach ($candidate in $preferredPaths) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }

    return $preferredPaths[0]
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$FusionAddInsRoot = Resolve-FusionAddInsRoot -ConfiguredPath $FusionAddInsRoot
$PluginTarget = Join-Path $PluginInstallRoot $PluginName
$AddInSource = Join-Path $RepoRoot "fusion_addin\FusionCodexBridge"
$AddInTarget = Join-Path $FusionAddInsRoot "FusionCodexBridge"
$RequirementsPath = Join-Path $RepoRoot "requirements.txt"

$requiredPaths = @(
    (Join-Path $RepoRoot ".codex-plugin\plugin.json"),
    (Join-Path $RepoRoot ".mcp.json"),
    (Join-Path $RepoRoot "server\main.py"),
    $AddInSource
)

foreach ($path in $requiredPaths) {
    if (-not (Test-Path -LiteralPath $path)) {
        throw "Required path not found: $path"
    }
}

Ensure-Directory -Path (Split-Path -Parent $MarketplacePath)
Ensure-Directory -Path $PluginInstallRoot

Sync-Directory -Source $RepoRoot -Destination $PluginTarget -ExcludeDirs @(".git", "__pycache__", ".venv", ".pytest_cache")

if (-not $SkipPython -and (Test-Path -LiteralPath $RequirementsPath)) {
    if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
        throw "Python is required but was not found in PATH."
    }

    & python -m pip install -r $RequirementsPath
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to install Python requirements."
    }
}

if (-not $SkipFusionAddIn) {
    Ensure-Directory -Path $FusionAddInsRoot
    Sync-Directory -Source $AddInSource -Destination $AddInTarget -ExcludeDirs @("__pycache__")
}

if (Test-Path -LiteralPath $MarketplacePath) {
    $marketplace = Get-Content -LiteralPath $MarketplacePath -Raw | ConvertFrom-Json
} else {
    $marketplace = New-MarketplaceObject
}

if (-not $marketplace.name) {
    $marketplace | Add-Member -NotePropertyName name -NotePropertyValue "personal"
}

if (-not $marketplace.interface) {
    $marketplace | Add-Member -NotePropertyName interface -NotePropertyValue ([pscustomobject]@{ displayName = "Personal" })
}

if (-not ($marketplace.PSObject.Properties.Name -contains "plugins")) {
    $marketplace | Add-Member -NotePropertyName plugins -NotePropertyValue @()
}

$plugins = @($marketplace.plugins)
$existingPlugin = $plugins | Where-Object { $_.name -eq $PluginName } | Select-Object -First 1

if (-not $existingPlugin) {
    $existingPlugin = [pscustomobject]@{
        name = $PluginName
        source = [pscustomobject]@{
            source = "local"
            path = "./plugins/$PluginName"
        }
        policy = [pscustomobject]@{
            installation = "AVAILABLE"
            authentication = "ON_INSTALL"
        }
        category = "Productivity"
    }

    $marketplace.plugins = $plugins + $existingPlugin
} else {
    $existingPlugin.name = $PluginName

    if (-not $existingPlugin.source) {
        $existingPlugin | Add-Member -NotePropertyName source -NotePropertyValue ([pscustomobject]@{})
    }
    $existingPlugin.source.source = "local"
    $existingPlugin.source.path = "./plugins/$PluginName"

    if (-not $existingPlugin.policy) {
        $existingPlugin | Add-Member -NotePropertyName policy -NotePropertyValue ([pscustomobject]@{})
    }
    $existingPlugin.policy.installation = "AVAILABLE"
    $existingPlugin.policy.authentication = "ON_INSTALL"
    $existingPlugin.category = "Productivity"
}

$marketplace | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $MarketplacePath -Encoding UTF8

Write-Host ""
Write-Host "Fusion MCP installed." -ForegroundColor Green
Write-Host "Plugin path: $PluginTarget"
Write-Host "Marketplace: $MarketplacePath"
if (-not $SkipFusionAddIn) {
    Write-Host "Fusion add-in: $AddInTarget"
}
Write-Host ""
Write-Host "Next steps:"
Write-Host "1. Restart Codex or reopen the plugin picker if Fusion MCP is not visible yet."
Write-Host "2. Open Fusion 360."
Write-Host "3. Run the 'FusionCodexBridge' add-in from Utilities > Add-Ins > Scripts and Add-Ins."
