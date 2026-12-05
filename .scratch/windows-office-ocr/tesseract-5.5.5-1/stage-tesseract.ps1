#Requires -Version 5.1
<#
.SYNOPSIS
  Stage a pinned, verified Tesseract 5.5.5 runtime from official MSYS2 UCRT64
  packages into an isolated directory. No installer, no pacman, no registry,
  no system PATH change.

.DESCRIPTION
  Reads manifest.json (same directory by default), downloads each pinned
  package from the official MSYS2 mirror, verifies every SHA-256 before use,
  extracts only the curated members listed in the manifest into a fresh
  temporary directory, re-verifies each extracted file, and copies it into
  <StageDir>\bin and <StageDir>\share\tessdata.

  Safety properties:
    * Only package files named in the manifest are fetched; unknown URLs are
      never constructed from user input.
    * Every archive member path is validated (relative, no "..", no drive
      letter, no backslash, must be on the manifest whitelist) before `tar`
      is invoked, and only those members are extracted.
    * Extraction happens in an empty temporary directory; each extracted file
      must be a regular file (no symlink/reparse point) with the manifest hash.
    * Nothing is written outside StageDir and CacheDir.

.PARAMETER StageDir
  Isolated destination, e.g. D:\tools\tesseract-5.5.5. Created if absent.

.PARAMETER CacheDir
  Download cache. Default: <StageDir>\..\tesseract-5.5.5-cache

.PARAMETER ManifestPath
  Manifest JSON. Default: manifest.json next to this script.

.PARAMETER BaseUrl
  Override for the package base URL. Default: manifest source.repo.

.PARAMETER ZstdExe
  Optional zstd.exe. Needed only when the system tar cannot read .tar.zst.

.PARAMETER VerifyOnly
  Do not download or extract; verify an existing StageDir against the manifest.

.PARAMETER SkipDownload
  Fail instead of downloading when a package is missing from the cache.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$StageDir,

    [string]$CacheDir,
    [string]$ManifestPath,
    [string]$BaseUrl,
    [string]$ZstdExe,
    [switch]$VerifyOnly,
    [switch]$SkipDownload
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

