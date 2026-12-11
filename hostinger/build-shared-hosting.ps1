# Builds the frontend as static files for Hostinger shared hosting.
# The backend runs on Render; this frontend calls it.
#
# Run from the project folder in PowerShell:
#   powershell -ExecutionPolicy Bypass -File hostinger\build-shared-hosting.ps1 `
#     -BackendApiUrl "https://YOUR-BACKEND.onrender.com/api/v1" `
#     -GoogleBrowserKey "YOUR_BROWSER_MAPS_KEY"
#
# Output: hostinger\shared-hosting-upload\  (upload its CONTENTS to Hostinger)

param(
  [Parameter(Mandatory = $true)][string]$BackendApiUrl,
  [Parameter(Mandatory = $true)][string]$GoogleBrowserKey
)

$ErrorActionPreference = 'Stop'
$root    = Split-Path -Parent $PSScriptRoot
$front   = Join-Path $root 'frontend'
$outDir  = Join-Path $PSScriptRoot 'shared-hosting-upload'
$utf8    = New-Object System.Text.UTF8Encoding($false)

if ($BackendApiUrl -notmatch '^https://[^/\s]+/api/v1$') {
  throw "BackendApiUrl must look like https://YOUR-BACKEND.onrender.com/api/v1 (got '$BackendApiUrl')"
}
if ([string]::IsNullOrWhiteSpace($GoogleBrowserKey)) {
  throw 'GoogleBrowserKey is empty.'
}

# Build-time values. Vite reads frontend/.env.production. This file is public
# (the browser key is visible in any web page) and is git-ignored.
$envText = "VITE_API_BASE_URL=$BackendApiUrl`nVITE_GOOGLE_MAPS_API_KEY=$GoogleBrowserKey`n"
[System.IO.File]::WriteAllText((Join-Path $front '.env.production'), $envText, $utf8)
Write-Host "Wrote frontend/.env.production (API = $BackendApiUrl)"

Push-Location $front
try {
  if (-not (Test-Path 'node_modules')) {
    Write-Host 'Installing packages (npm ci)...'
    npm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed' }
  }
  Write-Host 'Building...'
  npm run build
  if ($LASTEXITCODE -ne 0) { throw 'npm run build failed' }
} finally {
  Pop-Location
}

# Fresh output folder. It only ever holds generated files, so replacing it is safe.
if (Test-Path $outDir) { Remove-Item -Recurse -Force $outDir }
New-Item -ItemType Directory -Path $outDir | Out-Null
Copy-Item -Path (Join-Path $front 'dist\*') -Destination $outDir -Recurse

# Page routing for Apache / LiteSpeed (Hostinger). Without this, refreshing
# /locations or /admin returns 404. Written without a BOM.
$htaccess = @'
RewriteEngine On
RewriteBase /

# Serve real files and folders as they are.
RewriteCond %{REQUEST_FILENAME} -f [OR]
RewriteCond %{REQUEST_FILENAME} -d
RewriteRule ^ - [L]

# Everything else goes to the app, which handles its own pages.
RewriteRule ^ index.html [L]
'@
[System.IO.File]::WriteAllText((Join-Path $outDir '.htaccess'), $htaccess, $utf8)

Write-Host ''
Write-Host "Done. Upload the CONTENTS of: $outDir"
Write-Host '  (including the hidden .htaccess file) to the service.vendolite.net document root.'
Write-Host ''
Write-Host 'Google browser key must be restricted to: https://service.vendolite.net/*'
Write-Host 'Render backend CORS_ORIGINS must be: https://service.vendolite.net'
