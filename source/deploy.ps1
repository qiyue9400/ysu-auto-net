param([string]$ReleaseDir=(Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference='Stop'
$project=Join-Path ([Environment]::GetFolderPath('UserProfile')) 'ysu_auto_net'
$previous=Join-Path $project 'v3.9.2'
$install=Join-Path $project 'v3.9.3'
$desktop=[Environment]::GetFolderPath('Desktop')
$oldShortcut=Join-Path $desktop '校园网自动重连 v3.9.2.lnk'
$shortcut=Join-Path $desktop '校园网自动重连 v3.9.3.lnk'
$startup=Join-Path ([Environment]::GetFolderPath('Startup')) 'YSUAutoNetV3.vbs'
$data=Join-Path $project 'data'
$exeName='校园网自动重连.exe'
$exe=Join-Path $install $exeName
$oldExe=Join-Path $previous $exeName
$releaseExe=Join-Path $ReleaseDir $exeName

if (!(Test-Path -LiteralPath $oldExe)) { throw 'Previous revision is missing' }
if (!(Test-Path -LiteralPath (Join-Path $data 'safety.db'))) { throw 'Existing history database is missing' }
if ((Get-Item -LiteralPath $releaseExe).VersionInfo.FileVersion -ne '3.9.3') { throw 'Release version mismatch' }
if (Test-Path -LiteralPath $install) { throw 'The new revision is already staged' }
$shell=New-Object -ComObject WScript.Shell
if ($shell.CreateShortcut($oldShortcut).TargetPath -ne $oldExe) { throw 'Unexpected previous shortcut target' }
if (Test-Path -LiteralPath $shortcut) { throw 'New shortcut already exists' }
$startupEnabled=Test-Path -LiteralPath $startup
$backup=Join-Path $project ('backups\'+(Get-Date -Format 'yyyy-MM-dd_HHmmss')+'_v3.9.3_更新前')
$oldLinkBackup=Join-Path $backup '校园网自动重连 v3.9.2.lnk.disabled'
$startupBackup=Join-Path $backup 'YSUAutoNetV3.vbs.disabled'
New-Item -ItemType Directory -Path $backup,$install | Out-Null
if ($startupEnabled) { Copy-Item -LiteralPath $startup -Destination $startupBackup }

$hash=(Get-FileHash -LiteralPath $releaseExe).Hash
foreach ($name in @($exeName,'source','第三方许可','使用说明.md','API文档.md','openapi.json')) {
    Copy-Item -LiteralPath (Join-Path $ReleaseDir $name) -Destination $install -Recurse
}
if ((Get-FileHash -LiteralPath $exe).Hash -ne $hash) { throw 'Installed hash mismatch' }
$seed=Join-Path $previous 'history-bootstrap.db'
if (Test-Path -LiteralPath $seed) { Copy-Item -LiteralPath $seed -Destination $install }

try {
    $link=$shell.CreateShortcut($shortcut)
    $link.TargetPath=$exe
    $link.WorkingDirectory=$install
    $link.IconLocation=$exe+',0'
    $link.Description='校园网自动重连 v3.9.3 · 重定向空格编码修复'
    $link.Save()
    if ($shell.CreateShortcut($shortcut).TargetPath -ne $exe) { throw 'New shortcut did not verify' }
    if ($startupEnabled) {
        $command='"'+$exe+'" --tray'
        $vbs='Set ws = CreateObject("Wscript.Shell")'+"`r`n"+'ws.Run "'+$command.Replace('"','""')+'", 0, False'+"`r`n"
        Set-Content -LiteralPath $startup -Value $vbs -Encoding Unicode
    }
    Move-Item -LiteralPath $oldShortcut -Destination $oldLinkBackup
} catch {
    if (Test-Path -LiteralPath $shortcut) { Remove-Item -LiteralPath $shortcut }
    if (Test-Path -LiteralPath $oldLinkBackup) { Move-Item -LiteralPath $oldLinkBackup -Destination $oldShortcut }
    if ($startupEnabled) { Copy-Item -LiteralPath $startupBackup -Destination $startup -Force }
    throw
}

$info=[ordered]@{
    Version='3.9.3'; InstalledAt=(Get-Date).ToString('o'); Installed=$exe; SHA256=$hash;
    DesktopShortcut=$shortcut; DataFolder=$data; PreviousRevision=$previous; StartupPreserved=$startupEnabled
} | ConvertTo-Json -Depth 4
$info | Set-Content -LiteralPath (Join-Path $ReleaseDir '安装记录.json') -Encoding utf8
$info | Set-Content -LiteralPath (Join-Path $install '安装记录.json') -Encoding utf8
$info
