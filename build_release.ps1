param(
    [string]$Version = "1.0.1",
    [string]$ProxyUrl = $env:SYLVAN_PROXY_URL,
    [string]$ProxyToken = $env:SYLVAN_PROXY_TOKEN,
    # Only for a build you keep on your own PC: copies your local .env (real Gemini keys) into the package.
    [switch]$IncludeLocalEnv
)

$ErrorActionPreference = "Stop"

# Fail before the slow PyInstaller step if the package would ship without auth or with raw keys.
if (-not ($ProxyUrl -and $ProxyToken) -and -not $IncludeLocalEnv) {
    throw ("Refusing to build: set -ProxyUrl and -ProxyToken (keyless proxy mode) for a shareable release. " +
           "Use -IncludeLocalEnv only for a private build; it bundles your real Gemini API keys.")
}

Write-Host "Building Sylvan standalone Windows package (v$Version)..."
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
if ($ProxyUrl -and $ProxyToken) {
    @(
        "# Sylvan Keyless Proxy Mode (Gemini keys stay on your Cloudflare Worker)",
        "SYLVAN_PROXY_URL=$ProxyUrl",
        "SYLVAN_PROXY_TOKEN=$ProxyToken",
        "SYLVAN_MODEL=gemini-4-live",
        "SYLVAN_TOAST_TIMEOUT_SECONDS=30",
        "SYLVAN_WATCH_INTERVAL_SECONDS=3.0"
    ) | Set-Content -Path "$outDir\.env" -Encoding UTF8
    Write-Host "Wrote keyless proxy .env to $outDir\.env"
    Write-Warning ("Anyone holding this zip can use your Worker with this token. Give each person their own " +
                   "token (SYLVAN_ACCESS_TOKENS on the Worker is a comma-separated list) so you can revoke one.")
} elseif ($IncludeLocalEnv -and (Test-Path ".env")) {
    Copy-Item ".env" "$outDir\.env" -Force
    Write-Warning "PRIVATE BUILD: $outDir\.env contains your real Gemini API keys. Do not share this zip."
}

@"
Sylvan Desktop Copilot (Windows)
================================

1. Double-click Sylvan.exe to launch the floating orb.
2. Press Ctrl+Space to activate Sylvan and focus the chatbox (or click the orb).
   Change it with SYLVAN_ACTIVATE_HOTKEY in .env (e.g. <ctrl>+<alt>+<space>).
3. Press Esc anytime to interrupt Sylvan while it is acting or speaking.
4. Press Ctrl+Alt+X for the emergency kill switch.
"@ | Set-Content -Path "$outDir\README_RUN.txt" -Encoding UTF8

$zipPath = "dist\Sylvan-v$Version-win64.zip"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
Compress-Archive -Path "$outDir\*" -DestinationPath $zipPath -CompressionLevel Optimal
Write-Host "Created $zipPath"
