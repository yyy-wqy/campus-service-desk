param(
    [switch]$DescribeOnly,
    [string]$PythonPath
)

$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
if (-not $PythonPath) { $PythonPath = Join-Path $projectRoot '.venv\Scripts\python.exe' }
$python = (Resolve-Path -LiteralPath $PythonPath).Path
$manage = Join-Path $projectRoot 'manage.py'
$name = 'CampusServiceDeskAutoDispatch'
$description = [ordered]@{
    TaskName = $name
    Schedule = 'Every minute'
    Execute = $python
    Arguments = '"' + $manage + '" dispatch_tickets --limit 100'
    WorkingDirectory = $projectRoot
    Identity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    Requirement = 'Use the application database and environment. Preview before enabling any category.'
}
if ($DescribeOnly) { $description | ConvertTo-Json; exit 0 }
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'Task already exists. Inspect it before updating.'
}
$action = New-ScheduledTaskAction -Execute $python -Argument $description.Arguments -WorkingDirectory $projectRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
$principal = New-ScheduledTaskPrincipal -UserId $description.Identity -LogonType S4U -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Dispatch queued tickets in enabled categories.' | Select-Object TaskName,State
