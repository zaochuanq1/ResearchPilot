param(
    [switch]$Setup,
    [string]$LlamaServer,
    [string]$ModelPath,
    [int]$ModelPort = 8767,
    [int]$ContextSize = 12288,
    [string]$ModelDevice = 'none',
    [int]$GpuLayers = 0
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

if ($Setup) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & '.\.venv\Scripts\python.exe' -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    pnpm --dir frontend install --frozen-lockfile
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    pnpm --dir frontend build
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if (-not (Test-Path -LiteralPath '.venv\Scripts\python.exe')) {
    throw 'Run .\start.ps1 -Setup first.'
}

if ([bool]$LlamaServer -ne [bool]$ModelPath) {
    throw 'Specify both -LlamaServer and -ModelPath to start a local model.'
}

$modelProcess = $null
try {
    if ($LlamaServer) {
        $server = (Resolve-Path -LiteralPath $LlamaServer).Path
        $weights = (Resolve-Path -LiteralPath $ModelPath).Path
        $env:RESEARCHPILOT_MODEL_URL = "http://127.0.0.1:$ModelPort/v1"
        $env:RESEARCHPILOT_MODEL = 'researchpilot-local'
        $env:RESEARCHPILOT_API_KEY = [Guid]::NewGuid().ToString('N') + [Guid]::NewGuid().ToString('N')
        $modelArguments = @(
            '-m', ('"' + $weights + '"'), '--host', '127.0.0.1', '--port', $ModelPort,
            '-c', $ContextSize, '-np', '1', '-ngl', $GpuLayers, '--device', $ModelDevice,
            '--alias', $env:RESEARCHPILOT_MODEL, '--api-key', $env:RESEARCHPILOT_API_KEY
        )
        $modelProcess = Start-Process -FilePath $server -ArgumentList $modelArguments -WindowStyle Hidden -PassThru
        $ready = $false
        for ($attempt = 0; $attempt -lt 100; $attempt++) {
            if ($modelProcess.HasExited) { throw 'The local model server exited before becoming ready.' }
            try {
                $headers = @{ Authorization = 'Bearer ' + $env:RESEARCHPILOT_API_KEY }
                $response = Invoke-RestMethod -Uri "http://127.0.0.1:$ModelPort/v1/models" -Headers $headers -TimeoutSec 2
                if ($response.data.id -contains $env:RESEARCHPILOT_MODEL) { $ready = $true; break }
            } catch {
                Start-Sleep -Milliseconds 500
            }
        }
        if (-not $ready) { throw 'The local model server did not become ready in time.' }
    }
    & '.\.venv\Scripts\python.exe' -m researchpilot
    exit $LASTEXITCODE
} finally {
    if ($modelProcess -and -not $modelProcess.HasExited) { Stop-Process -Id $modelProcess.Id }
}
