[CmdletBinding()]
param(
    [string]$OutputDir = "build\\release\\build\\client",
    [string]$CoreSource = "",
    [string]$Python = "python",
    [switch]$UseCurrentToolchain,
    [switch]$Preflight
)

$ErrorActionPreference = "Stop"

function Invoke-NativeBuild {
    param([string]$RepositoryRoot, [string]$BuildDirectory, [string]$CoreRoot, [string]$PythonExecutable, [switch]$PreflightOnly)

    foreach ($tool in "cl.exe", "link.exe", "dumpbin.exe", "rc.exe") {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
            throw "MSVC x64 toolchain is not active: missing $tool. Install Visual Studio 2022 Build Tools with Desktop development with C++."
        }
    }
    if ($PreflightOnly) {
        Write-Output "SAVE_PROBE_PREFLIGHT toolchain=msvc-x64 status=PASS"
        return
    }

    Install-SaveProbe $RepositoryRoot $BuildDirectory $CoreRoot $PythonExecutable
    $probeOutput = Join-Path $BuildDirectory "save_death_probe.exe"
    Assert-SaveProbeBinary $probeOutput
    Invoke-SaveProbeSigning $probeOutput
    Invoke-SaveProbeScan $probeOutput

    $process = Start-Process -FilePath $probeOutput -WindowStyle Hidden -Wait -PassThru
    if ($process.ExitCode -ne 2) { throw "Expected usage exit code 2 from save_death_probe.exe, got $($process.ExitCode)" }
    $digest = (Get-FileHash -LiteralPath $probeOutput -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Output "SAVE_PROBE_FINAL sha256=$digest output=$probeOutput"
}

function Install-SaveProbe {
    param([string]$RepositoryRoot, [string]$BuildDirectory, [string]$CoreRoot, [string]$PythonExecutable)

    $python = & $PythonExecutable -c "import sys; print(sys.executable)"
    if ($LASTEXITCODE -ne 0 -or -not $python) { throw "Python interpreter is unavailable" }

    if (Test-Path -LiteralPath $BuildDirectory) {
        Remove-Item -LiteralPath $BuildDirectory -Recurse -Force
    }
    $null = New-Item -ItemType Directory -Path $BuildDirectory -Force
    $cmake = Get-Command cmake.exe -ErrorAction SilentlyContinue
    $cmakePath = if ($cmake) { $cmake.Source } else {
        Join-Path $env:SC_CMAKE "cmake.exe"
    }
    $probeBuild = Join-Path $BuildDirectory "probe"
    & $cmakePath -S (Join-Path $RepositoryRoot "native\probes") -B $probeBuild -G Ninja "-DSENTINEL_CORE_SOURCE=$CoreRoot" "-DPython3_EXECUTABLE=$python" -DCMAKE_BUILD_TYPE=Release
    if ($LASTEXITCODE -ne 0) { throw "CMake failed configuring the save probe" }
    & $cmakePath --build $probeBuild --target save_death_probe
    if ($LASTEXITCODE -ne 0) { throw "CMake failed building save_death_probe.exe" }
    & $cmakePath --install $probeBuild --prefix $BuildDirectory
    if ($LASTEXITCODE -ne 0) { throw "CMake failed staging save_death_probe.exe" }
}

function Assert-SaveProbeBinary {
    param([string]$ProbePath)

    $headers = & dumpbin.exe /headers $ProbePath
    $headersExitCode = $LASTEXITCODE
    if ($headersExitCode -ne 0) { throw "dumpbin /headers failed with exit code $headersExitCode" }
    $isX64 = [bool]($headers | Select-String -Pattern "machine \(x64\)" -Quiet)
    if (-not $isX64) { throw "save_death_probe.exe is not an x64 PE binary" }
}

