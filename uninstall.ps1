# Playover uninstaller.
# Everything the app downloads lives in its own folder (Python, libraries, models, songs, caches),
# so uninstalling is: close the app, remove the shortcuts, delete the folder. It also offers to
# clean up what older versions left in the user profile, and Windows firewall rules for the app.
param([Parameter(Mandatory = $true)][string]$AppDir)
$ErrorActionPreference = 'SilentlyContinue'
$AppDir = (Resolve-Path -LiteralPath $AppDir).Path.TrimEnd('\')
$Prefix = $AppDir + '\'      # so C:\Apps\Stem doesn't also match C:\Apps\StemOther

function Size-Of($paths) {
    $sum = 0
    foreach ($p in $paths) { if (Test-Path -LiteralPath $p) { $sum += (Get-ChildItem -LiteralPath $p -Recurse -Force -File | Measure-Object Length -Sum).Sum } }
    return $sum
}
function Fmt($bytes) { if ($bytes -ge 1GB) { '{0:N1} GB' -f ($bytes / 1GB) } else { '{0:N0} MB' -f ($bytes / 1MB) } }
function Ask($q) {
    while ($true) {
        $a = (Read-Host "$q [Y/N]").Trim().ToUpper()
        if ($a -in 'Y', 'YES') { return $true }
        if ($a -in 'N', 'NO') { return $false }
        Write-Host '  Please type Y or N (check that the keyboard is set to English).' -ForegroundColor Yellow
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $AppDir 'app.py'))) {
    Write-Host "This doesn't look like a Playover folder: $AppDir" -ForegroundColor Red
    Read-Host 'Press Enter to close'; exit 1
}

Clear-Host
Write-Host ''
Write-Host '===== Uninstall Playover =====' -ForegroundColor Cyan
Write-Host ''
Write-Host "Folder: $AppDir"
Write-Host ('Size:   ' + (Fmt (Size-Of @($AppDir))) + '  (program, Python, AI models and your songs)')
Write-Host ''
if (-not (Ask 'Remove Playover from this computer?')) { exit 0 }

# --- your songs -----------------------------------------------------------------------------
$lib = Join-Path $AppDir 'library'
$keepTo = $null
$songs = @(Get-ChildItem -LiteralPath $lib -Directory | Where-Object { $_.Name -notlike '_*' })
if ($songs.Count -gt 0) {
    Write-Host ''
    Write-Host ("Your library has {0} song(s), {1}: separated stems, takes and lyrics." -f $songs.Count, (Fmt (Size-Of @($lib))))
    if (Ask 'Keep them? (they will be moved to your user folder)') {
        $keepTo = Join-Path $env:USERPROFILE 'Playover library'     # not Documents: that is often synced to OneDrive
        $n = 2; $base = $keepTo
        while (Test-Path -LiteralPath $keepTo) { $keepTo = "$base ($n)"; $n++ }
    }
}

# --- close the app ----------------------------------------------------------------------------
Write-Host ''
Write-Host 'Closing Playover...'
Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($Prefix, 'OrdinalIgnoreCase') } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Seconds 1

if ($keepTo) {
    Move-Item -LiteralPath $lib -Destination $keepTo
    foreach ($f in 'settings.json', 'setlists.json') { $p = Join-Path $AppDir $f; if (Test-Path -LiteralPath $p) { Copy-Item -LiteralPath $p -Destination $keepTo } }
    Remove-Item -LiteralPath (Join-Path $keepTo '_previews') -Recurse -Force
    Write-Host "Your songs were moved to: $keepTo" -ForegroundColor Green
}

# --- shortcuts ----------------------------------------------------------------------------------
Write-Host 'Removing shortcuts...'
foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {
    Remove-Item -LiteralPath (Join-Path $dir 'Playover.lnk') -Force
    Remove-Item -LiteralPath (Join-Path $dir 'Stem Studio.lnk') -Force      # the old name
}

# --- firewall rules Windows created when the phone remote was first turned on -------------------
$fw = @(Get-NetFirewallApplicationFilter | Where-Object { $_.Program -and $_.Program.StartsWith($Prefix, 'OrdinalIgnoreCase') })
if ($fw.Count -gt 0) {
    Write-Host 'Removing the firewall rules for the phone remote (Windows will ask for permission)...'
    $cmd = "Get-NetFirewallApplicationFilter | Where-Object { `$_.Program -and `$_.Program.StartsWith('$($Prefix.Replace("'", "''"))', 'OrdinalIgnoreCase') } | Get-NetFirewallRule | Remove-NetFirewallRule"
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($cmd))
    Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList '-NoProfile', '-EncodedCommand', $enc
}

# --- leftovers from older versions (they downloaded into the user profile) ---------------------
$home_ = $env:USERPROFILE
$legacy = [ordered]@{
    "$env:LOCALAPPDATA\uv\cache"          = 'download cache of the uv tool'
    "$env:APPDATA\uv\python"              = 'Python installed by the uv tool'
    "$home_\.cache\torch\hub\checkpoints" = 'Demucs AI models'
    "$home_\.cache\whisper"               = 'Whisper (lyrics) models'
    "$home_\.local\bin\uv.exe"            = 'the uv tool'
}
$found = @($legacy.Keys | Where-Object { Test-Path -LiteralPath $_ })
if ($found.Count -gt 0) {
    Write-Host ''
    Write-Host 'Older versions of Playover also downloaded these into your user folder:'
    foreach ($p in $found) { Write-Host ("  {0,-48} {1,9}   {2}" -f $p, (Fmt (Size-Of @($p))), $legacy[$p]) }
    Write-Host '  If you use uv, Demucs or Whisper in other programs, they use these too and will download them again.' -ForegroundColor DarkGray
    if (Ask 'Remove them as well?') {
        foreach ($p in $found) { Remove-Item -LiteralPath $p -Recurse -Force }
        Remove-Item -LiteralPath "$home_\.local\bin\uvx.exe", "$home_\.local\bin\uvw.exe" -Force
        # tidy empty parent folders
        foreach ($d in "$env:LOCALAPPDATA\uv", "$env:APPDATA\uv", "$home_\.cache\torch\hub", "$home_\.cache\torch", "$home_\.cache", "$home_\.local\bin", "$home_\.local") {
            if ((Test-Path -LiteralPath $d) -and -not (Get-ChildItem -LiteralPath $d -Force)) { Remove-Item -LiteralPath $d -Force }
        }
        # the uv installer added its folder to the user PATH
        if (-not (Test-Path -LiteralPath "$home_\.local\bin")) {
            $path = [Environment]::GetEnvironmentVariable('Path', 'User')
            $new = ($path -split ';' | Where-Object { $_ -and $_.TrimEnd('\') -ne "$home_\.local\bin" }) -join ';'
            if ($new -ne $path) { [Environment]::SetEnvironmentVariable('Path', $new, 'User') }
        }
    }
}

# --- the folder itself: deleted a moment after this window closes ------------------------------Write-Host ''
Write-Host 'Playover was removed. Its folder is deleted when you close this window.' -ForegroundColor Green
if ($keepTo) { Write-Host "Your songs are in: $keepTo" }
Write-Host ''
Read-Host 'Press Enter to close'
Start-Process cmd -WindowStyle Hidden -ArgumentList '/c', "timeout /t 2 /nobreak >nul & rmdir /s /q `"$AppDir`""
