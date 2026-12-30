"""Freeze forensics for Windows: a report after an unexpected shutdown.

One PowerShell script does the reading. ``navig system freeze capture`` runs it now;
``arm`` installs it under ProgramData, where only administrators can change it, and
registers a SYSTEM task that runs it after an unclean boot, before anyone signs in.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

TASK_NAME = "NAVIG-FreezeCapture"
_KEYBOARD_DRIVERS = ("kbdhid", "i8042prt")

# Parameters: -Out <folder> [-SensorLogs <folder>] [-OnBoot]
CAPTURE_PS1 = r"""
param([Parameter(Mandatory)][string]$Out, [string]$SensorLogs, [switch]$OnBoot)
$ErrorActionPreference = 'SilentlyContinue'
New-Item -ItemType Directory -Force $Out | Out-Null
$os = Get-CimInstance Win32_OperatingSystem
if ($OnBoot) {
  $bootAt = $os.LastBootUpTime
  $kp41 = Get-WinEvent -FilterHashtable @{LogName='System'; Id=41; StartTime=$bootAt.AddMinutes(-1)} -MaxEvents 1
  if (-not $kp41) { return }
  $marker = Join-Path $Out ('.captured-' + $bootAt.ToString('yyyyMMdd-HHmmss'))
  if (Test-Path $marker) { return }   # the event and startup triggers both fire
  New-Item -ItemType File -Force $marker | Out-Null
}
$stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
$report = Join-Path $Out "freeze-$stamp.txt"
function W { param([Parameter(ValueFromPipeline)]$t) process { $t | Out-File -FilePath $report -Append -Encoding utf8 } }

W "==== FREEZE CAPTURE $stamp ===="
W "Captured: $(Get-Date)   LastBoot: $($os.LastBootUpTime)"
W "`n== Unexpected shutdowns / bugchecks (41 / 1001 / 6008), last 6 =="
Get-WinEvent -FilterHashtable @{LogName='System'; Id=41,1001,6008} -MaxEvents 6 |
  Select-Object TimeCreated, Id, ProviderName, @{n='Msg';e={($_.Message -split "`n")[0]}} |
  Format-Table -Auto -Wrap | Out-String | W
W "`n== Latest Kernel-Power 41 detail (BugcheckCode 0 = hard freeze or power, not a blue screen) =="
$e = Get-WinEvent -FilterHashtable @{LogName='System'; Id=41} -MaxEvents 1
if ($e) { ([xml]$e.ToXml()).Event.EventData.Data | ForEach-Object { W ("   {0} = {1}" -f $_.Name, $_.'#text') } }
W "`n== WHEA hardware errors, last 10 =="
Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-WHEA-Logger'} -MaxEvents 10 | ForEach-Object {
  W "--- $($_.TimeCreated)  Id=$($_.Id) ---"
  ($_.Message -split "`n")[0..4] | ForEach-Object { W "   | $_" }
}
W "`n== Crash dumps =="
Get-ChildItem "$env:SystemRoot\Minidump\*.dmp" | ForEach-Object { W "   $($_.Name)  $($_.LastWriteTime)" }
if (Test-Path "$env:SystemRoot\MEMORY.DMP") { W "   MEMORY.DMP $((Get-Item "$env:SystemRoot\MEMORY.DMP").LastWriteTime)" } else { W "   (no MEMORY.DMP)" }
W "`n== System errors and criticals from 24 h before this boot (newest 60) =="
Get-WinEvent -FilterHashtable @{LogName='System'; Level=1,2; StartTime=$os.LastBootUpTime.AddHours(-24)} -MaxEvents 60 |
  Select-Object @{n='Time';e={$_.TimeCreated.ToString('MM-dd HH:mm:ss')}}, Id, ProviderName, @{n='Msg';e={($_.Message -split "`n")[0]}} |
  Format-Table -Auto -Wrap | Out-String | W
