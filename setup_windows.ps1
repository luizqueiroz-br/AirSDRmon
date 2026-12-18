# AirSDRmon - Script de configuracao para Windows (x64)
# Cria/atualiza o ambiente virtual .venv, instala dependencias Python
# e baixa as DLLs x64 do librtlsdr (RTL-SDR Blog) para bin\rtlsdr\.

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "=== AirSDRmon - Setup Windows ===" -ForegroundColor Cyan

# 1. Localizar Python 3.12 x64
$PythonExe = $null
$Candidates = @(
    "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    "C:\Program Files\Python312\python.exe"
)
foreach ($c in $Candidates) {
    if (Test-Path $c) { $PythonExe = $c; break }
}
if (-not $PythonExe) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $PythonExe = $cmd.Source }
}
if (-not $PythonExe) {
    Write-Error "Python 3.12 x64 nao encontrado. Instale com: winget install -e --id Python.Python.312"
    exit 1
}
Write-Host "Usando Python: $PythonExe" -ForegroundColor Green

# 2. Criar ambiente virtual .venv se nao existir
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "Criando ambiente virtual .venv..." -ForegroundColor Cyan
    & $PythonExe -m venv ".venv"
    if ($LASTEXITCODE -ne 0) { throw "Falha ao criar .venv" }
}

# 3. Instalar dependencias
Write-Host "Instalando dependencias Python..." -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip
& $VenvPython -m pip install -r (Join-Path $ProjectRoot "requirements.txt")
if ($LASTEXITCODE -ne 0) { throw "Falha ao instalar requirements.txt" }

# 4. Baixar DLLs librtlsdr x64 (RTL-SDR Blog - suporta V3, V4 e RTL2832U padrao)
$DllDir = Join-Path $ProjectRoot "bin\rtlsdr"
New-Item -ItemType Directory -Force -Path $DllDir | Out-Null

Write-Host "Consultando ultima versao de rtlsdrblog/rtl-sdr-blog..." -ForegroundColor Cyan
$Headers = @{ "User-Agent" = "AirSDRmon-Setup" }
$Release = Invoke-RestMethod -Uri "https://api.github.com/repos/rtlsdrblog/rtl-sdr-blog/releases/latest" -Headers $Headers
$Asset = $Release.assets | Where-Object { $_.name -eq "Release.zip" } | Select-Object -First 1
if (-not $Asset) {
    $Asset = $Release.assets | Where-Object { $_.name -like "*.zip" } | Select-Object -First 1
}
if (-not $Asset) { throw "Nao foi possivel encontrar Release.zip no GitHub." }

$TempDir = Join-Path $env:TEMP ("airsdrmon_rtlsdr_" + [guid]::NewGuid().ToString("N"))
$ZipPath = Join-Path $TempDir "Release.zip"
New-Item -ItemType Directory -Force -Path $TempDir | Out-Null

try {
    Write-Host "Baixando $($Asset.browser_download_url)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $Asset.browser_download_url -OutFile $ZipPath -Headers $Headers
    Expand-Archive -Path $ZipPath -DestinationPath $TempDir -Force

    $X64Dir = Get-ChildItem -Path $TempDir -Directory -Recurse | Where-Object { $_.Name -eq "x64" } | Select-Object -First 1
    if (-not $X64Dir) { throw "Pasta x64 nao encontrada dentro de Release.zip." }

    $DllFiles = Get-ChildItem -Path $X64Dir.FullName -Filter "*.dll"
    if (-not $DllFiles) { throw "Nenhum arquivo .dll encontrado em $($X64Dir.FullName)." }

    foreach ($dll in $DllFiles) {
        Copy-Item -Path $dll.FullName -Destination (Join-Path $DllDir $dll.Name) -Force
        Write-Host "  Copiado: $($dll.Name)" -ForegroundColor Gray
    }
    Write-Host "DLLs copiadas para $DllDir" -ForegroundColor Green
} finally {
    Remove-Item -Path $TempDir -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host "Setup concluido! Execute start.bat para iniciar o AirSDRmon." -ForegroundColor Green
