[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string] $ZipPath,

    [Parameter(Mandatory)]
    [ValidatePattern('^[a-fA-F0-9]{64}$')]
    [string] $Sha256
)

$ErrorActionPreference = 'Stop'
$archive = Get-Item -LiteralPath $ZipPath
if ($archive.PSIsContainer -or $archive.Extension -ne '.zip') {
    throw 'Supply the official portable ZIP file.'
}
$digest = (Get-FileHash -LiteralPath $archive.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
if ($digest -ne $Sha256) {
    throw 'SHA-256 mismatch. The ZIP was not installed or executed.'
}

$localData = [Environment]::GetFolderPath('LocalApplicationData')
if (-not $localData) {
    throw 'The local application data directory is unavailable.'
}
$packageRoot = Join-Path $localData 'XiaoAoWorkbench\packages'
$null = [IO.Directory]::CreateDirectory($packageRoot)
$installDir = Join-Path $packageRoot $digest
$launcherName = 'Start-XiaoAo.cmd'

if (-not (Test-Path -LiteralPath $installDir -PathType Container)) {
    $stage = Join-Path $packageRoot ([Guid]::NewGuid().ToString('N') + '.staging')
    $expectedStage = [IO.Path]::GetFullPath($stage)
    $resolvedRoot = (Resolve-Path -LiteralPath $packageRoot).ProviderPath
    if ([IO.Path]::GetDirectoryName($expectedStage) -ne $resolvedRoot) {
        throw 'The staging directory is outside the installation directory.'
    }
    $null = [IO.Directory]::CreateDirectory($stage)
    try {
        Expand-Archive -LiteralPath $archive.FullName -DestinationPath $stage
        if (-not (Test-Path -LiteralPath (Join-Path $stage $launcherName) -PathType Leaf)) {
            throw 'The ZIP is missing the root Start-XiaoAo.cmd launcher.'
        }
        [IO.Directory]::Move($stage, $installDir)
    } finally {
        if (Test-Path -LiteralPath $expectedStage -PathType Container) {
            Remove-Item -LiteralPath $expectedStage -Recurse -Force
        }
    }
}

$launcher = Join-Path $installDir $launcherName
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw 'The existing installation is missing its launcher.'
}
Start-Process -FilePath $launcher -WorkingDirectory $installDir -WindowStyle Hidden
[pscustomobject]@{
    Status = 'startup_requested'
    InstallDirectory = $installDir
} | ConvertTo-Json -Compress
