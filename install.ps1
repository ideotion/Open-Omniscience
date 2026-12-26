<#
.SYNOPSIS
    Install Open Omniscience on Windows 11 (the PowerShell counterpart of install.sh).

.DESCRIPTION
    Promptless by default, and idempotent: re-running only does what is missing.

        1. finds (or installs, via winget) Git and Python 3.13
        2. clones the repo -- or reuses the checkout this script sits in
        3. creates .venv and installs the app plus its extras
        4. VERIFIES the install by importing the real app (the same boot check CI runs)
        5. creates a Desktop / Start-Menu launcher

    HONEST SUPPORT STATUS -- read this before relying on it.
    Every CI run proves three things on windows-latest: dependency install, the app
    boot check, and SQLCipher at-rest encryption (that last one on a BLOCKING lane).
    Nothing beyond that is proven. The Windows pytest lane is an observation lane
    (continue-on-error) and it HANGS -- recent completed runs sat in pytest for 3h21m
    and ~6h against 18 minutes on macOS -- so the test suite does not pass on Windows
    and no one has clicked through the UI there. Expect install and boot to work;
    treat everything after that as unverified. This script never claims otherwise.

.PARAMETER Path
    Where to install. Defaults to the checkout this script lives in, else
    "$HOME\Open-Omniscience".

.PARAMETER AllowSourceBuilds
    Proceed on a non-x64 interpreter. Three dependencies have no wheel there, so pip
    will try to COMPILE them: only useful on a machine that carries Visual Studio
    Build Tools and a Rust toolchain. Off by default because without those the build
    fails after a long wait, and the fix is one download.

.PARAMETER Extras
    Comma-separated pip extras. Default "analysis,compression,columnar" matches
    install.sh. Only "analysis" is proven on Windows by CI; if the full set fails to
    install, the script falls back to "analysis" and SAYS SO rather than failing.

.PARAMETER Ref
    Optional git branch/tag to check out.

.PARAMETER NoPython
    Never install Python/Git automatically; fail with instructions instead.

.PARAMETER NoLauncher
    Skip creating the Desktop / Start-Menu shortcuts.

.PARAMETER Check
    Run the health check (open-omniscience doctor) against an existing install and exit.

.PARAMETER Uninstall
    Remove .venv and the launchers. Your data is KEPT unless you separately confirm at the keyboard.

.PARAMETER Yes
    Assume yes for prompts (unattended). Never for deleting data: that always takes an answer typed at the keyboard.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1 -Extras analysis -NoLauncher

.LINK
    https://github.com/ideotion/Open-Omniscience
#>
[CmdletBinding()]
param(
    [string]  $Path,
    [string]  $Extras = 'analysis,compression,columnar',
    [string]  $Ref,
    [switch]  $NoPython,
    [switch]  $AllowSourceBuilds,
    [switch]  $NoLauncher,
    [switch]  $Check,
    [switch]  $Uninstall,
    [switch]  $Yes
)

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'   # keeps winget/IWR progress bars out of logs

$RepoUrl     = 'https://github.com/ideotion/Open-Omniscience.git'
$AppName     = 'Open Omniscience'
$MinPython   = [version]'3.13'
# Every reason a found interpreter was refused. Printed by Show-PythonDiagnostics:
# a probe that says only "no" cannot be acted on.
$script:PythonProbeLog = @()
$ProvenExtras = 'analysis'                    # the set windows-latest CI installs every run

# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
function Write-Step { param([string] $Message) Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok   { param([string] $Message) Write-Host "  ok  $Message" -ForegroundColor Green }
function Write-Note { param([string] $Message) Write-Host "      $Message" -ForegroundColor DarkGray }
function Write-Caution { param([string] $Message) Write-Host "  !!  $Message" -ForegroundColor Yellow }

function Stop-WithError {
    param([string] $Message, [string[]] $Hints = @())
    Write-Host ''
    Write-Host "ERROR: $Message" -ForegroundColor Red
    foreach ($h in $Hints) { Write-Host "       $h" -ForegroundColor Yellow }
    Write-Host ''
    exit 1
}

function Confirm-Action {
    param([string] $Question, [bool] $DefaultYes = $false)
    if ($Yes) { return $true }
    if ([Console]::IsInputRedirected) { return $DefaultYes }
    if ($DefaultYes) { $suffix = '[Y/n]' } else { $suffix = '[y/N]' }
    $answer = Read-Host "$Question $suffix"
    if ([string]::IsNullOrWhiteSpace($answer)) { return $DefaultYes }
    return ($answer.Trim().ToLowerInvariant() -in @('y', 'yes'))
}

# Row 1325: deleting data takes a yes typed at the keyboard. -Yes and a redirected input both mean no.
function Confirm-DataDeletion {
    param([string] $Question)
    if ([Console]::IsInputRedirected) { return $false }
    $answer = Read-Host "$Question [y/N]"
    if ([string]::IsNullOrWhiteSpace($answer)) { return $false }
    return ($answer.Trim().ToLowerInvariant() -in @('y', 'yes'))
}

# Run a native executable and fail loudly on a non-zero exit code.
function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string] $File,
        [string[]] $Arguments = @(),
        [switch]   $AllowFailure
    )
    $global:LASTEXITCODE = 0
    & $File @Arguments | Out-Host
    $code = $LASTEXITCODE
    if ($code -ne 0 -and -not $AllowFailure) {
        throw "'$File $($Arguments -join ' ')' failed with exit code $code"
    }
    return $code
}

# A winget install leaves the CURRENT session's PATH stale -- the new python/git is on
# disk but not resolvable until the shell re-reads the environment. Re-read it here so
# the very next probe can see what we just installed.
function Update-PathFromRegistry {
    $parts = @()
    foreach ($scope in @('Machine', 'User')) {
        $value = [Environment]::GetEnvironmentVariable('Path', $scope)
        if ($value) { $parts += $value }
    }
    if ($parts.Count -gt 0) { $env:Path = ($parts -join ';') }
}

function Test-HasCommand {
    param([string] $Name)
    return [bool] (Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue)
}

# --------------------------------------------------------------------------- #
# Python discovery
#
# Verified by CAPABILITY, never by a winget exit code: winget returns non-zero for
# benign outcomes such as "no applicable update", so the only trustworthy signal is
# whether a >=3.13 interpreter answers afterwards.
# --------------------------------------------------------------------------- #
function Test-PythonCandidate {
    param([string[]] $Command)
    $label = $Command -join ' '
    $exe   = $Command[0]
    $rest  = @()
    if ($Command.Count -gt 1) { $rest = $Command[1..($Command.Count - 1)] }
    # NOT ONE DOUBLE QUOTE IN HERE, deliberately. PowerShell 5.1 strips embedded "
    # characters when it hands an argument to a native command, so the previous
    # probe -- print("%d.%d" % sys.version_info[:2]) -- reached python as
    # print(%d.%d % sys.version_info[:2]) and died with SyntaxError on EVERY Windows
    # machine. Nothing caught it because CI never executes this script. Bare prints
    # need no quoting at all, so there is nothing left for the shell to eat.
    # sysconfig.get_platform() -- win-amd64 / win-arm64 -- is the interpreter's OWN
    # wheel platform, which is what decides whether a wheel exists on PyPI. Do not
    # reach for platform.machine(): on Windows it reports the MACHINE, so an x64
    # python running under ARM64 emulation answers ARM64 and the check inverts.
    $probe = 'import sys,sysconfig;print(sys.version_info[0]);print(sys.version_info[1]);print(sysconfig.get_platform());print(sys.executable)'

    # PowerShell 5.1 turns a native command's stderr into a TERMINATING error while
    # $ErrorActionPreference is 'Stop' -- even when that stderr is redirected. The
    # previous version caught it and returned $null, which made "PowerShell threw"
    # indistinguishable from "this is not a Python": a found interpreter could be
    # rejected with no way for anyone to see why. Drop to Continue for the call, and
    # RECORD the reason on every path out.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $global:LASTEXITCODE = 0
        $out  = & $exe @rest '-c' $probe 2>&1
        $code = $LASTEXITCODE
    } catch {
        $script:PythonProbeLog += "$label -- could not be launched: $($_.Exception.Message)"
        return $null
    } finally {
        $ErrorActionPreference = $previous
    }

    $text = (@($out) | ForEach-Object { $_.ToString().Trim() }) -join ' | '
    if ($code -ne 0) {
        $script:PythonProbeLog += "$label -- exit code ${code}: $text"
        return $null
    }
    $lines = @($out | Where-Object { $_ -ne $null -and $_.ToString().Trim() -ne '' })
    # A bare `python` on a fresh Windows 11 is the Microsoft Store execution-alias
    # stub: it prints nothing and does not run code. Four lines of real output is
    # what separates an interpreter from the stub.
    if ($lines.Count -lt 4) {
        $script:PythonProbeLog += "$label -- answered with fewer than four lines: $text"
        return $null
    }
    try {
        # Major and minor arrive on their own lines and are joined HERE, in
        # PowerShell, so the interpreter is never asked to format anything.
        $version = [version] ('{0}.{1}' -f $lines[0].ToString().Trim(), $lines[1].ToString().Trim())
    } catch {
        $script:PythonProbeLog += "$label -- unreadable version lines: $text"
        return $null
    }
    if ($version -lt $MinPython) {
        $script:PythonProbeLog += "$label -- version $version is below $MinPython"
        return $null
    }
    return [pscustomobject]@{
        Version  = $version
        Platform = $lines[2].ToString().Trim()
        Exe      = $lines[3].ToString().Trim()
    }
}