W "`n== Sensor log tail (last readings), from HWiNFO CSV logging =="
$folders = @("$env:ProgramFiles\HWiNFO64")
if ($SensorLogs) { $folders = @($SensorLogs) + $folders }
$csv = $folders | ForEach-Object { Get-ChildItem (Join-Path $_ '*.csv') } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if ($csv) { W "   source: $($csv.FullName)"; Get-Content $csv.FullName -Tail 20 | ForEach-Object { W "   $_" } }
else { W "   (no sensor CSV found)" }
W "`n==== END ===="
Write-Output $report
"""


class FreezeError(RuntimeError):
    """Capture or arming failed."""


def program_data_dir() -> Path:
    return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "NAVIG" / "freeze"


def default_report_dir() -> Path:
    from navig.platform.paths import config_dir

    return config_dir() / "reports" / "freeze"


def _quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _powershell(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    from navig.core.proc_text import decode_console_output

    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", *args],
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return subprocess.CompletedProcess(
        proc.args, proc.returncode,
        decode_console_output(proc.stdout), decode_console_output(proc.stderr),
    )


def capture(out: Path, *, sensor_logs: str | None = None, on_boot: bool = False) -> str | None:
    """Write a report and return its path; ``None`` when ``on_boot`` found a clean boot."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "capture-freeze.ps1"
        script.write_text(CAPTURE_PS1, encoding="utf-8-sig")
        args = ["-File", str(script), "-Out", str(out)]
        if sensor_logs:
            args += ["-SensorLogs", sensor_logs]
        if on_boot:
            args.append("-OnBoot")
        result = _powershell(args, timeout=180)
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    report = lines[-1] if lines else None
    if result.returncode != 0 or (report and not Path(report).is_file()):
        raise FreezeError((result.stderr or result.stdout).strip() or "the capture script failed")
    if not report and not on_boot:
        raise FreezeError("the capture script wrote no report")
    return report


def arm_script(sensor_logs: str | None = None) -> str:
    """The elevated PowerShell that arms forensics; shown verbatim in the preview."""
    base = program_data_dir()
    script = base / "capture-freeze.ps1"
    argument = (f'-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "{script}" '
                f'-Out "{base / "reports"}" -OnBoot')
    if sensor_logs:
        argument += f' -SensorLogs "{sensor_logs}"'
    lines = ["$ErrorActionPreference = 'Stop'"]
    for driver in _KEYBOARD_DRIVERS:
        key = rf"HKLM:\SYSTEM\CurrentControlSet\Services\{driver}\Parameters"
        lines.append(f"if (-not (Test-Path '{key}')) {{ New-Item -Path '{key}' -Force | Out-Null }}")
        lines.append(f"New-ItemProperty -Path '{key}' -Name CrashOnCtrlScroll -PropertyType DWord "
                     "-Value 1 -Force | Out-Null")
    # Only administrators may change what SYSTEM will run.
    lines += [
        f"New-Item -ItemType Directory -Force {_quote(base)} | Out-Null",
        f"& icacls {_quote(base)} /inheritance:r /grant '*S-1-5-18:(OI)(CI)F' "
        "'*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null",
        "if ($LASTEXITCODE -ne 0) { throw \"icacls failed ($LASTEXITCODE)\" }",
        f"Set-Content -LiteralPath {_quote(script)} -Encoding UTF8 -Value @'\n{CAPTURE_PS1.strip()}\n'@",
        f"$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument {_quote(argument)}",
        "$class = Get-CimClass -Namespace root/Microsoft/Windows/TaskScheduler -ClassName MSFT_TaskEventTrigger",
        "$onEvent = New-CimInstance -CimClass $class -ClientOnly",
        "$onEvent.Enabled = $true",
        "$onEvent.Subscription = \"<QueryList><Query><Select Path='System'>*[System[Provider"
        "[@Name='Microsoft-Windows-Kernel-Power'] and (EventID=41)]]</Select></Query></QueryList>\"",
        "$onStart = New-ScheduledTaskTrigger -AtStartup",
        "$onStart.Delay = 'PT3M'",
        "$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest",
        "$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        "-DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10)",
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger @($onEvent,$onStart) "
        "-Principal $principal -Settings $settings -Force | Out-Null",
    ]
    return "\n".join(lines) + "\n"


def disarm_script() -> str:
    lines = ["$ErrorActionPreference = 'Stop'"]
    for driver in _KEYBOARD_DRIVERS:
        key = rf"HKLM:\SYSTEM\CurrentControlSet\Services\{driver}\Parameters"
        lines.append(f"Remove-ItemProperty -Path '{key}' -Name CrashOnCtrlScroll -ErrorAction SilentlyContinue")
    lines.append(f"if (Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue) "
                 f"{{ Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false }}")
    return "\n".join(lines) + "\n"


def is_admin() -> bool:
    import ctypes

    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def run_elevated_script(script: str) -> None:
    """Run *script* in this (already elevated) process."""
    if not is_admin():
        raise FreezeError("run this from an elevated (administrator) shell")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "arm.ps1"
        path.write_text(script, encoding="utf-8-sig")
        result = _powershell(["-File", str(path)], timeout=120)
    if result.returncode != 0:
        raise FreezeError((result.stderr or result.stdout).strip() or "PowerShell failed")
