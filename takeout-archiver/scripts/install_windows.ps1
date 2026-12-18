# takeout-archiver を Windows にインストールし、タスク スケジューラに登録する。
#   実行: PowerShell で  powershell -ExecutionPolicy Bypass -File scripts\install_windows.ps1
# 登録されるタスク: ログオン 3分後 ＋ 3時間ごと（PC がスリープ/停止中だった分は起動後に実行）
param(
    [int]$EveryHours = 3,
    [string]$TaskName = "TakeoutArchiver"
)
$ErrorActionPreference = "Stop"
$Src = Split-Path -Parent $PSScriptRoot
$AppDir = Join-Path $env:LOCALAPPDATA "takeout-archiver"
$Venv = Join-Path $AppDir "venv"

if (-not (Get-Command py -ErrorAction SilentlyContinue)) {
    throw "Python 3.11 以上をインストールしてください (https://www.python.org/downloads/)"
}
New-Item -ItemType Directory -Force -Path $AppDir | Out-Null
if (-not (Test-Path $Venv)) { py -3 -m venv $Venv }
& "$Venv\Scripts\python.exe" -m pip install --upgrade pip | Out-Null
& "$Venv\Scripts\python.exe" -m pip install "$Src"

$ConfDir = Join-Path $env:APPDATA "takeout-archiver"
New-Item -ItemType Directory -Force -Path $ConfDir | Out-Null
$Conf = Join-Path $ConfDir "config.toml"
if (-not (Test-Path $Conf)) {
    Copy-Item (Join-Path $Src "config.example.toml") $Conf
    Write-Host "設定ファイルを作成しました。編集してください: $Conf"
}

# pythonw = コンソール窓を出さずに実行。ログオン中のみ実行（ブラウザと通知を使うため）
$action = New-ScheduledTaskAction -Execute "$Venv\Scripts\pythonw.exe" -Argument "-m takeout_archiver run"
$logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$logon.Delay = "PT3M"
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Hours $EveryHours)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 14)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($logon, $repeat) `
    -Settings $settings -Description "Google Takeout を外付けHDDへ取り込む" -Force | Out-Null

Write-Host ""
Write-Host "登録しました: タスク '$TaskName'"
Write-Host "次の手順:"
Write-Host "  1. $Conf を編集（hdd_root 等）"
Write-Host "  2. $Venv\Scripts\takeout-archiver.exe auth"
Write-Host "  3. $Venv\Scripts\takeout-archiver.exe check"