# PEP 514: every Windows Python registers itself at
# SOFTWARE\Python\<Company>\<Tag>\InstallPath. That key is written by the installer
# itself, so it is AUTHORITATIVE and -- unlike PATH -- needs no reopened terminal and no
# reboot. winget's Python package frequently declines to touch PATH at all, which is
# exactly the case a PATH-only probe cannot see.
function Get-RegisteredPythonPaths {
    $found = @()
    $roots = @('HKCU:\SOFTWARE\Python', 'HKLM:\SOFTWARE\Python', 'HKLM:\SOFTWARE\WOW6432Node\Python')
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root)) { continue }
        try {
            $keys = Get-ChildItem -LiteralPath $root -Recurse -ErrorAction SilentlyContinue |
                    Where-Object { $_.PSChildName -eq 'InstallPath' }
        } catch { continue }
        foreach ($key in $keys) {
            try {
                $props = Get-ItemProperty -LiteralPath $key.PSPath -ErrorAction Stop
                # ExecutablePath is exact when present; otherwise the key's default
                # value is the install directory with python.exe directly inside it.
                $exe = $props.ExecutablePath
                if (-not $exe) {
                    $dir = $props.'(default)'
                    if ($dir) { $exe = Join-Path $dir 'python.exe' }
                }
                if ($exe -and (Test-Path -LiteralPath $exe)) { $found += $exe }
            } catch { }
        }
    }
    return $found
}

# The py launcher already knows every interpreter on the machine; asking it is cheaper
# and more complete than guessing directories. Absent launcher simply yields nothing.
function Get-LauncherPythonPaths {
    $found = @()
    try {
        $global:LASTEXITCODE = 0
        $out = & py '-0p' 2>$null
        if ($LASTEXITCODE -ne 0) { return $found }
        foreach ($line in @($out)) {
            $m = [regex]::Match($line.ToString(), '(?<path>[A-Za-z]:\\[^\s].*?python\.exe)')
            if ($m.Success) { $found += $m.Groups['path'].Value }
        }
    } catch { }
    return $found
}

# Last resort before giving up: look where installers actually put things. Top level
# only, so this stays cheap.
function Get-FilesystemPythonPaths {
    $found = @()
    $roots = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python'),
        $env:ProgramFiles,
        ${env:ProgramFiles(x86)},
        'C:\'
    )
    foreach ($root in $roots) {
        if (-not $root -or -not (Test-Path -LiteralPath $root)) { continue }
        try {
            Get-ChildItem -LiteralPath $root -Directory -Filter 'Python3*' -ErrorAction SilentlyContinue |
                ForEach-Object {
                    $exe = Join-Path $_.FullName 'python.exe'
                    if (Test-Path -LiteralPath $exe) { $found += $exe }
                }
        } catch { }
    }
    $alias = Join-Path $env:LOCALAPPDATA 'Microsoft\WinGet\Links\python.exe'
    if (Test-Path -LiteralPath $alias) { $found += $alias }
    return $found
}

# --------------------------------------------------------------------------- #
# Architecture
#
# WHY THIS MATTERS MORE THAN IT LOOKS. What decides whether `pip install` succeeds
# is not the machine, it is which wheels exist for the INTERPRETER's own platform.
# Measured against PyPI on 2026-08-23, for CPython 3.13, across this project's whole
# dependency set:
#
#   win-amd64  every dependency publishes a wheel.  <- the only complete architecture
#   win-arm64  all but three: cryptography (CORE), httptools (via uvicorn[standard])
#              and statsmodels ([analysis]). statsmodels and httptools have NEVER
#              published one; cryptography did, for 46.0.0-46.0.3 only.
#   win32      cryptography publishes NO win32 wheel at all, so the app cannot be
#              installed on a 32-bit-only Windows without a Rust toolchain.
#
# Windows on ARM runs x64 binaries transparently, so an x64 interpreter is the right
# answer on ARM64 as well as on x64 -- it is not a compromise, it is the complete set.
#
# AND WE DELIBERATELY DO NOT AUTO-PIN cryptography to 46.0.3 to make a native ARM64
# install "work": that release carries 13 open advisory records (including a
# statically-linked OpenSSL one fixed only in 48.0.1), and this app signs evidence.
# Silently installing it would be fabricated security, which this project forbids.
# --------------------------------------------------------------------------- #
function Get-MachineArchitecture {
    # PROCESSOR_ARCHITEW6432 exists only inside an emulated/WOW process, where it
    # names the REAL machine while PROCESSOR_ARCHITECTURE names the emulation. So it
    # wins when present, and a 32-bit shell on a 64-bit box cannot mislead us.
    $arch = $env:PROCESSOR_ARCHITEW6432
    if (-not $arch) { $arch = $env:PROCESSOR_ARCHITECTURE }
    if (-not $arch) { return 'unknown' }
    return $arch.ToUpperInvariant()
}

$script:MachineArch = Get-MachineArchitecture
# ARM64 and IA64 both execute x64; x86 cannot. 'unknown' is treated as capable so a
# machine we failed to identify still gets the good path and fails loudly if wrong,
# rather than being refused on a reading we could not make.
$script:CanRunX64 = @('AMD64', 'ARM64', 'IA64', 'unknown') -contains $script:MachineArch

function Resolve-Python {
    # Ordered widest-net-last: a name on PATH is cheapest, the registry is
    # authoritative, the filesystem sweep is the backstop.
    $candidates = @(
        @('py', '-3.13'),
        @('python3.13'),
        @('python'),
        @('python3')
    )
    $paths = @()
    $paths += Get-RegisteredPythonPaths
    $paths += Get-LauncherPythonPaths
    $paths += Get-FilesystemPythonPaths
    if ($script:VendoredPython -and (Test-Path -LiteralPath $script:VendoredPython)) {
        $paths = @($script:VendoredPython) + $paths
    }
    foreach ($path in ($paths | Select-Object -Unique)) {
        if ($path) { $candidates += , @($path) }
    }
    # A win-amd64 hit RETURNS IMMEDIATELY, so the ordinary machine -- whose first
    # candidate is already win-amd64 -- probes exactly what it always did. Only when
    # the first interpreter that answers is the WRONG architecture do we keep looking,
    # which is the case that used to end in a source build. Whatever answered is kept
    # as the fallback: an interpreter of the wrong architecture still beats none.
    $fallback = $null
    foreach ($candidate in $candidates) {
        $found = Test-PythonCandidate -Command $candidate
        if (-not $found) { continue }
        if ($found.Platform -eq 'win-amd64') { return $found }
        if (-not $fallback) { $fallback = $found }
    }
    return $fallback
}

