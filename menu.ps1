# The Python-only launcher for Windows (PowerShell 5.1 and 7): sets the tool up if it is not set up, checks the
# keys, opens the menu. A key the check refuses (wrong, or without read permission) is asked for again, as often as it
# takes. Step for step the same as the bash `menu` beside it. Double-click menu.cmd, or run .\menu.ps1.
Set-StrictMode -Version 2
$ErrorActionPreference = 'Continue'
Set-Location -LiteralPath $PSScriptRoot

function Say([string]$text) { Write-Host ''; Write-Host "  $text" }

# Windows PowerShell 5.1 has no $IsWindows; there it is always Windows.
$onWindows = $true
if (Test-Path Variable:IsWindows) { $onWindows = $IsWindows }

function VenvPython {
    if ($onWindows) { return (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') }
    return (Join-Path $PSScriptRoot '.venv/bin/python3')
}

# A system Python 3 as @(command, args...): py -3, then python, then python3. The Microsoft Store's python.exe
# (under WindowsApps) is a stub that prints a message and exits without running anything, so it is skipped.
function FindPython {
    foreach ($try in @('py -3', 'python', 'python3')) {
        $t = @($try -split ' ')
        $cmd = Get-Command $t[0] -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -eq $cmd) { continue }
        if ($cmd.Source -like '*\WindowsApps\*') { continue }
        $rest = @()
        if ($t.Count -gt 1) { $rest = $t[1..($t.Count - 1)] }
        & $cmd.Source @rest -c 'import sys; sys.exit(sys.version_info[0] != 3)' *> $null
        if ($LASTEXITCODE -eq 0) { return ,(@($cmd.Source) + $rest) }
    }
    return $null
}

function Probe([string]$py) {
    if (-not (Test-Path -LiteralPath $py)) { return $false }
    & $py -c 'import reportlab, pikepdf, PIL, fastapi, uvicorn, curses' *> $null
    return ($LASTEXITCODE -eq 0)
}

# Read-Host on a closed or exhausted input returns $null; that is "no answer left".
function Ask([string]$prompt) {
    try { return (Read-Host -Prompt $prompt) } catch { return $null }
}

# AskKeys [account]: asks for the account id (Enter keeps it) and the read key, and writes them into .env, keeping
# every other line of it. Returns $false when there is no answer left to read.
function AskKeys([string]$current) {
    Say 'Account id: it is the accountId= value in any Autonomous address.'
    if ($current) {
        $acct = Ask "  Account id [Enter keeps $current]"
        if ($null -eq $acct) { return $false }
        if ($acct -eq '') { $acct = $current }
    } else {
        $acct = Ask '  Account id'
        if ($null -eq $acct) { return $false }
    }
    Say 'Read key: from Applitools, API key settings. It must have READ permission.'
    try { $secure = Read-Host -Prompt '  Read key (typing is hidden)' -AsSecureString } catch { return $false }
    if ($null -eq $secure) { return $false }
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $rkey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

    $path = Join-Path $PSScriptRoot '.env'
    $keep = @()
    if (Test-Path -LiteralPath $path) {
        $keep = @([IO.File]::ReadAllLines($path) | Where-Object {
            -not ($_ -match '^﻿?APPLITOOLS_API_KEY=' -or $_ -match '^﻿?APPLITOOLS_ACCOUNT_ID=') })
    }
    $lines = $keep + @("APPLITOOLS_API_KEY=$rkey", "APPLITOOLS_ACCOUNT_ID=$acct")
    $text = ($lines -join "`n") + "`n"
    $tmp = "$path.new"
    [IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $tmp -Destination $path -Force
    return $true
}

function EnvValue([string]$name) {
    $path = Join-Path $PSScriptRoot '.env'
    if (-not (Test-Path -LiteralPath $path)) { return '' }
    $value = ''
    foreach ($line in [IO.File]::ReadAllLines($path)) {
        if ($line -match "^﻿?$name=(.*)$") { $value = $Matches[1] }
    }
    return $value
}

# Windows consoles default to cp1252; the records' words are UTF-8.
$env:PYTHONUTF8 = '1'

$py = VenvPython
if (-not (Probe $py)) {
    Say 'First run on this machine: setting up (a minute) ...'
    $sys = FindPython
    if ($null -eq $sys) {
        Say 'Python 3 is not installed. Install Python 3 from python.org (tick "Add python.exe to PATH"), then run this again.'
        exit 1
    }
    $exe = $sys[0]
    $rest = @()
    if ($sys.Count -gt 1) { $rest = $sys[1..($sys.Count - 1)] }
    & $exe @rest -m venv .venv
    $ok = ($LASTEXITCODE -eq 0)
    if ($ok) {
        $py = VenvPython
        & $py -m pip install -q -r requirements.txt
        $ok = ($LASTEXITCODE -eq 0)
    }
    if (-not $ok) { Say 'Setup failed; the lines above say why.'; exit 1 }
}

if ((EnvValue 'APPLITOOLS_API_KEY') -eq '') {
    Say 'Applitools keys are not set up yet. I will ask for them once.'
    if (-not (AskKeys '')) { Say 'No keys were entered. Run this again to set them up.'; exit 1 }
}

# The shell's own Applitools keys would shadow .env and make the check lie.
foreach ($name in @('Env:APPLITOOLS_API_KEY', 'Env:APPLITOOLS_READ_KEY', 'Env:APPLITOOLS_WRITE_KEY', 'Env:APPLITOOLS_ACCOUNT_ID')) {
    Remove-Item -Path $name -ErrorAction SilentlyContinue
}

$keyFail = '^ *FAIL +(key|APPLITOOLS_API_KEY|APPLITOOLS_ACCOUNT_ID)( |$)'
$envFail = '^ *FAIL +(python|packages)( |$)'
while ($true) {
    $log = @(& $py src/report.py --check 2>&1 | ForEach-Object { "$_" })
    $check = $LASTEXITCODE
    if ($check -eq 0) { break }
    $log | Where-Object { $_ -notmatch '^Setup is not complete' } | ForEach-Object { Write-Host $_ }  # this launcher says what happens next, once
    # Offer the keys again only when the keys are what failed: python and packages are not fixed by typing a key.
    $keysFailed = @($log | Where-Object { $_ -match $keyFail }).Count -gt 0
    $envFailed = @($log | Where-Object { $_ -match $envFail }).Count -gt 0
    if ($check -eq 1 -and $keysFailed -and -not $envFailed) {
        Say 'Applitools did not accept these keys (the FAIL line above says why).'
        $again = Ask '  Type the account id and read key again? [Y/n]'
        if ($null -eq $again) { $again = 'n' }
        if ($again -notmatch '^[nN]') {
            if (AskKeys (EnvValue 'APPLITOOLS_ACCOUNT_ID')) { continue }
        }
    }
    Say 'Setup is not complete. Fix the FAIL line above (QUICKSTART.md, "When it goes wrong"), then run this again.'
    exit 1
}

& $py src/menu.py @args
exit $LASTEXITCODE
