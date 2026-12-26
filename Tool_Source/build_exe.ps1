$ErrorActionPreference = "Stop"

$ToolSource = Split-Path -Parent $MyInvocation.MyCommand.Path
$OutDir = Split-Path -Parent $ToolSource
$BuildWork = Join-Path $ToolSource "_pyinstaller_build"
$ResDir = Join-Path $ToolSource "resources"

if (Test-Path $BuildWork) {
    Remove-Item -Recurse -Force $BuildWork
}
New-Item -ItemType Directory -Force -Path $BuildWork | Out-Null

foreach ($fn in @("oo2core_9_win64.dll", "version.dll", "version.ini")) {
    $fp = Join-Path $ResDir $fn
    if (-not (Test-Path $fp)) {
        throw "Chýba pribalený súbor: $fp"
    }
}

Write-Host "[*] Zostavujem Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe ..." -ForegroundColor Cyan
python -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --console `
    --name "Avatar Frontiers of Pandora_TEXT_TOOL_Flego" `
    --distpath $OutDir `
    --workpath (Join-Path $BuildWork "work") `
    --specpath $BuildWork `
    --paths $ToolSource `
    --noupx `
    --version-file (Join-Path $ToolSource "version_info.txt") `
    --add-data "$ResDir\oo2core_9_win64.dll;resources" `
    --add-data "$ResDir\version.dll;resources" `
    --add-data "$ResDir\version.ini;resources" `
    --exclude-module tkinter `
    --exclude-module _tkinter `
    --exclude-module unittest `
    --exclude-module pydoc `
    --exclude-module matplotlib `
    --exclude-module PyQt6 `
    --exclude-module cv2 `
    --exclude-module PIL `
    --exclude-module scipy `
    --hidden-import fontTools.ttLib `
    --hidden-import fontTools.pens.boundsPen `
    --hidden-import fontTools.pens.recordingPen `
    --hidden-import fontTools.pens.transformPen `
    --hidden-import fontTools.pens.ttGlyphPen `
    --hidden-import numpy `
    (Join-Path $ToolSource "afop_text_tool_cli.py")

if ($LASTEXITCODE -ne 0) { throw "Build Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe zlyhal." }

Remove-Item -Recurse -Force $BuildWork -ErrorAction SilentlyContinue
$ExePath = Join-Path $OutDir "Avatar Frontiers of Pandora_TEXT_TOOL_Flego.exe"
Write-Host "[OK] Hotovo: $ExePath ($([math]::Round((Get-Item $ExePath).Length / 1MB, 2)) MB)" -ForegroundColor Green
