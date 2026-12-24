param([switch]$DescribeOnly)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $projectRoot '.venv\Scripts\python.exe'
$manage = Join-Path $projectRoot 'manage.py'
if (-not (Test-Path -LiteralPath $python)) { throw 'Create the project .venv first.' }

$name = 'CampusServiceDeskNotificationDeliveries'
$description = [ordered]@{
    TaskName = $name
    Schedule = 'Every minute, starting at the next local minute'
    Execute = $python
    Arguments = '"' + $manage + '" send_notification_deliveries'
    WorkingDirectory = $projectRoot
    Identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    Requirement = 'Configure the database/log environment, enable the business email channel, and configure the task 40 provider before registering.'
}
if ($DescribeOnly) { $description | ConvertTo-Json; exit 0 }
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'Task already exists. Inspect it before updating.'
}

$now = Get-Date
$nextMinute = $now.Date.AddHours($now.Hour).AddMinutes($now.Minute + 1)
$action = New-ScheduledTaskAction -Execute $python -Argument $description.Arguments -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Once -At $nextMinute -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId $description.Identity -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Scan due ordinary-business email deliveries every minute without holding ticket write locks.' | Select-Object TaskName,State
