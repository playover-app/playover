# OneDrive syncs Desktop and Documents to the cloud. Playover keeps Python, the AI models and every
# separated song in its own folder (several GB), so living there would upload all of it and fill the
# free OneDrive quota. Offer, once, to move the folder to C:\Playover. Exit code 3 = moved.
param([Parameter(Mandatory = $true)][string]$AppDir)
$ErrorActionPreference = 'SilentlyContinue'
$AppDir = [IO.Path]::GetFullPath($AppDir).TrimEnd('\')
if (Test-Path -LiteralPath (Join-Path $AppDir '.onedrive-ok')) { exit 0 }
$roots = @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial) | Where-Object { $_ }
$inside = $roots | Where-Object { ($AppDir + '\').StartsWith($_.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase) }
if (-not $inside -and $AppDir -notmatch '\\OneDrive') { exit 0 }

$target = 'C:\Playover'; $n = 2
while (Test-Path -LiteralPath $target) { $target = "C:\Playover$n"; $n++ }
Write-Host ''
Write-Host '===== Playover is inside a OneDrive folder =====' -ForegroundColor Yellow
Write-Host "Folder: $AppDir"
Write-Host 'OneDrive would upload everything Playover downloads (Python and AI models, several GB)'
Write-Host 'and every song you separate to the cloud, which fills the free OneDrive space quickly.'
Write-Host ''
while ($true) {
    $a = (Read-Host "Move Playover to $target now? [Y/N]").Trim().ToUpper()
    if ($a -in 'Y', 'YES') { $a = 'Y'; break }
    if ($a -in 'N', 'NO') { $a = 'N'; break }
    Write-Host '  Please type Y or N (check that the keyboard is set to English).' -ForegroundColor Yellow
}
if ($a -eq 'N') {
    New-Item -ItemType File -Force -Path (Join-Path $AppDir '.onedrive-ok') | Out-Null    # don't ask again
    Write-Host 'OK, staying here. (Delete the file .onedrive-ok to be asked again.)'
    exit 0
}
Write-Host "Copying to $target - this can take a few minutes..."
robocopy "$AppDir" "$target" /E /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8 -or -not (Test-Path -LiteralPath (Join-Path $target 'run.bat'))) {
    Write-Host 'The copy failed. Playover stays where it is.' -ForegroundColor Red
    exit 0
}
Write-Host "Done. Starting Playover from $target - the old folder is removed in a few seconds."
Start-Process cmd -ArgumentList '/c', "`"$target\run.bat`"" -WorkingDirectory $target
Start-Process cmd -WindowStyle Hidden -ArgumentList '/c', "timeout /t 5 /nobreak >nul & rmdir /s /q `"$AppDir`""
exit 3
