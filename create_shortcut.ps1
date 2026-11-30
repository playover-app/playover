# Creates "Playover" shortcuts.
#   -Where Ask       (default) Start menu, and asks before adding one to the Desktop
#   -Where Both      Start menu and Desktop, no questions
#   -Where StartMenu only the Start menu
#   -Where Existing  re-creates only the shortcuts that are already there (used after the folder moves)
param([ValidateSet('Ask', 'Both', 'StartMenu', 'Existing')][string]$Where = 'Ask')
$ErrorActionPreference = 'Stop'
$dir = $PSScriptRoot
$target = Join-Path $dir '.venv\Scripts\pythonw.exe'
if (-not (Test-Path $target)) {
    Write-Host 'pythonw.exe not found in .venv - run install.bat first.'
    exit 1
}
$desk = [Environment]::GetFolderPath('Desktop')
$menu = [Environment]::GetFolderPath('Programs')
foreach ($f in $desk, $menu) { Remove-Item -LiteralPath (Join-Path $f 'Stem Studio.lnk') -Force -ErrorAction SilentlyContinue }   # the old name

$folders = @()
switch ($Where) {
    'Existing' { foreach ($f in $desk, $menu) { if (Test-Path -LiteralPath (Join-Path $f 'Playover.lnk')) { $folders += $f } } }
    'StartMenu' { $folders = @($menu) }
    'Both' { $folders = @($menu, $desk) }
    'Ask' {
        $folders = @($menu)
        if (Test-Path -LiteralPath (Join-Path $desk 'Playover.lnk')) { $folders += $desk }   # already there: keep it
        else {
            # only Y, N or Enter (= Y) count; anything else (a typo, a Hebrew keyboard layout) asks again
            while ($true) {
                $a = (Read-Host 'Add a Playover shortcut to the Desktop too? [Y/n]').Trim().ToUpper()
                if ($a -in '', 'Y', 'YES', 'N', 'NO') { break }
                Write-Host '  Please type Y or N (check that the keyboard is set to English).' -ForegroundColor Yellow
            }
            if ($a -notlike 'N*') { $folders += $desk }
        }
    }
}

$ws = New-Object -ComObject WScript.Shell
foreach ($folder in $folders) {
    $lnk = $ws.CreateShortcut((Join-Path $folder 'Playover.lnk'))
    $lnk.TargetPath = $target
    $lnk.Arguments = '"' + (Join-Path $dir 'app.py') + '"'
    $lnk.WorkingDirectory = $dir
    $lnk.IconLocation = (Join-Path $dir 'static\icon.ico') + ',0'
    $lnk.Description = 'Playover - stem separation and practice'
    $lnk.Save()
}
if ($Where -ne 'Existing') {
    if ($folders -contains $desk) { Write-Host 'Shortcuts created in the Start menu and on the Desktop.' }
    else { Write-Host 'Shortcut created in the Start menu.' }
}