# A dead end that says only "it did not work" is not a diagnosis. Print what was
# actually probed so a failure can be reported and fixed rather than guessed at.
function Show-PythonDiagnostics {
    Write-Host ''
    Write-Host '  --- what this script probed ---' -ForegroundColor DarkGray
    $reg = Get-RegisteredPythonPaths
    Write-Host "  registry (PEP 514): $(if ($reg) { $reg -join '; ' } else { 'nothing registered' })" -ForegroundColor DarkGray
    $lau = Get-LauncherPythonPaths
    Write-Host "  py launcher:        $(if ($lau) { $lau -join '; ' } else { 'no launcher, or it lists nothing' })" -ForegroundColor DarkGray
    $fs = Get-FilesystemPythonPaths
    Write-Host "  on disk:            $(if ($fs) { $fs -join '; ' } else { 'no Python3* directory found' })" -ForegroundColor DarkGray
    Write-Host "  minimum required:   $MinPython" -ForegroundColor DarkGray
    Write-Host "  this machine:       $env:PROCESSOR_ARCHITECTURE" -ForegroundColor DarkGray
    if ($script:PythonProbeLog.Count -gt 0) {
        Write-Host '  refused, and why:' -ForegroundColor DarkGray
        foreach ($line in ($script:PythonProbeLog | Select-Object -Unique)) {
            Write-Host "    - $line" -ForegroundColor DarkGray
        }
    }
    if ($script:LastWingetExit -ne $null) {
        Write-Host "  winget exit code:   $($script:LastWingetExit)" -ForegroundColor DarkGray
    }
    Write-Host ''
}

function Install-WingetPackage {
    param([string] $Id, [string] $Label, [string[]] $Extra = @())
    if (-not (Test-HasCommand 'winget')) {
        return $false
    }
    Write-Step "Installing $Label via winget (this can take a few minutes)"
    $wingetArgs = @(
        'install', '--id', $Id, '--exact', '--source', 'winget',
        '--accept-package-agreements', '--accept-source-agreements',
        '--disable-interactivity'
    ) + $Extra
    # winget's exit code is unreliable for our purposes (see above), so ignore it and
    # let the caller re-probe for the capability. Keep the transcript regardless: when
    # the capability probe fails afterwards, winget's own words are the only evidence
    # of why, and swallowing them is what turns a fixable failure into a dead end.
    $script:LastWingetExit = Invoke-Native -File 'winget' -AllowFailure -Arguments $wingetArgs
    Update-PathFromRegistry
    return $true
}

# --------------------------------------------------------------------------- #
# x64 CPython, without winget and without elevation
#
# The Python Software Foundation publishes a self-contained x64 CPython on nuget.org
# under the id `python` (authors: Python Software Foundation; repository:
# github.com/Python/CPython). It carries ensurepip with a bundled pip wheel and its
# own vcruntime, so `python -m venv` works straight out of the unpacked folder. It
# needs no installer, no elevation, no PATH change and no registry entry, and it
# unpacks INSIDE the app folder -- which makes it the right last resort when winget
# will not deliver an x64 build.
#
# VERIFICATION, and why this is not a fabricated checksum: nuget.org's catalog
# publishes `packageHash` and `packageHashAlgorithm` for every version. We read the
# PUBLISHER's own attested SHA-512 and check the bytes we downloaded against it --
# the same shape as this project's Ollama installer, which verifies against GitHub's
# attested release digest. A mismatch REFUSES; a missing attestation REFUSES. We
# never invent a digest and we never install unverified bytes.
# --------------------------------------------------------------------------- #
$script:NuGetFlat = 'https://api.nuget.org/v3-flatcontainer/python'
# registration5-SEMVER1 deliberately, not the -gz- variant: the gzipped endpoint
# always answers with Content-Encoding gzip, which Windows PowerShell 5.1's
# Invoke-RestMethod does not decompress, so it would hand us bytes instead of JSON.
$script:NuGetReg  = 'https://api.nuget.org/v3/registration5-semver1/python/index.json'

function Get-NuGetPythonVersion {
    param([version] $Minimum)
    $index = Invoke-RestMethod -Uri "$script:NuGetFlat/index.json" -UseBasicParsing
    $best = $null
    foreach ($raw in $index.versions) {
        # Prereleases carry a suffix; a plain [version] cast rejects them for us.
        $parsed = $null
        if (-not [version]::TryParse($raw, [ref] $parsed)) { continue }
        # Same MAJOR.MINOR as the floor, so a future 3.14 does not arrive by surprise
        # on an installer whose guards were measured against 3.13.
        if ($parsed.Major -ne $Minimum.Major -or $parsed.Minor -ne $Minimum.Minor) { continue }
        if (-not $best -or $parsed -gt $best.Parsed) {
            $best = [pscustomobject]@{ Raw = $raw; Parsed = $parsed }
        }
    }
    return $best
}

function Get-NuGetAttestedHash {
    param([string] $Version)
    $index = Invoke-RestMethod -Uri $script:NuGetReg -UseBasicParsing
    foreach ($page in $index.items) {
        $items = $page.items
        if (-not $items) { $items = (Invoke-RestMethod -Uri $page.'@id' -UseBasicParsing).items }
        foreach ($item in $items) {
            if ($item.catalogEntry.version -ne $Version) { continue }
            $leaf = Invoke-RestMethod -Uri $item.catalogEntry.'@id' -UseBasicParsing
            if ($leaf.packageHashAlgorithm -ne 'SHA512') { return $null }
            return $leaf.packageHash
        }
    }
    return $null
}

