<#
.SYNOPSIS
  Turn a copy of the AWS server's karnex.env into a LOCAL .env (own PostgreSQL on this PC),
  create the database, run the migrations and create the first Admin / CEO login.

.USAGE
  Right-click > Run with PowerShell, or from PowerShell:
    powershell -ExecutionPolicy Bypass -File F:\AI-Interview-Model-B-V2\scripts\setup_local.ps1

  It asks for the PostgreSQL "postgres" password you chose when installing PostgreSQL.
  Nothing in .env is printed. .env is BUILT FROM SCRATCH for this PC (only the OpenAI keys are
  carried over); the old file is kept as .env.before-local-<time> — it still holds the server's
  secrets, keep it private and delete it when no longer needed.
#>
param(
    [string]$Username = "",
    [string]$Email = "",
    [string]$FullName = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$EnvFile = Join-Path $Root ".env"
$Backend = Join-Path $Root "backend"
$FrontendDir = Join-Path (Split-Path -Parent $Root) "AI-Interview-Model-F-V2\frontend"

function Step($msg) { Write-Host ""; Write-Host "==> $msg" -ForegroundColor Cyan }
function Ok($msg)   { Write-Host "    OK  $msg" -ForegroundColor Green }
function Warn($msg) { Write-Host "    !!  $msg" -ForegroundColor Yellow }
function Fail($msg) {
    Write-Host "    XX  $msg" -ForegroundColor Red
    Read-Host "Press Enter to close this window" | Out-Null
    exit 1
}

# ---------------------------------------------------------------- 1. files
Step "Checking folders"
if (-not (Test-Path $EnvFile)) {
    $txt = Join-Path $Root ".env.txt"
    if (Test-Path $txt) { Rename-Item $txt ".env"; Ok "renamed .env.txt to .env" }
    else { Fail ".env not found at $EnvFile" }
}
if (-not (Test-Path $FrontendDir)) { Fail "Frontend folder not found: $FrontendDir" }
Ok "backend: $Backend"
Ok "frontend: $FrontendDir"

# ---------------------------------------------------------------- 2. PostgreSQL
Step "Looking for PostgreSQL on this PC"
$psql = Get-Command psql -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source
if (-not $psql) {
    $cand = Get-ChildItem "C:\Program Files\PostgreSQL\*\bin\psql.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | Select-Object -First 1
    if ($cand) { $psql = $cand.FullName }
}
if (-not $psql) {
    Warn "PostgreSQL is not installed."
    Write-Host "    Install it from https://www.postgresql.org/download/windows/ (version 16 or 17)."
    Write-Host "    During setup, remember the password you set for the user 'postgres'."
    Write-Host "    Then run this script again."
    exit 1
}
Ok "psql: $psql"
$svc = Get-Service -Name "postgresql*" -ErrorAction SilentlyContinue | Select-Object -First 1
if ($svc -and $svc.Status -ne "Running") { Start-Service $svc.Name; Ok "started service $($svc.Name)" }

$DbName = "karnex_local"   # a fresh database; an old local 'karnex' from earlier work is left alone
$DbUser = "postgres"
$DbHost = "127.0.0.1"
$DbPort = "5432"
$secure = Read-Host "Password of the PostgreSQL user 'postgres'" -AsSecureString
$DbPassword = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
if (-not $DbPassword) { Fail "A password is needed." }

$env:PGPASSWORD = $DbPassword
try {
    $exists = & $psql -h $DbHost -p $DbPort -U $DbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='$DbName'" 2>&1
    if ($LASTEXITCODE -ne 0) { Fail "Could not sign in to PostgreSQL: $exists" }
    if ("$exists".Trim() -ne "1") {
        & $psql -h $DbHost -p $DbPort -U $DbUser -d postgres -c "CREATE DATABASE $DbName" | Out-Null
        Ok "database '$DbName' created"
    } else { Ok "database '$DbName' already exists" }
} finally { Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue }

# ---------------------------------------------------------------- 3. .env (built from scratch)
Step "Building a fresh .env for this PC"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$old = Join-Path $Root ".env.before-local-$stamp"
Copy-Item $EnvFile $old
Ok "old .env kept as $(Split-Path -Leaf $old)  (holds the server's secrets - keep it private)"

# Carry over ONLY the OpenAI keys from the old file (AI features). Everything else is local.
$carry = New-Object System.Collections.Generic.List[string]
foreach ($line in (Get-Content $EnvFile -Encoding UTF8)) {
    $t = $line.Trim()
    if ($t -match '^(OPENAI_[A-Z_]*API_KEY[A-Z_]*|OPENAI_BASE_URL)\s*=\s*(.*)$') {
        $k = $Matches[1]; $v = $Matches[2].Trim()
        if ($v.Length -ge 2 -and $v[0] -eq $v[-1] -and ($v[0] -eq "'" -or $v[0] -eq '"')) { $v = $v.Substring(1, $v.Length - 2) }
        if ($v) { $carry.Add("$k=$v") }
    }
}
if ($carry.Count -eq 0) { Warn "no OPENAI_*_API_KEY found in the old .env - AI features will be off until you add OPENAI_API_KEY" }
else { Ok "$($carry.Count) OpenAI key line(s) carried over" }

function RandomSecret($bytes) {
    $b = New-Object byte[] $bytes
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    return ([Convert]::ToBase64String($b) -replace '[^A-Za-z0-9]', '').Substring(0, [Math]::Min(48, $bytes))
}
$authSecret = RandomSecret 48
$reportCode = RandomSecret 24
$pw = "'" + $DbPassword.Replace("'", "''") + "'"

$out = @(
    "# Karnex Orbit - LOCAL development .env (built by scripts/setup_local.ps1 on $stamp)",
    "# This PC only. Production settings live on the server in /etc/karnex/karnex.env.",
    "KARNEX_ENV=development",
    "PORT=2020",
    "UVICORN_WORKERS=1",
    "",
    "# --- Database: local PostgreSQL on this PC ---",
    "DB_HOST=$DbHost",
    "DB_PORT=$DbPort",
    "DB_NAME=$DbName",
    "DB_USER=$DbUser",
    "DB_PASSWORD=$pw",
    "",
    "# --- Frontend + links ---",
    "FRONTEND_DIR=$FrontendDir",
    "PUBLIC_BASE_URL=https://127.0.0.1:2020",
    "# blank = the server allows localhost + any LAN IPv4 origin by itself",
    "CORS_ALLOW_ORIGINS=",
    "",
    "# --- Secrets (generated for this PC; never the server's) ---",
    "AUTH_SECRET=$authSecret",
    "REPORT_CODE=$reportCode",
    "ALLOW_PUBLIC_HR_REGISTRATION=false",
    "AUTH_TOKEN_TTL_MIN=480",
    "",
    "# --- OpenAI (carried over from the old .env) ---"
) + $carry + @(
    "",
    "# --- Files: recordings and uploads stay on this PC ---",
    "MEDIA_STORAGE_BACKEND=local",
    "",
    "# --- No email and no background interview work from this PC ---",
    "SMTP_ENABLED=false",
    "EMAIL_NOTIFICATIONS_ENABLED=false",
    "EMAIL_OUTBOX_WORKER=false",
    "INTERVIEW_RECOVERY_WORKER=false",
    "RATE_LIMIT_ENABLED=false",
    ""
)
[IO.File]::WriteAllLines($EnvFile, $out, (New-Object Text.UTF8Encoding $false))
Ok ".env built: $DbHost`:$DbPort/$DbName, frontend $FrontendDir"

# ---------------------------------------------------------------- 4. migrations
Step "Creating the tables (alembic upgrade head)"
Push-Location $Backend
try {
    python -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { Fail "Migrations failed — see the lines above." }
    Ok "database is at the latest migration"

    # ------------------------------------------------------------ 5. first login
    Step "First Admin / CEO login"
    $u = $Username; if (-not $u) { $u = Read-Host "Username for your local login (e.g. karan)" }
    $e = $Email;    if (-not $e) { $e = Read-Host "Email (e.g. karan.singh@karnex.in)" }
    $n = $FullName; if (-not $n) { $n = Read-Host "Full name" }
    Write-Host "    Login: $u ($e) $n"
    python scripts/bootstrap_local_admin.py --username $u --email $e --name $n
    if ($LASTEXITCODE -ne 0) { Warn "Login not created — run it again later: python scripts\bootstrap_local_admin.py ..." }
} finally { Pop-Location }

Step "Done"
Write-Host "    Now run start_app.bat and sign in at https://127.0.0.1:2020 with username '$u'"
Write-Host ""
Read-Host "Press Enter to close this window"
