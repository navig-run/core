"""The commands that answer "what is this host?" — one table per operating system.

``navig maintenance system info`` used to run Linux commands against whatever host was
active: ``/etc/os-release``, ``/proc/loadavg``, ``/proc/cpuinfo``, ``nproc``, ``free -h``.
A macOS host has no ``/proc`` and no ``free``, so most rows silently read ``N/A``; a
Windows host under OpenSSH has none of the six. The tables below are the same questions
asked in each platform's own dialect.

Rows are ``hostname``, ``os``, ``kernel``, ``arch``, ``uptime``, ``load``, ``cpu_model``,
``cpu_cores``, ``memory_total``, ``memory_used``, ``memory_free`` and ``disk_root`` —
the labels :func:`navig.commands.maintenance.system_info` prints.
"""

from __future__ import annotations

_LINUX: dict[str, str] = {
    "hostname": "hostname -f 2>/dev/null || hostname",
    "os": "cat /etc/os-release 2>/dev/null | grep PRETTY_NAME | cut -d'\"' -f2 || uname -s",
    "kernel": "uname -r",
    "arch": "uname -m",
    "uptime": "uptime -p 2>/dev/null || uptime | awk -F'up ' '{print $2}' | awk -F',' '{print $1}'",
    "load": "cat /proc/loadavg 2>/dev/null | awk '{print $1, $2, $3}'",
    "cpu_model": (
        "cat /proc/cpuinfo 2>/dev/null | grep 'model name' | head -1 | cut -d':' -f2 "
        "|| echo 'Unknown'"
    ),
    "cpu_cores": "nproc 2>/dev/null || echo '?'",
    "memory_total": "free -h 2>/dev/null | awk '/^Mem:/ {print $2}'",
    "memory_used": "free -h 2>/dev/null | awk '/^Mem:/ {print $3}'",
    "memory_free": "free -h 2>/dev/null | awk '/^Mem:/ {print $4}'",
    "disk_root": 'df -h / 2>/dev/null | awk \'NR==2 {print $3"/"$2" ("$5" used)"}\'',
}

# ``vm_stat`` pages are sized by the host; the arithmetic here assumes 4096 bytes, which
# is what Apple Silicon and Intel macOS both report for page size. The alternative —
# ``vm_stat``'s own page-size header — needs a second parse pass for one number.
_MACOS: dict[str, str] = {
    "hostname": "hostname -f 2>/dev/null || hostname",
    "os": "sw_vers -productVersion 2>/dev/null | sed 's/^/macOS /'",
    "kernel": "uname -r",
    "arch": "uname -m",
    "uptime": "uptime | awk -F'up ' '{print $2}' | awk -F',' '{print $1}'",
    "load": "sysctl -n vm.loadavg 2>/dev/null | tr -d '{}'",
    "cpu_model": (
        "sysctl -n machdep.cpu.brand_string 2>/dev/null || sysctl -n hw.model 2>/dev/null"
    ),
    "cpu_cores": "sysctl -n hw.ncpu 2>/dev/null",
    "memory_total": "sysctl -n hw.memsize 2>/dev/null | awk '{printf \"%.1fG\", $1/1073741824}'",
    # The page size comes from vm_stat's own header: 16 KiB on Apple Silicon.
    "memory_used": (
        'vm_stat | awk \'/page size of/ {for (i=1; i<NF; i++) if ($i=="of") p=$(i+1)} '
        '/Pages active/ {gsub(/\\./,"",$3); a=$3} '
        '/Pages wired/ {gsub(/\\./,"",$4); w=$4} '
        'END {printf "%.1fG", (a+w)*p/1073741824}\''
    ),
    "memory_free": (
        'vm_stat | awk \'/page size of/ {for (i=1; i<NF; i++) if ($i=="of") p=$(i+1)} '
        '/Pages free/ {gsub(/\\./,"",$3); printf "%.1fG", $3*p/1073741824}\''
    ),
    "disk_root": 'df -h / | awk \'NR==2 {print $3"/"$2" ("$5" used)"}\'',
}

_PS = "powershell -NoProfile -Command"
_WINDOWS: dict[str, str] = {
    "hostname": f'{_PS} "hostname"',
    "os": f'{_PS} "(Get-CimInstance Win32_OperatingSystem).Caption"',
    "kernel": f'{_PS} "[System.Environment]::OSVersion.Version.ToString()"',
    "arch": f'{_PS} "$env:PROCESSOR_ARCHITECTURE"',
    "uptime": (
        f'{_PS} "((Get-Date) - (Get-CimInstance Win32_OperatingSystem).LastBootUpTime).ToString()"'
    ),
    "load": (
        f'{_PS} "(Get-CimInstance Win32_Processor | '
        f'Measure-Object -Property LoadPercentage -Average).Average"'
    ),
    "cpu_model": f'{_PS} "(Get-CimInstance Win32_Processor).Name"',
    "cpu_cores": f'{_PS} "$env:NUMBER_OF_PROCESSORS"',
    "memory_total": (
        f"{_PS} \"'{{0:N1}}G' -f ((Get-CimInstance Win32_OperatingSystem)"
        f'.TotalVisibleMemorySize/1MB)"'
    ),
    "memory_used": (
        f"{_PS} \"'{{0:N1}}G' -f (((Get-CimInstance Win32_OperatingSystem)"
        f".TotalVisibleMemorySize - (Get-CimInstance Win32_OperatingSystem)"
        f'.FreePhysicalMemory)/1MB)"'
    ),
    "memory_free": (
        f"{_PS} \"'{{0:N1}}G' -f ((Get-CimInstance Win32_OperatingSystem).FreePhysicalMemory/1MB)\""
    ),
    "disk_root": (
        f"{_PS} \"$d=Get-PSDrive C; '{{0:N1}}G/{{1:N1}}G ({{2:N0}}% used)' -f "
        f'$d.Used, ($d.Used+$d.Free), (100*$d.Used/($d.Used+$d.Free))"'
    ),
}

_TABLES = {
    "linux": _LINUX,
    "wsl": _LINUX,
    "macos": _MACOS,
    "windows": _WINDOWS,
}

#: The questions every table answers, in print order.
FIELDS: tuple[str, ...] = (
    "hostname",
    "os",
    "kernel",
    "arch",
    "uptime",
    "load",
    "cpu_model",
    "cpu_cores",
    "memory_total",
    "memory_used",
    "memory_free",
    "disk_root",
)


def commands(platform: str) -> dict[str, str]:
    """The command that answers each :data:`FIELDS` question on *platform*.

    An unrecognised platform gets an empty table rather than a Linux guess: the caller
    then says it could not read the host instead of running commands that cannot work.
    """
    return dict(_TABLES.get(platform, {}))


def supported(platform: str) -> bool:
    return platform in _TABLES
