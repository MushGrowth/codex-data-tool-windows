$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
if (-not $IsWindows -and $PSVersionTable.PSEdition -eq "Core") {
    throw "Codex Data Tool can only be built on Windows."
}
python -m PyInstaller --clean --noconfirm CodexDataTool.spec
Get-FileHash -LiteralPath "$Root\dist\CodexDataTool.exe" -Algorithm SHA256
