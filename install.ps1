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

# Create Desktop & Start Menu shortcuts (direct python.exe, minimized console, green icon)
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath("Desktop")
$startMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
$pyExe = Join-Path $root ".venv\Scripts\python.exe"
$ico = Join-Path $root "freedive\freedive_green.ico"

foreach ($dir in @($desktop, $startMenu)) {
    $lnk = $ws.CreateShortcut((Join-Path $dir "FreeDive App.lnk"))
    $lnk.TargetPath = $pyExe
    $lnk.Arguments = "-m freedive"
    $lnk.WorkingDirectory = $root
    $lnk.IconLocation = "$ico,0"
    $lnk.Description = "FreeDive v1.0.0 — Skydive-Grade Local English AI Co-Pilot (8B + Gemini + Voice)"
    $lnk.WindowStyle = 7
    $lnk.Save()
}

Write-Host "FreeDive installed! Launching..." -ForegroundColor Green
Start-Process -FilePath $pyExe -ArgumentList "-m freedive" -WorkingDirectory $root -WindowStyle Minimized
