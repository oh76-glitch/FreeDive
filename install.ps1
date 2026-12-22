$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "Setting up FreeDive in $root ..." -ForegroundColor Cyan

if (Get-Command uv -ErrorAction SilentlyContinue) {
    uv venv (Join-Path $root ".venv") --python 3.13
    uv pip install --python (Join-Path $root ".venv\Scripts\python.exe") -e $root
} else {
    python -m venv (Join-Path $root ".venv")
    & (Join-Path $root ".venv\Scripts\pip.exe") install -e $root
}

# Create Desktop & Start Menu shortcuts
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath("Desktop")
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$vbs = Join-Path $root "FreeDive.vbs"
$ico = Join-Path $root "freedive\freedive.ico"

foreach ($dir in @($desktop, $startMenu)) {
    $lnk = $ws.CreateShortcut((Join-Path $dir "FreeDive.lnk"))
    $lnk.TargetPath = "$env:SystemRoot\System32\wscript.exe"
    $lnk.Arguments = "`"$vbs`""
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$ico,0"
    $lnk.Description = "FreeDive — Local Voice & Vision Desktop Agent"
    $lnk.Save()
}

Write-Host "FreeDive installed! Launching..." -ForegroundColor Green
Start-Process wscript.exe -ArgumentList "`"$vbs`""
