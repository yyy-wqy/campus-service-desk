param([switch]$DescribeOnly)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$manage = Join-Path $projectRoot 'manage.py'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create the project .venv first.' }

$name = 'CampusServiceDeskStatisticsCleanup'
$description = [ordered]@{
    TaskName = $name
    Schedule = 'Hourly, starting at the next local hour'
    Execute = $python
    Arguments = '"' + $manage + '" cleanup_statistics_exports'
    WorkingDirectory = $projectRoot
    Identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
}
if ($DescribeOnly) { $description | ConvertTo-Json; exit 0 }
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'Task already exists. Inspect it before updating.'
}

$now = Get-Date
$nextHour = $now.Date.AddHours($now.Hour + 1)
$action = New-ScheduledTaskAction -Execute $python -Argument $description.Arguments -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Once -At $nextHour -RepetitionInterval (New-TimeSpan -Hours 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 10)
$principal = New-ScheduledTaskPrincipal -UserId $description.Identity -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Remove expired private statistics exports and release stale jobs.' | Select-Object TaskName,State
