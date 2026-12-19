$ErrorActionPreference = "Stop"

Write-Host "Building Sylvan standalone Windows package..."
.\.venv\Scripts\python.exe -m PyInstaller `
  --noconfirm `
  --clean `
  --onedir `
  --windowed `
  --name Sylvan `
  --paths src `
  --collect-all google.genai `
  --collect-all qasync `
  --collect-all uiautomation `
  --collect-all comtypes `
  --collect-all pycaw `
  --collect-all sounddevice `
  --collect-all winocr `
  src/sylvan/main.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$outDir = "dist\Sylvan"
if (Test-Path ".env") {
    Copy-Item ".env" "$outDir\.env" -Force
}

@"
Sylvan Desktop Copilot (Windows)
================================

1. Double-click Sylvan.exe to launch the floating orb.
2. Press Alt+Space (or click the orb) to start/stop listening.
3. Press Esc anytime to interrupt Sylvan while it is acting or speaking.
4. Press Ctrl+Alt+X for the emergency kill switch.

Adding Extra API Keys (to avoid rate limits):
Open the included .env file in Notepad and add comma-separated keys to GEMINI_API_KEYS:
  GEMINI_API_KEY=your_first_key
  GEMINI_API_KEYS=your_second_key,your_third_key
"@ | Set-Content -Path "$outDir\README_RUN.txt" -Encoding UTF8

$zipPath = "dist\Sylvan-v1.0.0-win64.zip"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
Compress-Archive -Path "$outDir\*" -DestinationPath $zipPath -CompressionLevel Optimal
Write-Host "Created $zipPath"
