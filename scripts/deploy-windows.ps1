#Requires -Version 5.1
[CmdletBinding()]
param([ValidateSet('Inspect','Apply','Rollback')][string] $Mode='Inspect')
$ErrorActionPreference='Stop'
$Root=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$runtime=Join-Path $Root 'data\nextgen'
$snapshots=Join-Path $runtime 'tasks-before'
$marker=Join-Path $runtime 'active-protocol'
$base=(Get-Content -LiteralPath (Join-Path $Root '.venv\pyvenv.cfg') | Where-Object { $_ -match '^home = ' }) -replace '^home = ',''
$exe=Join-Path $base 'pythonw.exe'
$runner=Join-Path $Root 'scripts\run_silent.py'
$bindings=@(
    @{Name='foresight-daily'; Path='service.py'; Log='worker.log'; Period=5; Delay=1; Suffix=''},
    @{Name='Foresight-Health'; Path='watchdog.py'; Log='watchdog.log'; Period=15; Delay=3; Suffix=' --json --max-age-seconds 1800 --max-success-age-seconds 10800'}
)
function Get-ForesightTask([string] $TaskName) {
    $task=Get-ScheduledTask -TaskName $TaskName -TaskPath '\'
    if ($task.Actions.Count -ne 1 -or $task.Actions[0].WorkingDirectory.TrimEnd('\') -ne $Root -or
        !$task.Actions[0].Arguments.Contains($runner)) {
        throw "Unrecognized existing task '$TaskName'; left untouched"
    }
    return $task
}
function Restore-ForesightTask([string] $TaskName) {
    $path=Join-Path $snapshots ($TaskName+'.xml')
    $before=Get-Content -Raw -LiteralPath $path
    $null=Get-ForesightTask $TaskName
    Register-ScheduledTask -TaskName $TaskName -TaskPath '\' -Xml $before -Force | Out-Null
}
if ($Mode -eq 'Inspect') {
    foreach ($b in $bindings) {
        $task=Get-ForesightTask $b.Name
        $info=$task | Get-ScheduledTaskInfo
        [pscustomobject]@{Name=$task.TaskName; State=$task.State; Action=$task.Actions.Arguments
            Last=$info.LastRunTime; Result=$info.LastTaskResult; Next=$info.NextRunTime}
    }
    return
}
if ($Mode -eq 'Rollback') {
    foreach ($b in $bindings) {
        $task=Get-ForesightTask $b.Name
        if ($task.State -eq 'Running') {throw "Task is still running, wait for it to finish."}
        if (!(Test-Path (Join-Path $snapshots ($b.Name+'.xml')))) {throw 'Missing restore snapshot'}
    }
    foreach ($b in $bindings) {Restore-ForesightTask $b.Name}
    if (Test-Path -LiteralPath $marker) {Rename-Item -LiteralPath $marker -NewName ("rollback-"+(Get-Date -Format yyyyMMddHHmmss))}
    return
}
if (!(Test-Path -LiteralPath $exe)) {throw 'Missing base pythonw'}
if (!(Test-Path -LiteralPath $runtime)) {throw 'Initialize Foresight before deployment'}
$python=Join-Path $Root '.venv\Scripts\python.exe'
Push-Location $Root
try {
    & $python -I -X utf8 -c "from predictor.nextgen.db import Ledger,Config; d=Ledger(Config()); d.integrity(); print('ledger checks passed')"
    if ($LASTEXITCODE -ne 0) {throw 'Ledger not ready'}
    New-Item -ItemType Directory -Path $snapshots -Force | Out-Null
    foreach ($b in $bindings) {
        $task=Get-ForesightTask $b.Name
        if ($task.State -eq 'Running') {throw "Task $($b.Name) is in progress."}
        $destination=Join-Path $snapshots ($b.Name+'.xml')
        if (!(Test-Path -LiteralPath $destination)) {
            Export-ScheduledTask -TaskName $task.TaskName -TaskPath '\' | Set-Content -LiteralPath $destination -Encoding Unicode
        }
        [xml]$original=Get-Content -Raw -LiteralPath $destination
        if (!$original.Task.Actions.Exec.Arguments.Contains($runner)) {throw 'Snapshot validation failed'}
    }
    $updated=@()
    try {
        foreach ($b in $bindings) {
            $arguments='-I -S -X utf8 "'+$runner+'" "scripts\'+$b.Path+'" "data\nextgen\'+$b.Log+'"'+$b.Suffix
            $action=New-ScheduledTaskAction -Execute $exe -Argument $arguments -WorkingDirectory $Root
            $trigger=New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes($b.Delay)) -RepetitionInterval (New-TimeSpan -Minutes $b.Period)
            $settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
            $changed=Set-ScheduledTask -TaskName $b.Name -TaskPath '\' -Action $action -Trigger $trigger -Settings $settings -ErrorAction Stop
            if (!$changed) {throw "Task update failed $($b.Name)"}
            $updated+=$b.Name
            $live=Get-ForesightTask $b.Name
            if (!$live.Settings.Enabled -or $live.Actions.Arguments -ne $arguments -or !$live.Triggers.Repetition.Interval) {throw "Task verification failed $($b.Name)"}
        }
        'prospective-1' | Set-Content -LiteralPath $marker -Encoding ascii
        Write-Output 'Active private queue and watchdog. Original XML kept in data/nextgen/tasks-before.'
    } catch {
        foreach ($n in $updated) {Restore-ForesightTask $n}
        throw
    }
} finally {Pop-Location}
