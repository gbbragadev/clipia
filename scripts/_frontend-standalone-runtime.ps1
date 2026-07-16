function Prepare-FrontendStandaloneRuntime {
    param(
        [Parameter(Mandatory = $true)][string]$FrontendRoot,
        [Parameter(Mandatory = $true)][string]$DistDir
    )

    if ([System.IO.Path]::IsPathRooted($DistDir)) { throw "absolute NEXT_DIST_DIR rejected" }

    $resolvedFrontend = [System.IO.Path]::GetFullPath($FrontendRoot).TrimEnd('\')
    $resolvedBuild = [System.IO.Path]::GetFullPath((Join-Path $FrontendRoot $DistDir))
    if (-not $resolvedBuild.StartsWith("$resolvedFrontend\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "NEXT_DIST_DIR escaped frontend root"
    }
    if (-not (Test-Path -LiteralPath (Join-Path $resolvedBuild "BUILD_ID"))) {
        throw "BUILD_ID missing from $DistDir"
    }

    $standaloneRoot = Join-Path $resolvedBuild "standalone"
    $serverPath = Join-Path $standaloneRoot "server.js"
    if (-not (Test-Path -LiteralPath $serverPath)) {
        throw "Standalone server missing from $DistDir"
    }

    # Next standalone omits public/ and static/ by design. Snapshot both into the
    # immutable release before the server starts so every release is self-contained.
    $standaloneDistDir = [System.IO.Path]::GetFullPath((Join-Path $standaloneRoot $DistDir))
    $resolvedStandalone = [System.IO.Path]::GetFullPath($standaloneRoot).TrimEnd('\')
    if (-not $standaloneDistDir.StartsWith("$resolvedStandalone\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Standalone distDir escaped runtime root"
    }

    $staticSource = Join-Path $resolvedBuild "static"
    $staticTarget = Join-Path $standaloneDistDir "static"
    if (-not (Test-Path -LiteralPath $staticTarget)) {
        if (-not (Test-Path -LiteralPath $staticSource)) {
            throw "Static assets missing from $DistDir"
        }
        New-Item -ItemType Directory -Path $standaloneDistDir -Force | Out-Null
        Copy-Item -LiteralPath $staticSource -Destination $staticTarget -Recurse -Force
    }

    $publicSource = Join-Path $FrontendRoot "public"
    $publicTarget = Join-Path $standaloneRoot "public"
    if ((Test-Path -LiteralPath $publicSource) -and -not (Test-Path -LiteralPath $publicTarget)) {
        Copy-Item -LiteralPath $publicSource -Destination $publicTarget -Recurse -Force
    }

    return [pscustomobject]@{
        WorkingDirectory = $standaloneRoot
        ServerPath = $serverPath
    }
}
