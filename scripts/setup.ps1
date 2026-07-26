# setup.ps1 — RAG Pipeline POC setup (Windows/PowerShell)
# Usage: pwsh scripts/setup.ps1

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir

Write-Host "=== RAG Pipeline POC Setup (Windows) ===" -ForegroundColor Cyan

# 1. Check prerequisites
Write-Host "[1/6] Checking prerequisites..." -ForegroundColor Yellow
$dockerVersion = docker --version 2>$null
if (-not $dockerVersion) {
    Write-Host "ERROR: Docker not found. Install Docker Desktop first." -ForegroundColor Red
    exit 1
}
Write-Host "  $dockerVersion"

$composeVersion = docker compose version 2>$null
Write-Host "  $composeVersion"

# 2. Copy environment
Write-Host "[2/6] Setting up environment..." -ForegroundColor Yellow
$envFile = Join-Path $RootDir "infrastructure\.env"
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $RootDir "infrastructure\.env.example") $envFile
    Write-Host "  Created infrastructure\.env from .env.example"
} else {
    Write-Host "  infrastructure\.env already exists, skipping"
}

# 3. Create directories
Write-Host "[3/6] Creating directories..." -ForegroundColor Yellow
$dirs = @(
    "infrastructure\postgres\init"
)
foreach ($d in $dirs) {
    $path = Join-Path $RootDir $d
    if (-not (Test-Path $path)) {
        New-Item -ItemType Directory -Force -Path $path | Out-Null
    }
}
Write-Host "  Directories ready"

# 4. Pull base images
Write-Host "[4/6] Pulling Docker images..." -ForegroundColor Yellow
Push-Location $RootDir
docker compose -f infrastructure/docker-compose.yml pull --ignore-buildable postgres redpanda qdrant minio keycloak openfga litellm ollama traefik prometheus grafana jaeger presidio-analyzer presidio-anonymizer
Pop-Location
Write-Host "  Base images pulled"

# 5. Build custom services
Write-Host "[5/6] Building custom services..." -ForegroundColor Yellow
Push-Location $RootDir
docker compose -f infrastructure/docker-compose.yml build ingestion-api query-api management-api embedding-service normalizer-worker
Pop-Location
Write-Host "  Custom services built"

# 6. Start
Write-Host "[6/6] Starting services..." -ForegroundColor Yellow
Push-Location $RootDir
docker compose -f infrastructure/docker-compose.yml up -d
Pop-Location

Write-Host ""
Write-Host "=== Setup Complete ===" -ForegroundColor Green
Write-Host ""
Write-Host "Waiting for services to be ready..."
Write-Host "Run: pwsh scripts/health-check.ps1"
Write-Host ""
Write-Host "After services are healthy, pull Ollama models:"
Write-Host "  docker exec -it rag-ollama ollama pull deepseek-r1:8b"
Write-Host ""
Write-Host "Then seed sample data:"
Write-Host "  pwsh scripts/generate-sample-data.ps1"
