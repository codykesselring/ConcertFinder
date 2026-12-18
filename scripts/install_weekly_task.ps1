<#
.SYNOPSIS
  Registers (or removes) the weekly ConcertFinder job in Windows Task Scheduler.

.DESCRIPTION
  Runs scripts\run_weekly.cmd once a week as YOU, only while you are logged on. That is deliberate:
  the discovery step uses your Claude subscription login, which lives in your user profile, so no
  Windows password is stored anywhere. If the PC is off at the scheduled time, the task runs at the
  next opportunity (StartWhenAvailable).

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\install_weekly_task.ps1
  powershell -ExecutionPolicy Bypass -File scripts\install_weekly_task.ps1 -Day Saturday -Time 10:30
  powershell -ExecutionPolicy Bypass -File scripts\install_weekly_task.ps1 -Remove
#>
param(
  [string]$Day = 'Sunday',
  [string]$Time = '09:00',
  [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$name = 'ConcertFinder Weekly'

if ($Remove) {
  if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    "Removed '$name'."
  } else { "No task named '$name'." }
  return
}

$script = Join-Path $PSScriptRoot 'run_weekly.cmd'
if (-not (Test-Path $script)) { throw "Missing $script" }
$root = Split-Path $PSScriptRoot -Parent

$action = New-ScheduledTaskAction -Execute $script -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Day -At $Time
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1) `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
  -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings `
  -Principal $principal -Description 'Weekly concert sync, genre enrichment, alerts and AI discovery' -Force | Out-Null

"Registered '$name': every $Day at $Time, only while you are logged on."
"Test it now:   Start-ScheduledTask -TaskName '$name'"
"Last result:   (Get-ScheduledTaskInfo -TaskName '$name').LastTaskResult   (0 = success)"
"Log:           $root\logs\weekly.log"
