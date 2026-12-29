param([switch]$Setup,[switch]$Stop,[switch]$Status,[switch]$Background,[int]$Port=8766)

$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$appPython=Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$appUrl="http://127.0.0.1:$Port"
function Read-Instance { Invoke-RestMethod -Uri "$appUrl/api/instance" -TimeoutSec 2 }
function Assert-OwnInstance($instance) {
    if ($instance.project -ne 'ResearchPilot' -or -not [string]::Equals([IO.Path]::GetFullPath($instance.root),[IO.Path]::GetFullPath($PSScriptRoot),[StringComparison]::OrdinalIgnoreCase)) {
        throw "Port $Port belongs to another application or project. Nothing was stopped."
    }
}
$socket=New-Object Net.Sockets.TcpClient
try { $socket.Connect('127.0.0.1',$Port); $portUsed=$true } catch { $portUsed=$false } finally { $socket.Dispose() }
if ($portUsed) {
    try { $instance=Read-Instance; Assert-OwnInstance $instance } catch { throw "Port $Port is occupied; cannot verify this ResearchPilot instance. Do not start or stop an unrelated process. $($_.Exception.Message)" }
    if ($Stop) {
        $body=@{instance_id=$instance.instance_id;cancel_running=$true}|ConvertTo-Json
        $response=Invoke-RestMethod -Uri "$appUrl/api/runtime/stop" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 45
        Write-Host "ResearchPilot is stopping; checkpoints preserved. Cancelled tasks: $($response.cancelled_tasks). Chrome and Docker stay open."
        return
    }
    $health=Invoke-RestMethod -Uri "$appUrl/api/health" -TimeoutSec 5
    Write-Host "ResearchPilot already running: $appUrl (PID $($instance.pid)). Text model configured: $($health.model_configured)."
    if ($Status) { $health | Select-Object status,model_configured,model_name,embedding_configured,elsevier_key_configured }
    return
}
if ($Stop -or $Status) { Write-Host "ResearchPilot is not running on port $Port."; return }
if ($Setup) {
    if (-not (Test-Path -LiteralPath $appPython)) { python -m venv .venv; if($LASTEXITCODE){throw 'Virtual environment setup failed.'} }
    & $appPython -m pip install -r requirements.txt
    if($LASTEXITCODE){throw 'Dependency installation failed.'}
    pnpm --dir frontend install --frozen-lockfile
    if($LASTEXITCODE){throw 'Frontend dependency installation failed.'}
    pnpm --dir frontend build
    if($LASTEXITCODE){throw 'Frontend build failed.'}
}
if (-not (Test-Path -LiteralPath $appPython)) { throw 'Application Python environment is missing. Install dependencies explicitly; normal startup does not install anything.' }
if (-not (Test-Path -LiteralPath 'frontend\dist\index.html')) { throw 'Frontend build is missing. Build frontend before startup.' }
& $appPython -c 'import fastapi,uvicorn,httpx,pymupdf,langgraph'
if($LASTEXITCODE){throw 'Required application dependency is missing.'}
$appData=if($env:RESEARCHPILOT_DATA){$env:RESEARCHPILOT_DATA}else{'data'}
if(Test-Path -LiteralPath (Join-Path $appData 'researchpilot.sqlite')) {
    & $appPython -c "import sqlite3,os; from pathlib import Path; p=Path(os.getenv('RESEARCHPILOT_DATA','data'))/'researchpilot.sqlite'; c=sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True); result=c.execute('PRAGMA quick_check').fetchone()[0]; print('Database:',result); raise SystemExit(0 if result=='ok' else 1)"
    if($LASTEXITCODE){throw 'Database check failed. Existing data was not changed.'}
}
$previousPort=$env:RESEARCHPILOT_PORT
try {
    $env:RESEARCHPILOT_PORT=[string]$Port
    if ($Background) {
        New-Item -ItemType Directory -Force -Path 'data' | Out-Null
        $process=Start-Process -FilePath $appPython -ArgumentList '-m','researchpilot' -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $PSScriptRoot "data/app-$Port.stdout.log") -RedirectStandardError (Join-Path $PSScriptRoot "data/app-$Port.stderr.log") -PassThru
        $ready=$false
        for($attempt=0;$attempt -lt 20;$attempt++) {
            try { $instance=Read-Instance; Assert-OwnInstance $instance; $ready=$true; break } catch { if($process.HasExited){break}; Start-Sleep -Milliseconds 250 }
        }
        if(-not $ready){throw 'Startup did not become ready. See data/app-PORT.stderr.log; do not repeatedly launch copies.'}
        Write-Host "ResearchPilot ready: $appUrl. Stop with .\stop.ps1 -Port $Port. Optional parsers and Docker containers are not started automatically."
    } else {
        Write-Host "Open $appUrl. Ctrl+C saves interruption state and stops this app; Chrome and Docker are not closed."
        & $appPython -m researchpilot
        if($LASTEXITCODE){throw 'Application stopped with an error; check the console output.'}
    }
} finally { $env:RESEARCHPILOT_PORT=$previousPort }
