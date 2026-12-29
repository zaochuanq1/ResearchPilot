param([Parameter(Mandatory=$true)][ValidateSet('docling','paddleocr','mineru')][string]$Tool)
$ErrorActionPreference='Stop'
Set-Location -LiteralPath $PSScriptRoot
$toolPython=Join-Path $PSScriptRoot "data/services/$Tool/.venv/Scripts/python.exe"
if(-not (Test-Path -LiteralPath $toolPython)){
    uv venv "data/services/$Tool/.venv" --python '.venv/Scripts/python.exe'
    if($LASTEXITCODE -ne 0){throw 'Failed to create isolated parser environment.'}
}
uv pip install --python $toolPython -r "optional-requirements/$Tool.txt"
if($LASTEXITCODE -ne 0){throw 'Parser dependency installation failed.'}
& $toolPython 'researchpilot/parser_worker.py' --engine $Tool --probe
