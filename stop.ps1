param([int]$Port=8766)
& (Join-Path $PSScriptRoot 'start.ps1') -Stop -Port $Port
