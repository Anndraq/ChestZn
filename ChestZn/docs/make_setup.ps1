[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Payload,
    [Parameter(Mandatory = $true)][string]$OutputDir,
    [string]$Compiler,
    [ValidatePattern('^[0-9]+(\.[0-9]+){1,3}$')][string]$Version = '1.0'
)
$ErrorActionPreference = 'Stop'
$artifact = Get-Item -LiteralPath $Payload
if ($artifact.PSIsContainer -or $artifact.Name -ne 'Dotmark.exe' -or $artifact.Length -lt 1000000) {
    throw 'Payload must be a built Dotmark.exe.'
}
if (-not $Compiler) {
    $known = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 7\ISCC.exe",
        "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
    )
    $Compiler = $known | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if (-not $Compiler) {
        $onPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
        if ($onPath) { $Compiler = $onPath.Source }
    }
}
if (-not $Compiler) { throw 'Inno Setup compiler not found. Install the compiler or pass -Compiler <ISCC.exe>.' }
$Compiler = (Get-Item -LiteralPath $Compiler).FullName
$absolute = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
$expected = Join-Path $absolute 'Dotmark_Setup.exe'
if (Test-Path -LiteralPath $expected) { throw "Refusing to overwrite existing $expected" }
New-Item -Path $absolute -ItemType Directory -Force | Out-Null
& $Compiler "/DPayloadDir=$($artifact.DirectoryName)" "/DDistDir=$absolute" "/DAppVersion=$Version" (Join-Path $PSScriptRoot 'setup_inno.iss')
if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed (exit $LASTEXITCODE)." }
Get-Item -LiteralPath $expected | Select-Object FullName, Length
Get-FileHash -LiteralPath $expected -Algorithm SHA256