function Get-Sha256([string]$Path) {
    (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Assert-SafeMember([string]$Name, [string[]]$Allowed) {
    if ([string]::IsNullOrWhiteSpace($Name)) { throw "empty archive member name" }
    if ($Name.StartsWith('/') -or $Name.StartsWith('\')) { throw "absolute member: $Name" }
    if ($Name -match '^[A-Za-z]:') { throw "drive-qualified member: $Name" }
    if ($Name.Contains('\')) { throw "backslash member: $Name" }
    if ($Name.Contains([char]0)) { throw "NUL in member: $Name" }
    foreach ($part in $Name.Split('/')) {
        if ($part -eq '..') { throw "parent traversal member: $Name" }
        if ($part -eq '') { throw "empty path segment in member: $Name" }
    }
    if ($Allowed -notcontains $Name) { throw "member not on manifest whitelist: $Name" }
}

function Get-TarVersion([string]$TarExe) {
    try {
        $out = & $TarExe --version 2>&1 | Out-String
        return $out.Trim()
    } catch {
        return ''
    }
}

function Resolve-Tool([string]$Name) {
    $cmd = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $cmd) { throw "required tool not found: $Name" }
    return $cmd.Source
}

function Assert-SafeBaseUrl([string]$Url) {
    # Only an official HTTPS base or a local file:// source is accepted. A
    # plain-HTTP mirror, an embedded path-traversal segment, or a remote
    # file:// host is refused before any download is attempted; no URL is ever
    # built from user input beyond appending the manifest filename.
    if ([string]::IsNullOrWhiteSpace($Url)) { throw "empty package base URL" }
    if ($Url -match '[\x00-\x20]') { throw "base URL contains whitespace or control characters" }
    if ($Url -match '\.\.') { throw "base URL contains a parent-traversal segment: $Url" }
    $uri = $null
    if (-not [uri]::TryCreate($Url, [System.UriKind]::Absolute, [ref]$uri)) {
        throw "base URL is not absolute: $Url"
    }
    if (-not $uri.AbsolutePath.EndsWith('/')) { throw "base URL must end with '/': $Url" }
    if ($uri.Scheme -eq 'https') {
        if ([string]::IsNullOrWhiteSpace($uri.Host)) { throw "https base URL has no host" }
        return
    }
    if ($uri.Scheme -eq 'file') {
        $uriHost = [string]$uri.Host
        if ($uriHost -and $uriHost -ne 'localhost') {
            throw "remote file URL host is not allowed: $uriHost"
        }
        return
    }
    throw "unsupported base URL scheme '$($uri.Scheme)'; use https or a local file source"
}

function Assert-SafeFileName([string]$Name) {
    if ([string]::IsNullOrWhiteSpace($Name)) { throw "empty package filename" }
    if ($Name.Contains('/') -or $Name.Contains('\')) { throw "package filename contains a separator: $Name" }
    if ($Name -match '^[A-Za-z]:') { throw "drive-qualified package filename: $Name" }
    if ($Name.Contains([char]0)) { throw "NUL in package filename: $Name" }
    if ($Name -eq '.' -or $Name -eq '..') { throw "package filename is a traversal token: $Name" }
}

function Assert-SafeDest([string]$Dest, [string]$Root) {
    if ([string]::IsNullOrWhiteSpace($Dest)) { throw "empty staged destination" }
    if ($Dest.StartsWith('/') -or $Dest.StartsWith('\')) { throw "absolute staged destination: $Dest" }
    if ($Dest -match '^[A-Za-z]:') { throw "drive-qualified staged destination: $Dest" }
    if ($Dest.Contains('\')) { throw "backslash staged destination: $Dest" }
    if ($Dest.Contains([char]0)) { throw "NUL in staged destination: $Dest" }
    foreach ($part in $Dest.Split('/')) {
        if ($part -eq '..') { throw "parent traversal in staged destination: $Dest" }
        if ($part -eq '') { throw "empty path segment in staged destination: $Dest" }
    }
    $resolved = [System.IO.Path]::GetFullPath((Join-Path $Root ($Dest -replace '/', [System.IO.Path]::DirectorySeparatorChar)))
    $rootResolved = [System.IO.Path]::GetFullPath($Root)
    $sep = [System.IO.Path]::DirectorySeparatorChar
    if (-not $resolved.StartsWith($rootResolved.TrimEnd($sep) + $sep, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "staged destination escapes the stage dir: $Dest"
    }
}

function Assert-DistinctRoots([string]$Stage, [string]$Cache) {
    # StageDir and CacheDir must be separate trees: nesting either inside the
    # other (or sharing a root) would let staging writes land in the download
    # cache or vice versa.
    $sep = [System.IO.Path]::DirectorySeparatorChar
    $s = ([System.IO.Path]::GetFullPath($Stage)).TrimEnd($sep)
    $c = ([System.IO.Path]::GetFullPath($Cache)).TrimEnd($sep)
    if ($s -eq $c) { throw "StageDir and CacheDir must differ" }
    if ($s.StartsWith($c + $sep, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "StageDir must not be nested inside CacheDir"
    }
    if ($c.StartsWith($s + $sep, [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "CacheDir must not be nested inside StageDir"
    }
}

if (-not $ManifestPath) {
    $ManifestPath = Join-Path $PSScriptRoot 'manifest.json'
}
if (-not (Test-Path -LiteralPath $ManifestPath)) {
    throw "manifest not found: $ManifestPath"
}
$manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json
if ($manifest.schema -ne 'media-import/windows-tesseract-staging-manifest/v1') {
    throw "unexpected manifest schema: $($manifest.schema)"
}
if (-not $BaseUrl) { $BaseUrl = [string]$manifest.source.repo }
if (-not $BaseUrl.EndsWith('/')) { $BaseUrl = $BaseUrl + '/' }
Assert-SafeBaseUrl $BaseUrl

$StageDir = [System.IO.Path]::GetFullPath($StageDir)
if (-not $CacheDir) {
    $parent = Split-Path -Parent $StageDir
    $leaf = Split-Path -Leaf $StageDir
    $CacheDir = Join-Path $parent ($leaf + '-cache')
}
$CacheDir = [System.IO.Path]::GetFullPath($CacheDir)
Assert-DistinctRoots $StageDir $CacheDir

$binDir = Join-Path $StageDir 'bin'
$tessdataDir = Join-Path $StageDir 'share\tessdata'

if ($VerifyOnly) {
    $failures = New-Object System.Collections.ArrayList
    $checked = 0
    foreach ($pkg in $manifest.packages) {
        foreach ($f in $pkg.staged) {
            $target = Join-Path $StageDir ($f.dest -replace '/', [System.IO.Path]::DirectorySeparatorChar)
            $checked++
            if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {
                [void]$failures.Add("missing: $($f.dest)")
                continue
            }
            $actual = Get-Sha256 $target
            if ($actual -ne $f.sha256) {
                [void]$failures.Add("hash mismatch: $($f.dest)")
            }
        }
    }
    if ($failures.Count -gt 0) {
        $failures | ForEach-Object { Write-Error $_ -ErrorAction Continue }
        throw "stage verification failed for $($failures.Count) file(s) in $StageDir"
    }
    Write-Host "verified $checked staged file(s) in $StageDir"
    exit 0
}

$tarExe = Resolve-Tool 'tar'
$tarVersion = Get-TarVersion $tarExe
Write-Host "tar: $tarExe"
Write-Host "tar version: $tarVersion"

$useZstd = $false
if ($ZstdExe) {
    if (-not (Test-Path -LiteralPath $ZstdExe)) { throw "zstd not found: $ZstdExe" }
    $useZstd = $true
    Write-Host "zstd: $ZstdExe"
}

New-Item -ItemType Directory -Force -Path $StageDir | Out-Null
New-Item -ItemType Directory -Force -Path $binDir | Out-Null
New-Item -ItemType Directory -Force -Path $tessdataDir | Out-Null
New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null

$tempRoot = Join-Path $CacheDir ('stage-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tempRoot | Out-Null

$report = [ordered]@{
    schema          = 'media-import/windows-tesseract-staging-report/v1'
    generated_utc   = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    stage_dir       = $StageDir
    cache_dir       = $CacheDir
    manifest_sha256 = (Get-Sha256 $ManifestPath)
    tar             = $tarExe
    tar_version     = $tarVersion
    engine          = [string]$manifest.pins.engine
    langs           = [string]$manifest.pins.langs
    packages        = @()
    staged_files    = 0
    staged_bytes    = 0
}

$stagedDest = @{}
$total = $manifest.packages.Count
$index = 0

try {
    foreach ($pkg in $manifest.packages) {
        $index++
        $name = [string]$pkg.name
        $file = [string]$pkg.filename
        Assert-SafeFileName $file
        $sha = ([string]$pkg.sha256).ToLowerInvariant()
        $expectedBytes = [int64]$pkg.bytes
        Write-Host ("[{0}/{1}] {2} {3}" -f $index, $total, $name, $pkg.version)

        $archive = Join-Path $CacheDir $file
        $needsDownload = $true
        if (Test-Path -LiteralPath $archive -PathType Leaf) {
            $size = (Get-Item -LiteralPath $archive).Length
            $hash = Get-Sha256 $archive
            if ($size -eq $expectedBytes -and $hash -eq $sha) {
                $needsDownload = $false
            } else {
                Write-Warning "cached copy failed verification, re-downloading: $file"
                Remove-Item -LiteralPath $archive -Force
            }
        }
        if ($needsDownload) {
            if ($SkipDownload) { throw "package missing from cache (SkipDownload): $file" }
            $url = $BaseUrl + $file
            $partial = $archive + '.part'
            if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial -Force }
            Write-Host "    downloading $url"
            if ($url -match '^file://') {
                $local = ([uri]$url).LocalPath
                if (-not (Test-Path -LiteralPath $local -PathType Leaf)) {
                    throw "file URL not found: $url"
                }
                Copy-Item -LiteralPath $local -Destination $partial -Force
            } else {
                Invoke-WebRequest -Uri $url -OutFile $partial -UseBasicParsing
            }
            $size = (Get-Item -LiteralPath $partial).Length
            $hash = Get-Sha256 $partial
            if ($size -ne $expectedBytes -or $hash -ne $sha) {
                Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
                throw "download failed verification: $file (size $size, sha256 $hash)"
            }
            Move-Item -LiteralPath $partial -Destination $archive -Force
        }

        $allowed = @($pkg.staged | ForEach-Object { [string]$_.member })
        foreach ($member in $allowed) { Assert-SafeMember $member $allowed }

        # Always give tar a plain .tar when zstd is supplied; otherwise rely on
        # the system tar's zstd support (Windows 11 tar.exe normally has it).
        $extractTarget = $archive
        if ($useZstd) {
            $plain = Join-Path $tempRoot ([string]$index + '.tar')
            & $ZstdExe -d -q -f -o $plain $archive
            if ($LASTEXITCODE -ne 0) { throw "zstd failed to decompress $file" }
            $extractTarget = $plain
        }

        # Listing is a best-effort pre-check. Some MSYS2 archives trip a
        # libarchive quirk that makes `-t` exit nonzero although extraction
        # succeeds, so a listing failure is a warning, not a stop. Extraction
        # and per-file SHA-256 checks below remain authoritative.
        $listing = & $tarExe -tf $extractTarget 2>&1
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "tar could not fully list $file (continuing; extraction and hashes decide). If extraction also fails, the system tar may lack zstd support: re-run with -ZstdExe <path to zstd.exe>."
        } else {
            $present = @{}
            foreach ($line in $listing) { $present[[string]$line] = $true }
            foreach ($member in $allowed) {
                if (-not $present.ContainsKey($member)) {
                    throw "member missing from $file`: $member"
                }
            }
        }

        $work = Join-Path $tempRoot ([string]$index)
        New-Item -ItemType Directory -Force -Path $work | Out-Null

        # Extract only whitelisted members from the start: nothing else touches disk.
        $tarSource = @('-x', '--no-same-owner', '-f', $extractTarget, '-C', $work) + $allowed
        & $tarExe @tarSource
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "tar reported exit $LASTEXITCODE while extracting $file; verifying extracted files by hash"
        }

        $stagedCount = 0
        $stagedBytes = [int64]0
        foreach ($f in $pkg.staged) {
            $member = [string]$f.member
            $destRel = [string]$f.dest
            $expected = ([string]$f.sha256).ToLowerInvariant()
            $source = Join-Path $work ($member -replace '/', [System.IO.Path]::DirectorySeparatorChar)
            $resolved = [System.IO.Path]::GetFullPath($source)
            $rootResolved = [System.IO.Path]::GetFullPath($work)
            if (-not $resolved.StartsWith($rootResolved + [System.IO.Path]::DirectorySeparatorChar)) {
                throw "extracted path escaped the temporary directory: $member"
            }
            if (-not (Test-Path -LiteralPath $resolved -PathType Leaf)) {
                throw "extracted member is not a regular file: $member"
            }
            $item = Get-Item -LiteralPath $resolved -Force
            # LinkType exists on .NET 6+ (PowerShell 7); guard for Windows PowerShell 5.1.
            $linkProp = $item.PSObject.Properties['LinkType']
            if ($null -ne $linkProp -and $null -ne $linkProp.Value -and [string]$linkProp.Value -ne '') {
                throw "extracted member is a link: $member"
            }
            if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                throw "extracted member is a reparse point: $member"
            }
            $actual = Get-Sha256 $resolved
            if ($actual -ne $expected) {
                throw "member hash mismatch: $member (expected $expected, got $actual)"
            }
            Assert-SafeDest $destRel $StageDir
            $target = Join-Path $StageDir ($destRel -replace '/', [System.IO.Path]::DirectorySeparatorChar)
            $targetDir = Split-Path -Parent $target
            New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
            if ($stagedDest.ContainsKey($destRel)) {
                if ($stagedDest[$destRel] -ne $expected) {
                    throw "two packages stage different content at $destRel"
                }
            } else {
                $stagedDest[$destRel] = $expected
            }
            Copy-Item -LiteralPath $resolved -Destination $target -Force
            $stagedCount++
            $stagedBytes += $item.Length
        }

        $report.packages += [ordered]@{
            name          = $name
            version       = [string]$pkg.version
            filename      = $file
            sha256        = $sha
            root          = [bool]$pkg.root
            staged_files  = $stagedCount
            staged_bytes  = $stagedBytes
        }
        $report.staged_files += $stagedCount
        $report.staged_bytes += $stagedBytes

        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
} finally {
    Remove-Item -LiteralPath $tempRoot -Recurse -Force -ErrorAction SilentlyContinue
}

$reportPath = Join-Path $StageDir 'staging-report.json'
($report | ConvertTo-Json -Depth 6) | Set-Content -LiteralPath $reportPath -Encoding UTF8

# Final fail-closed check: every manifest destination must exist with its pinned hash.
$missing = 0
$mismatched = 0
foreach ($pkg in $manifest.packages) {
    foreach ($f in $pkg.staged) {
        $target = Join-Path $StageDir ([string]$f.dest -replace '/', [System.IO.Path]::DirectorySeparatorChar)
        if (-not (Test-Path -LiteralPath $target -PathType Leaf)) {
            Write-Error "missing staged file: $($f.dest)" -ErrorAction Continue
            $missing++
            continue
        }
        if ((Get-Sha256 $target) -ne ([string]$f.sha256).ToLowerInvariant()) {
            Write-Error "staged hash mismatch: $($f.dest)" -ErrorAction Continue
            $mismatched++
        }
    }
}
if ($missing -gt 0 -or $mismatched -gt 0) {
    throw "post-staging verification failed (missing $missing, mismatched $mismatched) in $StageDir"
}

$tesseract = Join-Path $binDir 'tesseract.exe'
$traineddata = @(Get-ChildItem -LiteralPath $tessdataDir -Filter '*.traineddata' -File -ErrorAction SilentlyContinue)
if (-not (Test-Path -LiteralPath $tesseract -PathType Leaf)) {
    Write-Warning "tesseract.exe not present: this manifest did not stage the engine binary"
}
if ($traineddata.Count -eq 0) {
    Write-Warning "no *.traineddata present: this manifest did not stage language data"
}

Write-Host ''
Write-Host ("staged {0} files, {1:N0} bytes from {2} packages" -f $report.staged_files, $report.staged_bytes, $total)
Write-Host "engine: $($manifest.pins.engine), languages: $($manifest.pins.langs) (eng, rus)"
Write-Host "bin:      $binDir"
Write-Host "tessdata: $tessdataDir"
Write-Host "report:   $reportPath"
Write-Host ''
Write-Host 'Process-local use (does not modify the system PATH):'
Write-Host ('  $env:PATH = "{0};" + $env:PATH' -f $binDir)
Write-Host ('  & "{0}" --version' -f $tesseract)
Write-Host ('  & "{0}" --list-langs' -f $tesseract)
