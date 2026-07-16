$ErrorActionPreference = 'Stop'

$env:DEVICE = 'cpu'
$env:WORKER_EXECUTION_TARGET = 'notebook'

& (Join-Path $PSScriptRoot '_run-worker.ps1') `
    -Queue 'render.notebook' `
    -ExecutionTarget 'notebook' `
    -Concurrency 1 `
    -PriorityClass 'BelowNormal'
