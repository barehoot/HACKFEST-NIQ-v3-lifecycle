<#
Builds dist\Talent360i-Setup.exe: the one-laptop pilot package for Windows.

Uses only what ships with Windows (PowerShell, the .NET Framework C# compiler) plus the portable
Python 3.12 NuGet package and the pinned requirements. The result needs no admin rights, no
Python install and no internet on the pilot laptop (the AI steps need the NIQ CIS gateway, i.e.
the NIQ network or VPN).

    powershell -ExecutionPolicy Bypass -File deploy\windows\build_windows.ps1 `
        -UnlockPassword "..." -DemoPassword "..." -SyntheticPassword "..."

New employees, departments and job profiles are created on the laptop from the admin account
(Admin -> Users, JD upload); the package ships no separate pilot department or account.

Writes:
  dist\Talent360i\            the app folder exactly as it is installed
  dist\Talent360i-Setup.exe   the single file to hand over
Secrets: the CIS key is copied from the project .env; the unlock password is stored only as a
PBKDF2 hash (licence_config.json); the login passwords go into the packaged .env as the app needs.
#>
param(
    [Parameter(Mandatory = $true)][string]$UnlockPassword,
    [Parameter(Mandatory = $true)][string]$DemoPassword,
    [Parameter(Mandatory = $true)][string]$SyntheticPassword,
    [int]$PeriodDays = 21,
    [string]$PythonVersion = "3.12.10",
    # Staging folder under dist\ (pick another name while a copy is running from dist\Talent360i).
    [string]$StageName = "Talent360i"
)
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Root = (Resolve-Path "$PSScriptRoot\..\..").Path
$Build = Join-Path $Root "build"
$DistRoot = Join-Path $Root "dist"
$Dist = Join-Path $DistRoot $StageName
$Csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

New-Item -ItemType Directory -Force $Build, $DistRoot | Out-Null
if (Test-Path $Dist) { Remove-Item -Recurse -Force $Dist }
New-Item -ItemType Directory -Force $Dist | Out-Null

# 1. Portable Python runtime with the pinned production requirements only -----------------------
Step "Python $PythonVersion runtime"
$nupkg = Join-Path $Build "python-$PythonVersion.zip"
if (-not (Test-Path $nupkg)) {
    Invoke-WebRequest -UseBasicParsing "https://www.nuget.org/api/v2/package/python/$PythonVersion" -OutFile $nupkg
}
$unz = Join-Path $Build "python-$PythonVersion"
if (-not (Test-Path "$unz\tools\python.exe")) { Expand-Archive $nupkg $unz -Force }
Copy-Item "$unz\tools" (Join-Path $Dist "runtime") -Recurse
$py = Join-Path $Dist "runtime\python.exe"
& $py -m pip install --no-warn-script-location --disable-pip-version-check -q -r (Join-Path $Root "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# 2. Application files (no secrets, logs, caches or test-only files) ---------------------------
Step "Application files"
$xd = @("__pycache__", ".pytest_cache", "logs", "chroma_store", ".DS_Store")
$xf = @(".env", "*.log", "*.pyc", ".DS_Store", "tests_phase11*.py")
foreach ($dir in @("agents", "app", "scripts", "data", "Talent360i_phase11C_fixed_remote_hybrid")) {
    robocopy (Join-Path $Root $dir) (Join-Path $Dist $dir) /E /NFL /NDL /NJH /NJS /NP /XD $xd /XF $xf | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy $dir failed" }
}
foreach ($file in @("start.py", "requirements.txt", "README.md", "SECURITY.md", ".env.example")) {
    Copy-Item (Join-Path $Root $file) $Dist
}
Copy-Item (Join-Path $Root "Talent360i_phase11C_fixed_remote_hybrid\.env.example") (Join-Path $Dist "Talent360i_phase11C_fixed_remote_hybrid\.env.example") -Force

# 3. Embedding model for resume matching (Chroma's all-MiniLM-L6-v2), so no download is needed ---
Step "Embedding model"
$model = Join-Path $env:USERPROFILE ".cache\chroma\onnx_models\all-MiniLM-L6-v2\onnx"
if (-not (Test-Path "$model\model.onnx")) { throw "Chroma's ONNX model isn't cached at $model. Run 'python start.py --setup' once first." }
New-Item -ItemType Directory -Force (Join-Path $Dist "models\all-MiniLM-L6-v2") | Out-Null
Copy-Item $model (Join-Path $Dist "models\all-MiniLM-L6-v2\onnx") -Recurse

# 4. Settings: CIS-only AI, pilot separation of duties, generated secrets ------------------------
Step "Settings (.env)"
function Read-EnvValue($path, $key) {
    foreach ($line in Get-Content $path) { if ($line -match "^\s*$key\s*=(.*)$") { return $matches[1].Trim() } }
    return ""
}
$srcEnv = Join-Path $Root ".env"
$cisKey = Read-EnvValue $srcEnv "CIS_API_KEY"
$cisEndpoint = Read-EnvValue $srcEnv "CIS_LLM_ENDPOINT"; if (-not $cisEndpoint) { $cisEndpoint = "https://llm-api-cis.azure-intlsd-np.nielsencsp.net/" }
$cisModel = Read-EnvValue $srcEnv "CIS_MODEL"; if (-not $cisModel) { $cisModel = "hack-fest-gpt-5.6-luna" }
$cisVersion = Read-EnvValue $srcEnv "CIS_API_VERSION"; if (-not $cisVersion) { $cisVersion = "2025-03-01-preview" }
if (-not $cisKey) { Write-Warning "CIS_API_KEY is empty in .env: the AI steps will show 'unavailable' and fall back to rules." }
$token = & $py -c "import secrets; print(secrets.token_urlsafe(32))"
$session = & $py -c "import secrets; print(secrets.token_urlsafe(48))"
$utf8 = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $Dist ".env"), @"
# Talent 360i one-laptop pilot (generated by deploy\windows\build_windows.ps1)
LLM_PROVIDER=cis
TALENT360_ENV=production
CIS_LLM_ENDPOINT=$cisEndpoint
CIS_API_KEY=$cisKey
CIS_MODEL=$cisModel
CIS_API_VERSION=$cisVersion
TALENT360_BACKEND_TOKEN=$token
# Plain http on 127.0.0.1 only; cookies stay non-Secure so the browser keeps the session.
TALENT360_DEBUG=true
TALENT360_DEMO_PASSWORD=$DemoPassword
TALENT360_SYNTHETIC_PASSWORD=$SyntheticPassword
LLM_TIMEOUT_SECONDS=60
"@, $utf8)
[IO.File]::WriteAllText((Join-Path $Dist "Talent360i_phase11C_fixed_remote_hybrid\.env"), @"
TALENT360_API_MODE=remote
TALENT360_BACKEND_URL=http://127.0.0.1:8000
TALENT360_BACKEND_TOKEN=$token
TALENT360_API_TIMEOUT=120
TALENT360_DEBUG=true
TALENT360_SESSION_SECRET=$session
TALENT360_ALLOW_MOCK_AUTH=false
# Pilot separation of duties: self-approvals allowed but flagged (self-scoring is always blocked).
TALENT360_SOD=pilot
"@, $utf8)

# 5. Pilot licence: 21 days from first launch, renewable with the unlock password ---------------
Step "Pilot licence ($PeriodDays days from first launch)"
$env:T360_UNLOCK = $UnlockPassword
& $py -c "import json, os, sys; sys.path.insert(0, r'$Dist\Talent360i_phase11C_fixed_remote_hybrid'); from services import licence; open(r'$Dist\licence_config.json', 'w', encoding='utf-8').write(json.dumps(licence.make_config(os.environ['T360_UNLOCK'], period_days=$PeriodDays), indent=1))"
Remove-Item Env:\T360_UNLOCK
if (-not (Test-Path (Join-Path $Dist "licence_config.json"))) { throw "licence config was not written" }

# 6. Reference data, vector store, demo accounts and the capability framework ------------------
Step "Database (reference data, Chroma index, demo data, capability framework)"
Push-Location $Dist
try {
    $env:PYTHONUTF8 = "1"
    & $py start.py --setup
    if ($LASTEXITCODE -ne 0) { throw "start.py --setup failed" }
} finally { Pop-Location; Remove-Item Env:\PYTHONUTF8 -ErrorAction SilentlyContinue }
# The licence clock must start on the pilot laptop, not here: drop any state the setup run created.
& $py -c "import sqlite3; c = sqlite3.connect(r'$Dist\db\talent360i.sqlite'); c.execute('DROP TABLE IF EXISTS licence_state'); c.commit()"
Get-ChildItem $Dist -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
if (Test-Path (Join-Path $Dist "logs")) { Remove-Item -Recurse -Force (Join-Path $Dist "logs") }
Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $Dist "db\*.sqlite-wal"), (Join-Path $Dist "db\*.sqlite-shm")

# 7. Icon, launcher and setup exes ------------------------------------------------------------
Step "Launcher and setup programs"
Add-Type -AssemblyName System.Drawing
$icon = Join-Path $Build "talent360i.ico"
$bmp = New-Object System.Drawing.Bitmap 64, 64
$g = [System.Drawing.Graphics]::FromImage($bmp)
$g.SmoothingMode = "AntiAlias"; $g.TextRenderingHint = "AntiAliasGridFit"
$brush = New-Object System.Drawing.Drawing2D.LinearGradientBrush((New-Object System.Drawing.Rectangle 0, 0, 64, 64),
    [System.Drawing.Color]::FromArgb(44, 106, 233), [System.Drawing.Color]::FromArgb(117, 86, 215), 45)
$g.FillEllipse($brush, 2, 2, 60, 60)
$font = New-Object System.Drawing.Font "Segoe UI", 30, ([System.Drawing.FontStyle]::Bold), ([System.Drawing.GraphicsUnit]::Pixel)
$fmt = New-Object System.Drawing.StringFormat; $fmt.Alignment = "Center"; $fmt.LineAlignment = "Center"
$g.DrawString("T", $font, [System.Drawing.Brushes]::White, (New-Object System.Drawing.RectangleF 0, 2, 64, 62), $fmt)
$g.Dispose()
$fs = [IO.File]::Create($icon)
[System.Drawing.Icon]::FromHandle($bmp.GetHicon()).Save($fs)
$fs.Close()

$refs = "/r:System.dll", "/r:System.Drawing.dll", "/r:System.Windows.Forms.dll"
& $Csc /nologo /target:winexe /optimize+ "/win32icon:$icon" "/out:$Dist\Talent360i.exe" @refs "$PSScriptRoot\Launcher.cs"
if ($LASTEXITCODE -ne 0) { throw "launcher compile failed" }
$stub = Join-Path $Build "setup-stub.exe"
& $Csc /nologo /target:winexe /optimize+ "/win32icon:$icon" "/out:$stub" @refs "/r:System.IO.Compression.dll" "$PSScriptRoot\Setup.cs"
if ($LASTEXITCODE -ne 0) { throw "setup compile failed" }

# 8. Payload zip appended to the setup stub ---------------------------------------------------
Step "Packing (this takes a few minutes)"
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = Join-Path $Build "payload.zip"
if (Test-Path $zip) { Remove-Item $zip }
[IO.Compression.ZipFile]::CreateFromDirectory($Dist, $zip, [IO.Compression.CompressionLevel]::Optimal, $false)
$setup = Join-Path $DistRoot "Talent360i-Setup.exe"
$out = [IO.File]::Create($setup)
foreach ($part in @($stub, $zip)) { $in = [IO.File]::OpenRead($part); $in.CopyTo($out); $in.Close() }
$len = (Get-Item $zip).Length
$out.Write([BitConverter]::GetBytes([long]$len), 0, 8)
$magic = [Text.Encoding]::ASCII.GetBytes("T360IPKG")
$out.Write($magic, 0, 8)
$out.Close()
Step ("Done: {0} ({1:N0} MB)" -f $setup, ((Get-Item $setup).Length / 1MB))