function Install-PythonFromNuGet {
    param([string] $Destination)
    # PowerShell 5.1 can still default to TLS 1.0, which nuget.org refuses outright.
    try {
        [Net.ServicePointManager]::SecurityProtocol =
            [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    } catch { }

    Write-Step 'Fetching an x64 CPython from nuget.org (Python Software Foundation)'
    try {
        $version = Get-NuGetPythonVersion -Minimum $MinPython
    } catch {
        Write-Caution "Could not reach nuget.org: $($_.Exception.Message)"
        return $null
    }
    if (-not $version) {
        Write-Caution "nuget.org lists no $($MinPython.Major).$($MinPython.Minor).x CPython."
        return $null
    }
    Write-Note "Version $($version.Raw)"

    $attested = $null
    try { $attested = Get-NuGetAttestedHash -Version $version.Raw } catch { }
    if (-not $attested) {
        # Refusing here is the point: an unverifiable download is not a fallback, it
        # is a worse failure than the one we are trying to fix.
        Write-Caution 'nuget.org attested no SHA-512 for that version -- refusing to install unverified bytes.'
        return $null
    }

    $work = Join-Path ([IO.Path]::GetTempPath()) "oo-python-$([guid]::NewGuid().ToString('N'))"
    New-Item -ItemType Directory -Path $work -Force | Out-Null
    try {
        $pkg = Join-Path $work 'python.zip'
        Write-Note 'Downloading (about 15 MB)'
        $previous = $ProgressPreference
        $ProgressPreference = 'SilentlyContinue'   # the progress bar makes IWR ~10x slower
        try {
            Invoke-WebRequest -Uri "$script:NuGetFlat/$($version.Raw)/python.$($version.Raw).nupkg" `
                              -OutFile $pkg -UseBasicParsing
        } finally { $ProgressPreference = $previous }

        $actual = (Get-FileHash -Path $pkg -Algorithm SHA512).Hash
        $expect = [BitConverter]::ToString([Convert]::FromBase64String($attested)).Replace('-', '')
        if ($actual -ne $expect) {
            Write-Caution 'The download does not match the hash nuget.org attests for it. Refusing.'
            return $null
        }
        Write-Ok 'Verified against the publisher-attested SHA-512'

        if (Test-Path -LiteralPath $Destination) {
            Remove-Item -LiteralPath $Destination -Recurse -Force -ErrorAction SilentlyContinue
        }
        Expand-Archive -LiteralPath $pkg -DestinationPath $Destination -Force
        $exe = Join-Path $Destination 'tools\python.exe'
        if (-not (Test-Path -LiteralPath $exe)) {
            Write-Caution 'The package unpacked without a tools\python.exe -- its layout changed.'
            return $null
        }
        return $exe
    } catch {
        Write-Caution "The nuget.org download failed: $($_.Exception.Message)"
        return $null
    } finally {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# --------------------------------------------------------------------------- #
# Launchers
# --------------------------------------------------------------------------- #
# The bundled interpreter's home. A function, not two copies: -Uninstall needs it
# before section 2 ever runs, and two spellings of a path that must be removed is how
# an uninstall silently leaves several tens of MB behind.
function Get-VendoredRoot {
    if ($env:LOCALAPPDATA) { return Join-Path $env:LOCALAPPDATA 'Open-Omniscience\python-x64' }
    return Join-Path $HOME '.open-omniscience\python-x64'
}

function New-Shortcut {
    param([string] $ShortcutPath, [string] $Target, [string] $WorkingDirectory)
    $shell = New-Object -ComObject WScript.Shell
    try {
        $shortcut = $shell.CreateShortcut($ShortcutPath)
        $shortcut.TargetPath       = $Target
        $shortcut.WorkingDirectory = $WorkingDirectory
        $shortcut.Description      = "$AppName - local-first research desk (127.0.0.1 only)"
        $shortcut.Save()
    } finally {
        [void][Runtime.InteropServices.Marshal]::ReleaseComObject($shell)
    }
}

function Get-ShortcutPaths {
    $desktop   = [Environment]::GetFolderPath('Desktop')
    $startMenu = [Environment]::GetFolderPath('StartMenu')
    if ($startMenu) { $startMenu = Join-Path $startMenu 'Programs' }
    $paths = @()
    if ($desktop)   { $paths += (Join-Path $desktop   "$AppName.lnk") }
    if ($startMenu) { $paths += (Join-Path $startMenu "$AppName.lnk") }
    return $paths
}

# --------------------------------------------------------------------------- #
# Bounded removal (row 1305, the row 1289 one-disk rule)
# --------------------------------------------------------------------------- #
# -Uninstall removes a folder only on the volume it sits on. Kept, with the
# folders holding them, and named at the end with the reason: a junction, a
# volume mount point or any other name-surrogate reparse point, an entry on
# another volume, and one whose reparse tag or identity cannot be read. A
# symbolic link is removed as a link, never followed. A cloud placeholder, a
# deduplicated or a compressed file is an ordinary file (as R779). The identity
# read when the removal was offered is compared again just before it. The walk
# goes by path (PowerShell has no folder handles), and each folder is checked
# again just before it is listed.
$script:OoKept = New-Object System.Collections.Generic.List[object]
$script:OoFsReady = $false
$script:OoFsSource = @'
using System;
using System.Runtime.InteropServices;
public static class OoFs {
    // Pack = 4: FILETIME is two 32-bit halves, aligned to 4 as in the native structs (8 would shift every later field)
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode, Pack = 4)]
    public struct FindData {
        public uint Attributes; public long Created, Accessed, Written; public uint SizeHigh, SizeLow, Reserved0, Reserved1;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 14)] public string ShortName;
    }
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    public struct HandleInfo {
        public uint Attributes; public long Created, Accessed, Written; public uint Serial, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr FindFirstFileW(string name, out FindData data);
    [DllImport("kernel32.dll")] static extern bool FindClose(IntPtr h);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateFileW(string name, uint access, uint share, IntPtr sec, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)] static extern bool GetFileInformationByHandle(IntPtr h, out HandleInfo info);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr h);
    // The layout as marshalled, for the tests: WIN32_FIND_DATAW is 592 bytes with dwReserved0 at 36, BY_HANDLE_FILE_INFORMATION
    // 52 bytes with dwVolumeSerialNumber at 28 and nFileIndexLow at 48.
    public static string Layout() {
        return Marshal.SizeOf(typeof(FindData)) + "," + Marshal.OffsetOf(typeof(FindData), "Reserved0") + ","
            + Marshal.SizeOf(typeof(HandleInfo)) + "," + Marshal.OffsetOf(typeof(HandleInfo), "Serial") + ","
            + Marshal.OffsetOf(typeof(HandleInfo), "IndexLow");
    }
    // The reparse tag of the entry itself (0 when it is no reparse point), or -1 when it cannot be read.
    public static long Tag(string path) {
        FindData d;
        IntPtr h = FindFirstFileW(path, out d);
        if (h == new IntPtr(-1)) return -1;
        FindClose(h);
        if ((d.Attributes & 0x400) == 0) return 0;
        return d.Reserved0;
    }
    // "volume:index" of the entry itself, never through a link or junction (FILE_FLAG_OPEN_REPARSE_POINT), or null.
    public static string Ident(string path) {
        IntPtr h = CreateFileW(path, 0, 7, IntPtr.Zero, 3, 0x02000000 | 0x00200000, IntPtr.Zero);
        if (h == new IntPtr(-1)) return null;
        try {
            HandleInfo i;
            if (!GetFileInformationByHandle(h, out i)) return null;
            return i.Serial.ToString() + ":" + (((ulong)i.IndexHigh << 32) | i.IndexLow).ToString();
        } finally { CloseHandle(h); }
    }
}
'@
function Initialize-OoFs {   # once, at -Uninstall only (compiling the helper costs a second or two)
    if ($script:OoFsReady -or $env:OS -ne 'Windows_NT') { return }
    try {
        Add-Type -ErrorAction Stop -TypeDefinition $script:OoFsSource
        $script:OoFsReady = $true
    } catch {
        $script:OoFsReady = $false   # no identity or tag can be read: every reparse point but a symbolic link is kept
    }
}

function Add-OoKept {
    param([string] $Path, [string] $Why)
    $script:OoKept.Add([pscustomobject]@{ Path = $Path; Why = $Why })
}

# 'link' (removed as a link), 'dir', 'file', or 'keep:<why>'.
function Get-OoKind {
    param([IO.FileSystemInfo] $Item)
    try { $Item.Refresh(); $attr = $Item.Attributes } catch { return 'keep:unreadable' }
    if ([int]$attr -eq -1) { return 'gone' }
    if ($attr -band [IO.FileAttributes]::ReparsePoint) {
        if ($script:OoFsReady) {
            $tag = [OoFs]::Tag($Item.FullName)
            if ($tag -lt 0) { return 'keep:unreadable' }
            if ($tag -eq 2684354572) { return 'link' }   # IO_REPARSE_TAG_SYMLINK, 0xA000000C
            if ($tag -band 536870912) { return 'keep:reparse_point' }   # the name-surrogate bit, 0x20000000
            # not a name surrogate (a cloud placeholder, a deduplicated file): an ordinary entry
        } else {
            if ($Item.LinkType -eq 'SymbolicLink') { return 'link' }
            return 'keep:unreadable'
        }
    }
    if ($attr -band [IO.FileAttributes]::Directory) { return 'dir' }
    return 'file'
}

function Get-OoIdent {
    param([string] $Path)
    if (-not $script:OoFsReady) { return 'unknown' }   # no identity to read: none is compared (stated)
    return [OoFs]::Ident($Path)
}

# What the removal compares with later: 'absent', 'link', 'reparse' (kept), 'unreadable' or the entry's identity.
function Get-OoAskId {
    param([string] $Path)
    try { $attr = [IO.File]::GetAttributes($Path) }
    catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { return 'absent' }
    catch { return 'unreadable' }
    $item = if ($attr -band [IO.FileAttributes]::Directory) { [IO.DirectoryInfo]::new($Path) } else { [IO.FileInfo]::new($Path) }
    $kind = Get-OoKind $item
    if ($kind -eq 'link') { return 'link' }
    if ($kind -like 'keep:*') { return 'reparse' }   # a junction or mount point: kept whatever is asked
    $id = Get-OoIdent $Path
    if (-not $id) { return 'unreadable' }
    return $id
}

function Remove-OoLink {
    param([IO.FileSystemInfo] $Item)
    if ($Item -is [IO.DirectoryInfo] -and $env:OS -eq 'Windows_NT') { [IO.Directory]::Delete($Item.FullName, $false) }
    else { [IO.File]::Delete($Item.FullName) }
}

# Empties the folder $Dir; $Volume is the volume of the folder removed ('' when it cannot be read). $true when emptied.
function Remove-OoTree {
    param([string] $Dir, [string] $Volume)
    $clean = $true
    try { $entries = @(([IO.DirectoryInfo]::new($Dir)).EnumerateFileSystemInfos()) }
    catch { Add-OoKept $Dir 'unenterable'; return $false }
    foreach ($e in $entries) {
        $kind = Get-OoKind $e
        if ($kind -eq 'gone') { continue }
        if ($kind -like 'keep:*') { Add-OoKept $e.FullName $kind.Substring(5); $clean = $false; continue }
        try {
            if ($kind -eq 'link') { Remove-OoLink $e; continue }
            if ($kind -eq 'dir') {
                if ($Volume) {
                    $id = Get-OoIdent $e.FullName
                    if (-not $id) { Add-OoKept $e.FullName 'unreadable'; $clean = $false; continue }
                    if ($id -ne 'unknown' -and $id.Split(':')[0] -ne $Volume) { Add-OoKept $e.FullName 'other_device'; $clean = $false; continue }
                }
                # checked again just before it is listed: another entry under the name now is never entered
                if ((Get-OoKind $e) -ne 'dir') { Add-OoKept $e.FullName 'changed_since_asked'; $clean = $false; continue }
                if (Remove-OoTree $e.FullName $Volume) { [IO.Directory]::Delete($e.FullName, $false) } else { $clean = $false }
                continue
            }
            if ($e.Attributes -band [IO.FileAttributes]::ReadOnly) {
                $e.Attributes = $e.Attributes -band (-bnot [IO.FileAttributes]::ReadOnly)
            }
            [IO.File]::Delete($e.FullName)
        } catch {
            Add-OoKept $e.FullName 'could_not_remove'; $clean = $false
        }
    }
    return $clean
}

# Removes $Path under the rule above; $true when it went. -OwnTop: the folder the operator chose to delete (the data
# folder), whatever volume it is on; otherwise $Path itself is kept when it crosses from the folder holding it.
# -Want: what Get-OoAskId read when the removal was offered.
function Remove-OoBounded {
    param([string] $Path, [switch] $OwnTop, [string] $Want = '')
    try { $attr = [IO.File]::GetAttributes($Path) }
    catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] { return $true }
    catch { Add-OoKept $Path 'unreadable'; return $false }
    $item = if ($attr -band [IO.FileAttributes]::Directory) { [IO.DirectoryInfo]::new($Path) } else { [IO.FileInfo]::new($Path) }
    $kind = Get-OoKind $item
    if ($kind -eq 'gone') { return $true }
    if ($kind -eq 'link') {
        if ($Want -and $Want -ne 'link') { Add-OoKept $Path 'changed_since_asked'; return $false }
        try { Remove-OoLink $item; return $true } catch { Add-OoKept $Path 'could_not_remove'; return $false }
    }
    if ($Want -eq 'unreadable') { Add-OoKept $Path 'unreadable'; return $false }
    if ($Want -eq 'absent' -or $Want -eq 'link') { Add-OoKept $Path 'changed_since_asked'; return $false }
    if ($kind -like 'keep:*') { Add-OoKept $Path $kind.Substring(5); return $false }
    $id = Get-OoIdent $Path
    if (-not $id) { Add-OoKept $Path 'unreadable'; return $false }
    if ($Want -and $id -ne $Want) { Add-OoKept $Path 'changed_since_asked'; return $false }
    try {
        if ($kind -eq 'file') { [IO.File]::Delete($Path); return $true }
        $volume = if ($id -eq 'unknown') { '' } else { $id.Split(':')[0] }
        if (-not $OwnTop -and $volume) {
            $pid_ = Get-OoIdent ([IO.Path]::GetDirectoryName(([IO.Path]::GetFullPath($Path))))
            if (-not $pid_) { Add-OoKept $Path 'unreadable'; return $false }
            if ($pid_.Split(':')[0] -ne $volume) { Add-OoKept $Path 'other_device'; return $false }
        }
        if (Remove-OoTree $Path $volume) { [IO.Directory]::Delete($Path, $false) }
    } catch {
        Add-OoKept $Path 'could_not_remove'
    }
    try { [void][IO.File]::GetAttributes($Path); return $false } catch { return $true }
}

function Write-OoKept {
    if ($script:OoKept.Count -eq 0) { return }
    Write-Host ''
    Write-Caution 'Kept, so that nothing on another volume or behind a link or junction is touched:'
    foreach ($k in $script:OoKept) {
        $why = switch ($k.Why) {
            'other_device'        { 'on another volume' }
            'reparse_point'       { 'a junction, mount point or other link: never entered' }
            'unreadable'          { 'its identity could not be read' }
            'unenterable'         { 'it could not be opened' }
            'changed_since_asked' { 'another entry is there now than when you were asked' }
            default               { 'could not be removed' }
        }
        Write-Caution "  $($k.Path)  ($why)"
    }
    Write-Caution 'The folders holding them were kept too. Delete them yourself if they are yours to delete.'
}

# --------------------------------------------------------------------------- #
# Preflight
# --------------------------------------------------------------------------- #
if ($env:OS -ne 'Windows_NT') {
    Stop-WithError 'install.ps1 is the Windows installer.' @('On Linux/macOS use ./install.sh instead.')
}
if ($PSVersionTable.PSVersion.Major -lt 5) {
    Stop-WithError "PowerShell 5.1 or newer is required (found $($PSVersionTable.PSVersion))."
}

Write-Host ''
Write-Host "  $AppName - Windows installer" -ForegroundColor White
Write-Host '  ------------------------------------------------------------' -ForegroundColor DarkGray
Write-Host '  Install and boot are CI-proven on Windows. The test suite is' -ForegroundColor DarkGray
Write-Host '  NOT: its Windows lane hangs, and the UI has never been' -ForegroundColor DarkGray
Write-Host '  clicked through there. Treat anything past boot as unverified.' -ForegroundColor DarkGray
Write-Host ''

# Resolve the install location. When this script sits inside a checkout, that
# checkout is the target and nothing is cloned.
$scriptRoot = $PSScriptRoot
$inRepo     = $false
if ($scriptRoot -and (Test-Path -LiteralPath (Join-Path $scriptRoot 'pyproject.toml'))) {
    $inRepo = $true
}

if ($Path) {
    $target = $Path
} elseif ($inRepo) {
    $target = $scriptRoot
} else {
    $target = Join-Path $HOME 'Open-Omniscience'
}

# --------------------------------------------------------------------------- #
# --Uninstall
# --------------------------------------------------------------------------- #
# Row 1325: -Path may name any folder, and what is removed below is the app's only in the app's own folder: the installer's
# scripts, the app's code and its project file together say it is one.
function Test-OoAppFolder {
    param([string] $Folder)
    foreach ($f in @('install.ps1', 'install.sh', 'src/safety/uninstall.py', 'pyproject.toml')) {
        if (-not (Test-Path -LiteralPath (Join-Path $Folder $f) -PathType Leaf)) { return $false }
    }
    return [bool](Select-String -LiteralPath (Join-Path $Folder 'pyproject.toml') -Pattern '^name = "open-omniscience"\s*$' -Quiet)
}

# Rows 1324, 1333: which folder holds the data, answered by the app's own Python before anything is removed
# (src/safety/script_uninstall_data.py): state own | shared | link | missing | unresolved, path, why, and also (the other places that
# may hold the app's data). No answer, or one that cannot be read, is "unresolved": nothing is deleted.
function Get-OoDataFolder {
    param([string] $Folder)
    $none = [pscustomobject]@{ state = 'unresolved'; path = ''; why = "the app's own Python could not say"; also = @() }
    $py = Join-Path $Folder '.venv\Scripts\python.exe'
    $data = Join-Path $Folder 'data'
    if (Test-Path -LiteralPath $data) { $none.also = @($data) }
    if ($env:OO_DATA_DIR) { $none.also = @($none.also) + $env:OO_DATA_DIR }
    $envFile = Join-Path $Folder 'oo.env'
    if (Test-Path -LiteralPath $envFile) { $none.also = @($none.also) + "the folder named in $envFile, if it names one" }
    if (-not (Test-Path -LiteralPath $py)) { return $none }
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'   # Windows PowerShell turns a native stderr line into an error record
    Push-Location -LiteralPath $Folder
    try {
        $global:LASTEXITCODE = 0
        $out = @(& $py '-m' 'src.safety.script_uninstall_data' '--json' 2>$null)
        if ($LASTEXITCODE -ne 0 -or $out.Count -lt 1) { return $none }
        $got = $out[-1] | ConvertFrom-Json
        if ($got.state -notin @('own', 'shared', 'link', 'missing', 'unresolved')) { return $none }
        return $got
    } catch {
        return $none
    } finally {
        Pop-Location
        $ErrorActionPreference = $old
    }
}

function Write-OoDataFolder {   # where the data is and what this script will do about it, in words that claim no deletion
    param($Data)
    $where = $Data.path -replace '\p{Cc}', '?'   # for display: a character a terminal could act on is a "?"
    switch ($Data.state) {
        'own' {
            Write-Caution "Your corpus, signing keys and settings are in: $where"
            Write-Caution 'They are kept unless you type yes twice when asked at the end.'
        }
        'shared' {
            Write-Caution "Your data is in $where, which this script never deletes: $($Data.why)."
            Write-Caution "To remove only the app's files from it, stop here and use the uninstall inside the app, in Secure mode."
        }
        'link' {
            Write-Caution "Your data folder $where is a link or junction. The uninstall never follows it:"
            Write-Caution 'the folder it points to is kept; delete it yourself if you mean to.'
        }
        'missing' {
            $why = if ($Data.why) { " ($($Data.why))" } else { '' }
            Write-Caution "The data folder $where was not found$why. Nothing there will be deleted."
            Write-Caution 'If it is on a drive that is not connected, your data is still on that drive.'
        }
        default { Write-Caution "Where your data is could not be worked out ($($Data.why)), so no data will be deleted." }
    }
    if (@($Data.also).Count -gt 0) {
        Write-Caution 'These places may also hold data of the app. They are not deleted:'
        foreach ($p in @($Data.also)) { Write-Host "        $($p -replace '\p{Cc}', '?')" }
    }
}

# Row 1506: a library or data folder placed by hand inside the .venv would go with it. The first one found, or $null: a place
# Get-OoDataFolder named, or a library file by its name, so that it is found also when the app's Python could not answer.
function Get-OoDataInVenv {
    param([string] $Venv, $Data)
    if (-not (Test-Path -LiteralPath $Venv -PathType Container)) { return $null }
    $top = [System.IO.Path]::GetFullPath($Venv).TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
    foreach ($p in @($Data.path) + @($Data.also)) {
        if (-not $p) { continue }
        try { $full = [System.IO.Path]::GetFullPath([string] $p) } catch { continue }   # words, not a path
        if (($full + [System.IO.Path]::DirectorySeparatorChar).StartsWith($top, [System.StringComparison]::OrdinalIgnoreCase) -and
            (Test-Path -LiteralPath $full)) { return $full }
    }
    $found = Get-ChildItem -LiteralPath $Venv -Recurse -Force -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -in @('open_omniscience.db', 'custody_ed25519.pem', 'analytics.duckdb') } | Select-Object -First 1
    if ($found) { return $found.FullName }
    # A setting that names a place in a .venv is enough to keep it, whatever the library is called and whatever was answered above.
    if ("$env:OO_DATA_DIR $env:DATABASE_URL $env:OO_COLUMNAR_DIR" -like '*.venv*') {
        return "the place named in this terminal's own settings (OO_DATA_DIR, DATABASE_URL or OO_COLUMNAR_DIR)"
    }
    $envFile = Join-Path (Split-Path -Parent $Venv) 'oo.env'
    if ((Test-Path -LiteralPath $envFile) -and
        (Select-String -LiteralPath $envFile -Pattern '^[^#]*\.venv' -Quiet)) { return "the place named in $envFile" }
    return $null
}

if ($Uninstall) {
    $target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($target)
    Write-Step "Uninstalling from $target"
    if (-not (Test-OoAppFolder $target)) {
        Stop-WithError "$target is not a folder Open Omniscience was installed in. Nothing was removed." @(
            'Give the folder that holds install.ps1 and the src folder with -Path.'
        )
    }
    Initialize-OoFs
    $data = Get-OoDataFolder $target
    $dataWant = if ($data.state -eq 'own') { Get-OoAskId $data.path } else { 'absent' }   # which folder it is now, before any question
    Write-OoDataFolder $data
    $venvPath = Join-Path $target '.venv'
    $venvWant = Get-OoAskId $venvPath
    $venvData = if ($venvWant -in @('absent', 'link', 'reparse')) { $null } else { Get-OoDataInVenv $venvPath $data }
    $question = 'Remove the .venv and the shortcuts?'
    if ($venvData) {
        Write-Caution "The .venv is kept, because data of the app is inside it: $($venvData -replace '\p{Cc}', '?')"
        $question = 'Remove the shortcuts?'
    }
    if (-not (Confirm-Action -Question $question -DefaultYes $true)) {
        Write-Ok 'Stopped. Nothing was removed.'
        exit 0
    }
    if ($venvData) {
        Write-Caution 'The .venv was kept. When that data is moved or deleted, and no line of oo.env names a place in it any more, run this again to remove it.'
    } elseif ($venvWant -eq 'absent') {
        Write-Note 'No .venv to remove.'
    } elseif (Remove-OoBounded -Path $venvPath -Want $venvWant) {
        Write-Ok 'Removed .venv'
    } else {
        Write-Caution 'The .venv was not removed whole: what was kept is listed below.'
    }
    foreach ($lnk in (Get-ShortcutPaths)) {
        if (Test-Path -LiteralPath $lnk) {
            Remove-Item -LiteralPath $lnk -Force
            Write-Ok "Removed shortcut $lnk"
        }
    }
    # The bundled x64 interpreter lives outside the checkout and any other copy of the app on this account uses the same one, so
    # nothing here can show that it is this copy's to remove (row 1334): it is left, and named.
    $vendoredRoot = Get-VendoredRoot
    if ((Get-OoAskId $vendoredRoot) -ne 'absent') {
        Write-Note "Left in place, because another copy of the app may use it: the Python the installer downloaded, at $vendoredRoot"
        Write-Note 'If you have no other copy of the app, you can delete that folder yourself.'
    }
    if ($data.state -eq 'own' -and $dataWant -notin @('absent', 'link', 'reparse')) {
        $shown = $data.path -replace '\p{Cc}', '?'
        Write-Host ''
        Write-Caution "Your corpus, signing keys and settings are in: $shown"
        Write-Caution 'Deleting it is IRREVERSIBLE and there is no passphrase recovery.'
        if ((Confirm-DataDeletion 'Delete that data folder too?') -and
            (Confirm-DataDeletion "Are you sure? Permanently delete $shown ?")) {
            if (Remove-OoBounded -Path $data.path -OwnTop -Want $dataWant) {
                Write-Ok "Data deleted: $shown"
            } else {
                Write-Caution 'The data folder was not deleted whole: what was kept is listed below.'
            }
        } else {
            Write-Ok "Data kept at $shown"
            if ($Yes) { Write-Note '-Yes never deletes data. Run -Uninstall without it to be asked, or delete the folder yourself.' }
        }
    } else {
        Write-Caution 'No data was deleted. See above for where it is.'
    }
    Write-OoKept
    Write-Host ''
    Write-Host 'Uninstalled. The source checkout itself was left in place.' -ForegroundColor Green
    exit 0
}

# --------------------------------------------------------------------------- #
# --Check
# --------------------------------------------------------------------------- #
if ($Check) {
    $venvPython = Join-Path $target '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPython)) {
        Stop-WithError "No install found at $target." @('Run install.ps1 without -Check first.')
    }
    Push-Location -LiteralPath $target
    try {
        $doctor = Invoke-Native -File $venvPython -AllowFailure `
            -Arguments @('-m', 'src.api.main', 'doctor')
    } finally {
        Pop-Location
    }
    exit $doctor
}

# --------------------------------------------------------------------------- #
# 1. Git
# --------------------------------------------------------------------------- #
if (-not $inRepo) {
    if (-not (Test-HasCommand 'git')) {
        if ($NoPython) {
            Stop-WithError 'git is not installed (and -NoPython was given).' @('Install it from https://git-scm.com/download/win')
        }
        if (-not (Install-WingetPackage -Id 'Git.Git' -Label 'Git')) {
            Stop-WithError 'git is not installed and winget is unavailable.' @(
                'Install Git from https://git-scm.com/download/win, then re-run this script.'
            )
        }
        if (-not (Test-HasCommand 'git')) {
            Stop-WithError 'Git still is not resolvable after the winget install.' @(
                'Close this terminal, open a NEW one, and re-run install.ps1.'
            )
        }
    }
    Write-Ok "Git: $((& git --version) -join '')"
}

# --------------------------------------------------------------------------- #
# 2. Python 3.13
# --------------------------------------------------------------------------- #
Write-Step 'Looking for Python 3.13+'
Write-Note "Machine architecture: $($script:MachineArch)"
# Where a nuget-sourced interpreter lives, if we end up needing one. Set BEFORE the
# first Resolve-Python so a previous run's copy is found instead of re-downloaded.
#
# OUTSIDE the checkout, deliberately. It used to live in $target\.python-x64, which
# deadlocked every machine that needed it: section 2 created the folder, section 3
# then found $target non-empty and not a git checkout and refused -- and `git clone`
# declines a non-empty directory anyway, so the checkout could never appear. Deleting
# the folder did not help; the next run recreated it. An interpreter is also a
# MACHINE resource rather than a checkout one: this survives deleting the app folder
# (so the venv built on it does not break) and is shared by a second -Path checkout.
$script:VendoredRoot = Get-VendoredRoot
$script:VendoredPython = Join-Path $script:VendoredRoot 'tools\python.exe'

# Carry a copy left in the checkout by an earlier version over to the new home, so
# nobody re-downloads it -- and so the folder stops blocking the clone.
$legacyVendored = Join-Path $target '.python-x64'
if (Test-Path -LiteralPath $legacyVendored) {
    try {
        if (Test-Path -LiteralPath $script:VendoredPython) {
            Remove-Item -LiteralPath $legacyVendored -Recurse -Force -ErrorAction Stop
            Write-Note 'Removed a duplicate interpreter left inside the app folder.'
        } else {
            New-Item -ItemType Directory -Force -Path (Split-Path $script:VendoredRoot) | Out-Null
            Move-Item -LiteralPath $legacyVendored -Destination $script:VendoredRoot -ErrorAction Stop
            Write-Note "Moved the bundled interpreter out of the app folder to $($script:VendoredRoot)."
        }
    } catch {
        Write-Caution "Could not clear $legacyVendored -- $($_.Exception.Message)"
    }
}
# winget defaults to the machine's own architecture. On ARM64 that is the one whose
# wheels do not exist, so name x64 explicitly wherever x64 can run at all.
$pyArch = @()
if ($script:CanRunX64) { $pyArch = @('--architecture', 'x64') }

$python = Resolve-Python
if (-not $python -and $NoPython) {
    Stop-WithError 'No Python 3.13+ found (and -NoPython was given).' @(
        'Install it from https://www.python.org/downloads/ and re-run.'
    )
}

# THE LADDER. Each rung is tried only while we still lack a win-amd64 interpreter,
# and each is re-probed rather than trusted: winget's exit code is unreliable, so
# the capability check is the verdict (the same rule as everywhere else here).
if (-not $NoPython -and (-not $python -or $python.Platform -ne 'win-amd64')) {
    $why = if ($python) { "the Python found is $($python.Platform)" } else { 'no Python answered' }
    Write-Note "Need a win-amd64 interpreter -- $why."

    if ($script:CanRunX64) {
        # 1. winget, naming the architecture.
        Install-WingetPackage -Id 'Python.Python.3.13' -Label 'Python 3.13 (x64)' -Extra $pyArch | Out-Null
        $python = Resolve-Python
    }
    if (-not $python -or $python.Platform -ne 'win-amd64') {
        if ($script:CanRunX64) {
            # 2. winget again in USER scope. A machine-wide install can need an
            # elevation this session does not have, and leaves nothing behind when it
            # cannot finish; user scope is the one that completes unattended.
            Write-Caution 'Retrying the winget install in user scope.'
            Install-WingetPackage -Id 'Python.Python.3.13' -Label 'Python 3.13 (x64)' `
                                  -Extra ($pyArch + @('--scope', 'user')) | Out-Null
            $python = Resolve-Python
        }
    }
    if (-not $python -or $python.Platform -ne 'win-amd64') {
        if ($script:CanRunX64) {
            # 3. nuget.org. This is the rung that makes the install unattended on a
            # machine where winget declines -- it asks nobody for anything.
            $vendored = Install-PythonFromNuGet -Destination $script:VendoredRoot
            if ($vendored) {
                $found = Test-PythonCandidate -Command @($vendored)
                if ($found -and $found.Platform -eq 'win-amd64') { $python = $found }
            }
        }
    }
}

if (-not $python) {
    Show-PythonDiagnostics
    Stop-WithError 'No Python 3.13+ interpreter answers, and none could be installed.' @(
        'The probe above is the real evidence -- please include it in a bug report.',
        'Workaround: install Python 3.13 from https://www.python.org/downloads/',
        'ticking "Add python.exe to PATH", then re-run this script.'
    )
}
Write-Ok "Python $($python.Version) ($($python.Platform)) at $($python.Exe)"

if ($python.Platform -ne 'win-amd64' -and $AllowSourceBuilds) {
    # A machine that carries MSVC and Rust genuinely can build all three. Refusing it
    # would be a cage, so the escape exists -- it is just not the default, because
    # without that toolchain the build fails slowly and the fix is one download.
    Write-Caution "Proceeding on a $($python.Platform) interpreter because -AllowSourceBuilds was given."
    Write-Note 'cryptography, httptools and statsmodels will be COMPILED. This needs'
    Write-Note 'Visual Studio Build Tools (C++) and a Rust toolchain, and takes a while.'
} elseif ($python.Platform -ne 'win-amd64') {
    # Every rung failed. Say exactly what will happen and why we will not paper over
    # it, rather than letting pip discover it twenty minutes into a Rust build.
    Show-PythonDiagnostics
    if ($script:MachineArch -eq 'ARM64') {
        Stop-WithError "Only a $($python.Platform) interpreter is available, and this project cannot install on one." @(
            'cryptography (core), httptools (core, via uvicorn) and statsmodels have no',
            'win_arm64 wheel, so pip would compile them and stop at a missing MSVC/Rust',
            'toolchain. Pinning cryptography to the one ARM64 series that exists (46.0.3)',
            'is NOT done automatically: it carries 13 open advisories, and this app signs',
            'evidence -- installing that quietly would be security theatre.',
            '',
            'Fix, one download: https://www.python.org/downloads/windows/ ->',
            'Windows installer (64-bit), the file named -amd64.exe, NOT -arm64.exe.',
            'Tick "Add python.exe to PATH", then re-run this script.',
            '',
            'Or, if this machine HAS Visual Studio Build Tools and Rust, re-run with',
            '-AllowSourceBuilds to compile them here.'
        )
    }
    Stop-WithError "Only a $($python.Platform) interpreter is available, and this project cannot install on one." @(
        'cryptography publishes no 32-bit Windows wheel at all, so the core dependency',
        'set cannot be installed on a 32-bit-only Windows. This is a real limit, not a',
        'configuration problem -- 64-bit Windows is required.'
    )
}

# --------------------------------------------------------------------------- #
# 3. Source
# --------------------------------------------------------------------------- #
if ($inRepo) {
    Write-Ok "Using the checkout this script lives in: $target"
} elseif (Test-Path -LiteralPath (Join-Path $target '.git')) {
    Write-Step "Updating the existing checkout at $target"
    # A failed pull must not abort an otherwise fine install (offline, local commits).
    $code = Invoke-Native -File 'git' -AllowFailure -Arguments @('-C', $target, 'pull', '--ff-only')
    if ($code -ne 0) { Write-Caution 'Could not fast-forward; continuing with the checkout as-is.' }
} else {
    if ((Test-Path -LiteralPath $target) -and (Get-ChildItem -LiteralPath $target -Force | Select-Object -First 1)) {
        Stop-WithError "$target already exists and is not empty (and is not a git checkout)." @(
            'Pass -Path <somewhere-else>, or move that folder aside.'
        )
    }
    Write-Step "Cloning into $target"
    $cloneArgs = @('clone', '--depth', '1')
    if ($Ref) { $cloneArgs += @('--branch', $Ref) }
    $cloneArgs += @($RepoUrl, $target)
    Invoke-Native -File 'git' -Arguments $cloneArgs | Out-Null
    Write-Ok 'Cloned.'
}

if (-not (Test-Path -LiteralPath (Join-Path $target 'pyproject.toml'))) {
    Stop-WithError "$target does not look like the Open Omniscience repository."
}

# --------------------------------------------------------------------------- #
# 4. Virtual environment
# --------------------------------------------------------------------------- #
$venv       = Join-Path $target '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'

# A .venv is DERIVED from whichever interpreter created it, and it keeps that
# interpreter's version and wheel platform for life -- so reusing one built by a
# different Python silently defeats everything section 2 just did. On the field
# machine that reported this, the ARM64 ladder resolved a win-amd64 interpreter and
# said so, the .venv left by the previous run was still win-arm64, pip went looking
# for win_arm64 wheels that do not exist, and three packages fell back to source
# builds that need a C compiler. The installer's own output read
# "ok  Python 3.13 (win-amd64)" four lines above the failure. Existence is not a
# match: probe the venv's OWN interpreter and rebuild when it disagrees.
$reuseVenv = $false
if (Test-Path -LiteralPath $venvPython) {
    $existingVenv = Test-PythonCandidate -Command @($venvPython)
    if (-not $existingVenv) {
        $venvMismatch = 'it does not run -- the interpreter it was built from is gone or broken'
    } elseif ($existingVenv.Platform -ne $python.Platform) {
        $venvMismatch = "it is $($existingVenv.Platform) and this install needs $($python.Platform)"
    } elseif ($existingVenv.Version -ne $python.Version) {
        $venvMismatch = "it is Python $($existingVenv.Version) and this install uses Python $($python.Version)"
    } else {
        $venvMismatch = $null
        $reuseVenv    = $true
    }

    if (-not $reuseVenv) {
        # Not prompted on purpose. A .venv holds nothing of the app's own making that is the user's -- it is rebuilt by the
        # very pip step that runs next -- and under `irm | iex` stdin is redirected, so
        # a prompt would answer itself. Say what is happening instead.
        # Row 1506: unless somebody put a library or a data folder in it by hand.
        $full = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($target)
        $venvData = Get-OoDataInVenv (Join-Path $full '.venv') (Get-OoDataFolder $full)
        if ($venvData) {
            Stop-WithError "The .venv must be replaced ($venvMismatch), and data of the app is inside it: $($venvData -replace '\p{Cc}', '?')" @(
                'Nothing was removed. Move that data out of the .venv folder, then re-run.'
            )
        }
        Write-Caution "Replacing .venv: $venvMismatch."
        Write-Note 'Nothing of yours is in there; pip rebuilds it in the next step.'
        try {
            Remove-Item -LiteralPath $venv -Recurse -Force -ErrorAction Stop
        } catch {
            Stop-WithError "Could not remove $venv -- $($_.Exception.Message)" @(
                'Close anything running from that folder (the app, an editor, a terminal), then re-run.',
                'Continuing would install into a virtual environment that cannot take the right wheels.'
            )
        }
    }
}

if ($reuseVenv) {
    Write-Ok "Reusing the existing .venv (Python $($python.Version), $($python.Platform))"
} else {
    Write-Step 'Creating the virtual environment (.venv)'
    Invoke-Native -File $python.Exe -Arguments @('-m', 'venv', $venv) | Out-Null
}
if (-not (Test-Path -LiteralPath $venvPython)) {
    Stop-WithError "The virtual environment was not created at $venv."
}

# Everything below calls .venv\Scripts\python.exe by full path on purpose: activating
# a venv needs Activate.ps1, which a default Windows execution policy blocks. Not
# activating sidesteps that entire class of failure.

# --------------------------------------------------------------------------- #
# 5. Dependencies
# --------------------------------------------------------------------------- #
Push-Location -LiteralPath $target
# pip sends each host it contacts a login saved for it in .netrc or _netrc. This installer sends none: a package mirror that needs a
# login takes it from its address in your own pip settings. Put back below, since `irm | iex` runs in your own window.
$savedNetrc = $env:NETRC
$env:NETRC = 'nul'
try {
    Write-Step 'Upgrading pip'
    Invoke-Native -File $venvPython -Arguments @(
        '-m', 'pip', 'install', '--upgrade', 'pip', '--disable-pip-version-check', '--quiet'
    ) | Out-Null

    $requested = $Extras.Trim()
    Write-Step "Installing Open Omniscience with extras: $requested"
    Write-Note 'First run downloads a few hundred MB; expect several minutes.'

    $spec = ".[$requested]"
    if ([string]::IsNullOrWhiteSpace($requested)) { $spec = '.' }

    $code = Invoke-Native -File $venvPython -AllowFailure -Arguments @(
        '-m', 'pip', 'install', '-e', $spec, '--disable-pip-version-check'
    )
    if ($code -ne 0) {
        # Degrade loudly: name what failed, retry with the set CI actually proves on
        # Windows, and never present the reduced install as the requested one.
        Write-Host ''
        Write-Caution "Installing extras '$requested' failed (pip exit code $code)."
        Write-Caution "Retrying with the Windows CI-proven set: '$ProvenExtras'."
        Write-Caution 'Features from the dropped extras will be unavailable.'
        Write-Host ''
        Invoke-Native -File $venvPython -Arguments @(
            '-m', 'pip', 'install', '-e', ".[$ProvenExtras]", '--disable-pip-version-check'
        ) | Out-Null
        $installedExtras = $ProvenExtras
    } else {
        $installedExtras = $requested
    }
    $env:NETRC = $savedNetrc
    Write-Ok "Installed (extras: $installedExtras)"

    # ----------------------------------------------------------------------- #
    # 6. Verify -- the same import CI's Windows "Boot check" step runs. An install
    #    that cannot import the app is a failed install, however clean pip looked.
    # ----------------------------------------------------------------------- #
    Write-Step 'Verifying the install (importing the app)'
    $bootCheck = 'from src.api.main import app; print(sum(1 for _ in app.routes))'
    $routes = & $venvPython '-c' $bootCheck 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Host ($routes | Out-String) -ForegroundColor DarkGray
        Stop-WithError 'The app failed to import, so the install is not usable.' @(
            'The output above is the real error; please include it in a bug report.'
        )
    }
    $routeLine = $routes | Select-Object -Last 1
    if ($null -eq $routeLine) { $routeLine = '?' }
    Write-Ok "App imports cleanly ($($routeLine.ToString().Trim()) routes)"
} finally {
    $env:NETRC = $savedNetrc
    Pop-Location
}

# --------------------------------------------------------------------------- #
# 7. Launcher
# --------------------------------------------------------------------------- #
$launchCmd = Join-Path $target 'scripts\launch.cmd'
if (-not $NoLauncher) {
    if (Test-Path -LiteralPath $launchCmd) {
        Write-Step 'Creating launchers'
        foreach ($lnk in (Get-ShortcutPaths)) {
            try {
                New-Shortcut -ShortcutPath $lnk -Target $launchCmd -WorkingDirectory $target
                Write-Ok "Shortcut: $lnk"
            } catch {
                Write-Caution "Could not create $lnk ($($_.Exception.Message))"
            }
        }
    } else {
        Write-Caution "scripts\launch.cmd is missing; skipping the shortcuts."
    }
}

# --------------------------------------------------------------------------- #
# Done
# --------------------------------------------------------------------------- #
$dataDir = Join-Path $target 'data'
Write-Host ''
Write-Host '  ------------------------------------------------------------' -ForegroundColor DarkGray
Write-Host "  $AppName is installed." -ForegroundColor Green
Write-Host '  ------------------------------------------------------------' -ForegroundColor DarkGray
Write-Host ''
Write-Host '  Start it:' -ForegroundColor White
if (-not $NoLauncher) {
    Write-Host "    - double-click the `"$AppName`" icon on your Desktop, or" -ForegroundColor Gray
}
Write-Host "    - run: $launchCmd" -ForegroundColor Gray
Write-Host '    - then open http://127.0.0.1:8000' -ForegroundColor Gray
Write-Host ''
Write-Host '  First launch walks you through: language -> accept the legal terms' -ForegroundColor White
Write-Host '  -> create your corpus passphrase.' -ForegroundColor White
Write-Host ''
Write-Host '  The passphrase has NO RECOVERY. The corpus is encrypted at rest and' -ForegroundColor Yellow
Write-Host '  a lost passphrase cannot be recovered by anyone, including us.' -ForegroundColor Yellow
Write-Host ''
Write-Host '  The app boots OFFLINE (airplane mode) by design. Nothing is fetched' -ForegroundColor White
Write-Host '  until you switch it online, which passes one consent popup.' -ForegroundColor White
Write-Host ''
Write-Host "  Your data lives in: $dataDir" -ForegroundColor White
Write-Host '  (Set OO_DATA_DIR to put it on another drive.)' -ForegroundColor Gray
Write-Host ''
Write-Host '  Health check:  powershell -ExecutionPolicy Bypass -File install.ps1 -Check' -ForegroundColor Gray
Write-Host '  Remove:        powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall' -ForegroundColor Gray
Write-Host ''
