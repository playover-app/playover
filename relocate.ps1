# Keeps Playover's shortcuts and settings pointing at the right place after its folder is moved.
# Called by run.bat and install.bat whenever the folder isn't where it was last time.
#  - .venv\pyvenv.cfg holds the full path of the Python that lives in .python: point it at the new place
#  - the Desktop / Start menu shortcuts point at the old place: make them again (only those that exist)
param([Parameter(Mandatory = $true)][string]$AppDir)
$ErrorActionPreference = 'SilentlyContinue'
$AppDir = [IO.Path]::GetFullPath($AppDir).TrimEnd('\')
$utf8 = New-Object System.Text.UTF8Encoding($false)

$cfg = Join-Path $AppDir '.venv\pyvenv.cfg'
if (Test-Path -LiteralPath $cfg) {
    $lines = [IO.File]::ReadAllLines($cfg, $utf8)
    $changed = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match '^\s*(home|base-prefix|base-executable)\s*=\s*(.+?)\s*$') {
            $key, $old = $Matches[1], $Matches[2]
            $at = $old.IndexOf('\.python\', [StringComparison]::OrdinalIgnoreCase)
            if ($at -ge 0) {
                $new = $AppDir + $old.Substring($at)
                if ($new -ne $old) { $lines[$i] = "$key = $new"; $changed = $true }
            }
        }
    }
    if ($changed) {
        [IO.File]::WriteAllLines($cfg, $lines, $utf8)
        Write-Host 'Playover: the folder moved - updated the Python environment.'
    }
}

$ws = New-Object -ComObject WScript.Shell
$stale = $false
foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {
    $lnk = Join-Path $dir 'Playover.lnk'
    if (Test-Path -LiteralPath $lnk) {
        $t = $ws.CreateShortcut($lnk).TargetPath
        if (-not $t.StartsWith($AppDir + '\', [StringComparison]::OrdinalIgnoreCase)) { $stale = $true }
    }
}
if ($stale -and (Test-Path -LiteralPath (Join-Path $AppDir '.venv\Scripts\pythonw.exe'))) {
    & (Join-Path $AppDir 'create_shortcut.ps1') -Where Existing | Out-Null
    Write-Host 'Playover: the folder moved - updated the shortcuts.'
}

# remember where we are, so run.bat only calls this script again after the next move
if (Test-Path -LiteralPath $cfg) {
    [IO.File]::WriteAllText((Join-Path $AppDir '.venv\location.txt'), "$AppDir\", [Text.Encoding]::Default)
}
