[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Payload,
    [string]$OutputDir,
    [string]$Compiler,
    [string]$Manifest,
    [ValidatePattern('^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){1,3}$')][string]$Version,
    [ValidatePattern('^[A-Za-z][A-Za-z0-9_-]{0,63}$')][string]$SignToolName,
    [switch]$VerifyOnly
)
$ErrorActionPreference = 'Stop'
$artifact = Get-Item -LiteralPath $Payload
if ($artifact.PSIsContainer -or $artifact.Name -cne 'Dotmark.exe') {
    throw 'Payload must be the released Dotmark.exe.'
}
# Keep the checked bytes stable until Inno Setup has read the payload.
$lockedPayload = [IO.File]::Open($artifact.FullName, [IO.FileMode]::Open,
    [IO.FileAccess]::Read, [IO.FileShare]::Read)
try {
    $artifact.Refresh()
    if (-not $Manifest) {
        $Manifest = Join-Path $artifact.DirectoryName 'Dotmark.build.json'
    }
    $record = Get-Content -LiteralPath $Manifest -Encoding UTF8 -Raw | ConvertFrom-Json
    if ($record.schema -ne 1 -or $record.name -cne $artifact.Name -or
        $record.platform -cne 'windows-x64' -or $record.commit -cnotmatch '^[0-9a-f]{40}$' -or
        $record.sha256 -cnotmatch '^[0-9a-f]{64}$' -or
        $record.version -cnotmatch '^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){1,3}$' -or
        -not $record.sqlcipher -or [long]$record.size -ne $artifact.Length) {
        throw 'Payload does not match a valid Dotmark build manifest.'
    }
    if ((Get-FileHash -LiteralPath $artifact.FullName -Algorithm SHA256).Hash -ine $record.sha256) {
        throw 'Payload SHA-256 does not match the build manifest.'
    }
    $commit = & git -C $PSScriptRoot rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $commit -cne $record.commit) {
        throw 'Checkout revision does not match the build manifest.'
    }
    $dirty = & git -C $PSScriptRoot status --porcelain --untracked-files=normal
    if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Compile Setup from a clean, committed checkout.' }
    if ($Version -and $Version -cne $record.version) {
        throw 'Requested setup version does not match the build manifest.'
    }
    $Version = $record.version
    $parts = @($Version.Split('.') | ForEach-Object { [int]$_ })
    if ($parts.Where({ $_ -gt 65535 }).Count -gt 0) { throw 'Invalid PE version component.' }
    while ($parts.Count -lt 4) { $parts += 0 }
    $pe = [Diagnostics.FileVersionInfo]::GetVersionInfo($artifact.FullName)
    $actual = @($pe.FileMajorPart,$pe.FileMinorPart,$pe.FileBuildPart,$pe.FilePrivatePart) -join '.'
    if ($pe.ProductName -cne 'Dotmark' -or ($parts -join '.') -cne $actual -or $pe.ProductVersion -cne $Version) {
        throw 'Dotmark.exe PE version does not match the build manifest.'
    }
    if ($SignToolName) {
        $signedPayload = Get-AuthenticodeSignature -LiteralPath $artifact.FullName
        if ($signedPayload.Status -ne 'Valid') {
            throw 'Signed Setup requires a valid Authenticode signature on Dotmark.exe before computing the build manifest.'
        }
    }
    if ($VerifyOnly) {
        [pscustomobject]@{Verified = $true; Version = $Version; Commit = $commit; SHA256 = $record.sha256}
        return
    }
    if (-not $OutputDir) { throw 'Specify a fresh -OutputDir, or pass -VerifyOnly.' }
    if (-not $Compiler) {
        $known = @(
            (Join-Path ([Environment]::GetEnvironmentVariable('ProgramFiles(x86)')) 'Inno Setup 6\ISCC.exe'),
            (Join-Path $env:ProgramFiles 'Inno Setup 7\ISCC.exe'),
            (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe')
        )
        $Compiler = $known | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        if (-not $Compiler) {
            $onPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
            if ($onPath) { $Compiler = $onPath.Source }
        }
    }
    if (-not $Compiler) { throw 'Inno Setup compiler not found. Install it or pass -Compiler <ISCC.exe>.' }
    $Compiler = (Get-Item -LiteralPath $Compiler).FullName
    $absolute = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
    $expected = Join-Path $absolute 'Dotmark_Setup.exe'
    if (Test-Path -LiteralPath $expected) { throw "Refusing to overwrite existing $expected" }
    New-Item -Path $absolute -ItemType Directory -Force | Out-Null
    $compilerArgs = @("/DPayloadDir=$($artifact.DirectoryName)", "/DDistDir=$absolute",
                       "/DAppVersion=$Version", '/DReleaseManifestChecked=1')
    if ($SignToolName) { $compilerArgs += "/DReleaseSignTool=$SignToolName" }
    else { Write-Warning 'Unsigned test setup. This is not a publisher-signed distribution.' }
    & $Compiler @compilerArgs (Join-Path $PSScriptRoot 'setup_inno.iss')
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed (exit $LASTEXITCODE)." }
    if ($SignToolName) {
        $signedSetup = Get-AuthenticodeSignature -LiteralPath $expected
        if ($signedSetup.Status -ne 'Valid' -or
            $signedSetup.SignerCertificate.Thumbprint -ine $signedPayload.SignerCertificate.Thumbprint) {
            throw 'Setup signature is invalid or does not match the Dotmark.exe signer. Do not distribute it.'
        }
    }
    Get-Item -LiteralPath $expected | Select-Object FullName, Length
    Get-FileHash -LiteralPath $expected -Algorithm SHA256
} finally {
    $lockedPayload.Dispose()
}
