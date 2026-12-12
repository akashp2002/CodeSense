# Starts Neo4j, Redis, Qdrant, the Celery worker, the API, and the web app.
param(
    [int]$Port = 8001,
    [int]$FrontendPort = 5173,
    [switch]$SkipDocker,
    [switch]$SkipFrontend
)

$ErrorActionPreference = "Stop"
$BackendRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$FrontendRoot = Join-Path (Split-Path -Parent $BackendRoot) "Frontend"
Set-Location $BackendRoot

$Python = Join-Path $BackendRoot ".venv\Scripts\python.exe"
$Celery = Join-Path $BackendRoot ".venv\Scripts\celery.exe"
$EnvFile = Join-Path $BackendRoot ".env"

if (-not (Test-Path $Python)) {
    throw "Python virtual environment not found at $Python. Run 'uv sync' in $BackendRoot first."
}
if (-not (Test-Path $Celery)) {
    throw "Celery is not installed in the backend virtual environment. Run 'uv sync' in $BackendRoot first."
}
if (-not (Test-Path $EnvFile)) {
    throw "Missing $EnvFile. Copy .env.example to .env, then set GROQ_API_KEY and NEO4J_PASSWORD."
}

$env:PYTHONPATH = Join-Path $BackendRoot "src"
$env:PYTHONIOENCODING = "utf-8"
foreach ($line in (Get-Content $EnvFile)) {
    if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$' -and $line -notmatch '^\s*#') {
        $name = $Matches[1]
        $value = $Matches[2].Trim().Trim('"').Trim("'")
        if ($value -and $name -ne "PYTHONPATH") { Set-Item -Path "Env:$name" -Value $value }
    }
}
if (-not $env:GROQ_API_KEY -or $env:GROQ_API_KEY -like "your_*") {
    throw "GROQ_API_KEY is missing from .env or still uses the .env.example placeholder."
}
if (-not $env:NEO4J_PASSWORD) {
    throw "NEO4J_PASSWORD is missing from .env. Choose one before the first start, or enter the one your existing Neo4j volume uses."
}
if (-not $env:JWT_SECRET_KEY) {
    Write-Host "Generating JWT_SECRET_KEY in .env..."
    $env:JWT_SECRET_KEY = & $Python -c "import secrets; print(secrets.token_urlsafe(48))"
    # The last assignment wins, so an empty JWT_SECRET_KEY= line above it is harmless.
    [IO.File]::AppendAllText($EnvFile, "`nJWT_SECRET_KEY=$($env:JWT_SECRET_KEY)`n")
}
# The API accepts browser requests only from this origin.
if (-not $SkipFrontend -and -not $env:FRONTEND_URL) {
    $env:FRONTEND_URL = "http://localhost:$FrontendPort"
}

function Test-ListeningPort([int]$CheckPort) {
    return $null -ne (Get-NetTCPConnection -State Listen -LocalPort $CheckPort -ErrorAction SilentlyContinue)
}

if (Test-ListeningPort $Port) {
    throw "Port $Port is already in use. Stop the existing API process or choose -Port another port."
}
if (-not $SkipFrontend -and (Test-ListeningPort $FrontendPort)) {
    throw "Port $FrontendPort is already in use. Stop the existing web app or choose -FrontendPort another port."
}

if (-not $SkipDocker) {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw "Docker is required. Use -SkipDocker only if Neo4j, Redis, and Qdrant are already running."
    }
    Write-Host "Starting Neo4j, Redis, and Qdrant..."
    # Docker reports progress on stderr, which must not stop this script.
    $ErrorActionPreference = "Continue"
    & docker compose up -d neo4j redis qdrant
    $dockerExitCode = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
    if ($dockerExitCode -ne 0) { throw "Neo4j, Redis, or Qdrant failed to start." }
    if (-not $env:QDRANT_URL) { $env:QDRANT_URL = "http://127.0.0.1:6333" }
}

$started = @()

function Start-Logged([string]$Name, [string]$FilePath, [string[]]$Arguments, [string]$WorkingDirectory) {
    $process = Start-Process -FilePath $FilePath -ArgumentList $Arguments `
        -WorkingDirectory $WorkingDirectory -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $BackendRoot "$Name.log") `
        -RedirectStandardError (Join-Path $BackendRoot "$Name-error.log")
    $null = $process.Handle  # keeps HasExited reliable in Windows PowerShell
    return $process
}

function Stop-Started {
    foreach ($process in $script:started) {
        if (-not $process.HasExited) { & taskkill /PID $process.Id /T /F | Out-Null }
    }
}

try {
    Write-Host "Starting Celery worker..."
    $worker = Start-Logged "celery" $Celery @("-A", "codesense.celery_app:celery_app", "worker", "--loglevel=INFO", "--pool=solo") $BackendRoot
    $started += $worker

    # Loopback only. Put a TLS reverse proxy in front before exposing it to a network.
    Write-Host "Starting the API on port $Port..."
    $api = Start-Logged "api" $Python @("-m", "uvicorn", "codesense.api:app", "--host", "127.0.0.1", "--port", "$Port") $BackendRoot
    $started += $api

    if (-not $SkipFrontend) {
        if (-not (Test-Path (Join-Path $FrontendRoot "node_modules"))) {
            Write-Host "Installing web app dependencies..."
            Push-Location $FrontendRoot
            & npm.cmd ci
            $npmExitCode = $LASTEXITCODE
            Pop-Location
            if ($npmExitCode -ne 0) { throw "npm ci failed in $FrontendRoot." }
        }
        Write-Host "Starting the web app on port $FrontendPort..."
        $env:VITE_API_URL = "http://127.0.0.1:$Port"
        $web = Start-Logged "frontend" "npm.cmd" @("run", "dev", "--", "--port", "$FrontendPort", "--strictPort") $FrontendRoot
        $started += $web
    }

    # The health check covers Neo4j, Qdrant, Redis, and whether the worker answers.
    $healthUrl = "http://127.0.0.1:$Port/health"
    $ready = $false
    $lastHealth = $null
    Write-Host "Waiting for services (the first start loads models and can take a minute)..."
    $deadline = (Get-Date).AddMinutes(4)
    while ((Get-Date) -lt $deadline) {
        foreach ($name in @("celery", "api", "frontend")) {
            $process = @{ celery = $worker; api = $api; frontend = $web }[$name]
            if ($process -and $process.HasExited) {
                Get-Content (Join-Path $BackendRoot "$name-error.log") -Tail 30
                throw "The $name process exited during startup. See $name.log and $name-error.log."
            }
        }
        try {
            if ((Invoke-RestMethod -Uri $healthUrl -TimeoutSec 15).status -eq "ok") { $ready = $true; break }
        } catch {
            if ($_.ErrorDetails -and $_.ErrorDetails.Message) { $lastHealth = $_.ErrorDetails.Message }
        }
        Start-Sleep -Seconds 2
    }
    if (-not $ready) {
        throw "CodeSense did not become healthy. Last health report: $lastHealth. Reasons are in api-error.log."
    }
} catch {
    Stop-Started
    throw
}

Write-Host ""
Write-Host "CodeSense is ready."
Write-Host "  API:     http://127.0.0.1:$Port"
if (-not $SkipFrontend) { Write-Host "  Web app: http://localhost:$FrontendPort" }
Write-Host "To stop it:"
Write-Host ("  " + (($started | ForEach-Object { "taskkill /PID $($_.Id) /T /F" }) -join "; "))