function Invoke-SaveProbeSigning {
    param([string]$ProbePath)

    $signingRequired = $env:DOOMEAP_SIGNING_REQUIRED -in @("1", "true", "TRUE", "yes", "YES")
    $signingThumbprint = ($env:DOOMEAP_SIGNING_CERT_SHA1 -replace '\s', '')
    if ($signingRequired -and -not $signingThumbprint) {
        throw "Authenticode signing was required but DOOMEAP_SIGNING_CERT_SHA1 is empty"
    }
    if ($signingThumbprint) {
        $signTool = Get-Command signtool.exe -ErrorAction SilentlyContinue
        if (-not $signTool) { throw "Authenticode signing was requested but signtool.exe is unavailable" }
        $timestampUrl = if ($env:DOOMEAP_SIGNING_TIMESTAMP_URL) { $env:DOOMEAP_SIGNING_TIMESTAMP_URL } else { "http://timestamp.digicert.com" }
        & $signTool.Source sign /sha1 $signingThumbprint /fd SHA256 /tr $timestampUrl /td SHA256 $ProbePath
        if ($LASTEXITCODE -ne 0) { throw "Authenticode signing failed with exit code $LASTEXITCODE" }
        & $signTool.Source verify /pa /v $ProbePath
        if ($LASTEXITCODE -ne 0) { throw "Authenticode verification failed with exit code $LASTEXITCODE" }
        Write-Output "SAVE_PROBE_SIGNING status=verified"
    } else {
        Write-Output "SAVE_PROBE_SIGNING status=unsigned-local reputation=unestablished"
    }
}

function Invoke-SaveProbeScan {
    param([string]$ProbePath)

    $defender = Get-Command MpCmdRun.exe -ErrorAction SilentlyContinue
    $defenderPath = if ($defender) { $defender.Source } else { $null }
    if (-not $defender) {
        $candidateDefenderPath = Join-Path $env:ProgramFiles "Windows Defender\\MpCmdRun.exe"
        if (Test-Path -LiteralPath $candidateDefenderPath -PathType Leaf) { $defenderPath = $candidateDefenderPath }
    }
    if ($defenderPath) {
        & $defenderPath -Scan -ScanType 3 -File $ProbePath
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $ProbePath -PathType Leaf)) {
            throw "Microsoft Defender did not clear save_death_probe.exe (exit code $LASTEXITCODE)"
        }
        Write-Output "SAVE_PROBE_DEFENDER status=clear"
    } else {
        Write-Output "SAVE_PROBE_DEFENDER status=unavailable"
    }
}

$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\\..")).Path
if (-not $CoreSource) { throw "Pass -CoreSource with the Sentinel Core source directory" }
$coreDirectory = (Resolve-Path -LiteralPath $CoreSource).Path
$releaseRoot = [IO.Path]::GetFullPath((Join-Path $repositoryRoot "build\\release"))
$buildDirectory = if ([IO.Path]::IsPathRooted($OutputDir)) {
    [IO.Path]::GetFullPath($OutputDir)
} else {
    [IO.Path]::GetFullPath((Join-Path $repositoryRoot $OutputDir))
}
if (-not $buildDirectory.StartsWith($releaseRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
    throw "Native build output must remain under $releaseRoot"
}

if (-not $UseCurrentToolchain) {
    $vswhere = @(
        (Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\\Installer\\vswhere.exe"),
        (Join-Path $env:ProgramFiles "Microsoft Visual Studio\\Installer\\vswhere.exe")
    ) | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $vswhere) {
        throw "Visual Studio Build Tools were not found. Install Visual Studio 2022 Build Tools with Desktop development with C++."
    }
    $installation = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($LASTEXITCODE -ne 0 -or -not $installation) {
        throw "Visual Studio Build Tools x64 components were not found. Install the Desktop development with C++ workload."
    }
    $installation = $installation.Trim()
    $developerCommand = Join-Path $installation "Common7\\Tools\\VsDevCmd.bat"
    if (-not $installation -or -not (Test-Path -LiteralPath $developerCommand)) {
        throw "Visual Studio Build Tools x64 components were not found. Install the Desktop development with C++ workload."
    }
    $preflightArgument = if ($Preflight) { " -Preflight" } else { "" }
    $command = 'call "{0}" -arch=x64 -host_arch=x64 >nul && powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{1}" -OutputDir "{2}" -CoreSource "{4}" -Python "{5}" -UseCurrentToolchain{3}' -f $developerCommand, $PSCommandPath, $buildDirectory, $preflightArgument, $coreDirectory, $Python
    & cmd.exe /d /s /c $command
    if ($LASTEXITCODE -ne 0) { throw "Native Windows build failed with exit code $LASTEXITCODE" }
    exit 0
}

Invoke-NativeBuild -RepositoryRoot $repositoryRoot -BuildDirectory $buildDirectory -CoreRoot $coreDirectory -PythonExecutable $Python -PreflightOnly:$Preflight
