# Installs a Playover update. Started by the app (Help > About > Update) from the new version's
# extracted folder, after the app has verified the download's SHA-256.
#  1. waits for the app to close
#  2. backs up the program files it is about to replace
#  3. copies the new program files over - the songs, settings, Python environment and models stay as they are
#  4. installs any new libraries the new version needs
#  5. starts Playover again
# If anything fails, the backed-up files are put back and the old version keeps working.
param(
    [Parameter(Mandatory = $true)][string]$AppDir,
    [Parameter(Mandatory = $true)][string]$NewDir,
    [int]$WaitPid = 0
)
$ErrorActionPreference = 'Stop'
$Host.UI.RawUI.WindowTitle = 'Playover - Updating'
$AppDir = [IO.Path]::GetFullPath($AppDir).TrimEnd('\')
$NewDir = [IO.Path]::GetFullPath($NewDir).TrimEnd('\')
$backup = Join-Path $AppDir '.cache\update\backup'

# never touched: the user's data and everything install.bat downloaded
$keep = @('library', '.venv', '.python', '.tools', '.cache', 'models', 'bin',
          'settings.json', 'setlists.json', 'app.log', '.onedrive-ok', '.git')

function Done($ok) {
    if (-not $ok) {
        Write-Host ''
        Read-Host 'Press Enter to close'
    }
    exit $(if ($ok) { 0 } else { 1 })
}

Write-Host ''
Write-Host '===== Updating Playover =====' -ForegroundColor Cyan

if ($WaitPid) {
    Write-Host 'Waiting for Playover to close...'
    try { Wait-Process -Id $WaitPid -Timeout 30 -ErrorAction SilentlyContinue } catch {}
    Start-Sleep -Milliseconds 500
}

if (-not (Test-Path -LiteralPath (Join-Path $NewDir 'app.py')) -or -not (Test-Path -LiteralPath (Join-Path $AppDir 'app.py'))) {
    Write-Host 'The update files are missing - nothing was changed.' -ForegroundColor Red
    Done $false
}

$files = Get-ChildItem -LiteralPath $NewDir -Recurse -File | Where-Object {
    $rel = $_.FullName.Substring($NewDir.Length + 1)
    $top = $rel.Split('\')[0]
    $keep -notcontains $top
}
$oldReq = Join-Path $AppDir 'requirements.txt'
$reqBefore = if (Test-Path -LiteralPath $oldReq) { Get-Content -LiteralPath $oldReq -Raw } else { '' }

# back up, then copy
Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
$copied = @()
try {
    foreach ($f in $files) {
        $rel = $f.FullName.Substring($NewDir.Length + 1)
        $dst = Join-Path $AppDir $rel
        if (Test-Path -LiteralPath $dst) {
            $b = Join-Path $backup $rel
            New-Item -ItemType Directory -Force -Path (Split-Path $b) | Out-Null
            Copy-Item -LiteralPath $dst -Destination $b -Force
        }
        New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
        Copy-Item -LiteralPath $f.FullName -Destination $dst -Force
        $copied += $rel
    }
    Write-Host ("Updated {0} files." -f $copied.Count)
} catch {
    Write-Host "Copying failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host 'Putting the previous version back...'
    foreach ($rel in $copied) {
        $b = Join-Path $backup $rel
        $dst = Join-Path $AppDir $rel
        if (Test-Path -LiteralPath $b) { Copy-Item -LiteralPath $b -Destination $dst -Force -ErrorAction SilentlyContinue }
        else { Remove-Item -LiteralPath $dst -Force -ErrorAction SilentlyContinue }
    }
    Write-Host 'The previous version was restored. You can try again later, or download the update from GitHub.'
    Done $false
}

# new libraries? (only what's missing is downloaded)
$reqAfter = Get-Content -LiteralPath $oldReq -Raw -ErrorAction SilentlyContinue
$uv = Join-Path $AppDir '.tools\uv.exe'
$py = Join-Path $AppDir '.venv\Scripts\python.exe'
if ($reqAfter -ne $reqBefore -and (Test-Path -LiteralPath $uv) -and (Test-Path -LiteralPath $py)) {
    Write-Host 'Installing new libraries...'
    $env:UV_CACHE_DIR = Join-Path $AppDir '.cache\uv'
    $env:UV_PYTHON_INSTALL_DIR = Join-Path $AppDir '.python'
    $env:UV_NO_CONFIG = '1'
    & $uv pip install --python $py -r $oldReq
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Some libraries could not be installed. Run install.bat to finish the update.' -ForegroundColor Yellow
    }
    & $uv cache clean 2>$null | Out-Null
}

# clear the "downloaded from the internet" mark from the new scripts
Get-ChildItem -LiteralPath $AppDir -File -ErrorAction SilentlyContinue | Unblock-File -ErrorAction SilentlyContinue

Write-Host 'Starting Playover...' -ForegroundColor Green
$pyw = Join-Path $AppDir '.venv\Scripts\pythonw.exe'
if (Test-Path -LiteralPath $pyw) {
    Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $AppDir 'app.py') + '"') -WorkingDirectory $AppDir
} else {
    Start-Process -FilePath (Join-Path $AppDir 'run.bat') -WorkingDirectory $AppDir
}
Start-Sleep -Seconds 2
Done $true
