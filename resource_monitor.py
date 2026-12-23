"""Bounded system resource snapshots; never collect page URLs or command lines."""
import ctypes
import os
import sys
import time
from pathlib import Path

GIB = 1024 ** 3


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def _win32_memory():
    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return int(status.ullTotalPhys), int(status.ullAvailPhys), max(0, int(status.ullTotalPageFile - status.ullAvailPageFile))


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def _win32_browser_usage():
    """Measure Firefox and Chrome working-set RAM and process counts via Win32 ctypes."""
    browsers = {name: {'rss_bytes': 0, 'swap_bytes': 0, 'cpu_percent': 0,
                       'processes': 0, 'largest_processes': []} for name in ('firefox', 'chromium')}
    kernel32 = ctypes.windll.kernel32
    psapi = getattr(ctypes.windll, "psapi", None) or kernel32
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.OpenProcess.restype = ctypes.c_void_p
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return browsers
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        more = kernel32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry))
        while more:
            exe = entry.szExeFile.lower()
            name = 'firefox' if exe == 'firefox.exe' else 'chromium' if exe in ('chrome.exe', 'chromium.exe') else None
            if name is not None:
                pid = int(entry.th32ProcessID)
                rss = swap = 0
                hproc = kernel32.OpenProcess(0x1000 | 0x0010, False, pid)  # QUERY_LIMITED_INFO | VM_READ
                if hproc:
                    try:
                        pmc = _PROCESS_MEMORY_COUNTERS()
                        pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                        get_mem = getattr(psapi, "GetProcessMemoryInfo", None) or getattr(kernel32, "K32GetProcessMemoryInfo", None)
                        if get_mem and get_mem(ctypes.c_void_p(hproc), ctypes.byref(pmc), pmc.cb):
                            rss = int(pmc.WorkingSetSize)
                            swap = int(pmc.PagefileUsage)
                    finally:
                        kernel32.CloseHandle(ctypes.c_void_p(hproc))
                group = browsers[name]
                group['rss_bytes'] += rss
                group['swap_bytes'] += swap
                group['processes'] += 1
                group['largest_processes'].append({'pid': pid, 'rss_bytes': rss, 'swap_bytes': swap, 'cpu_percent': 0})
            more = kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))
    for group in browsers.values():
        group['largest_processes'] = sorted(group['largest_processes'], key=lambda r: r['rss_bytes'] + r['swap_bytes'], reverse=True)[:5]
    return browsers


def fields(path):
    result = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.partition(':')
        parts = value.split()
        # /proc/status also contains strings and empty architecture fields.
        if separator and len(parts) == 2 and parts[1] == 'kB' and parts[0].isdigit():
            result[key] = int(parts[0]) * 1024
    return result


class ResourceMonitor:
    def __init__(self, proc=Path('/proc'), clock=time.monotonic):
        self.proc = Path(proc)
        self.clock = clock
        self._previous = {}
        self._last = None
        self.snapshot = {'state': 'unknown', 'message': 'Resource sample pending'}

    def sample(self):
        now = self.clock()
        if sys.platform == 'win32' and self.proc == Path('/proc'):
            try:
                total, available, swap_used = _win32_memory()
                if total <= 0 or not 0 <= available <= total:
                    raise ValueError('Invalid memory sample')
            except (OSError, ValueError):
                self.snapshot = {'state': 'unavailable', 'message': 'Windows memory diagnostics unavailable'}
                return self.snapshot
            reasons = ['Less than 10% RAM or 2 GiB available'] if available < max(2 * GIB, total * .10) else []
            try:
                browsers = _win32_browser_usage()
            except Exception:
                browsers = {name: {'rss_bytes': 0, 'swap_bytes': 0, 'cpu_percent': 0, 'processes': 0, 'largest_processes': []} for name in ('firefox', 'chromium')}
            self.snapshot = {
                'state': 'pressure' if reasons else 'ok',
                'sampled_at': time.time(),
                'message': '; '.join(reasons) if reasons else 'Memory headroom available',
                'memory': {'total_bytes': total, 'available_bytes': available, 'swap_used_bytes': swap_used},
                'memory_pressure_avg10': {},
                'browsers': browsers,
                'note': 'Windows GlobalMemoryStatusEx and browser working-set memory snapshot.',
            }
            return self.snapshot
        try:
            mem = fields(self.proc / 'meminfo')
            total, available = mem['MemTotal'], mem['MemAvailable']
            if total <= 0 or not 0 <= available <= total:
                raise ValueError('Invalid memory sample')
        except (OSError, ValueError, KeyError, IndexError):
            self.snapshot = {'state': 'unavailable', 'message': 'Linux memory diagnostics unavailable'}
            return self.snapshot
        pressure = {}
        try:
            for line in (self.proc / 'pressure/memory').read_text().splitlines():
                parts = line.split()
                pressure[parts[0]] = float(dict(p.split('=') for p in parts[1:])['avg10'])
        except (OSError, ValueError, KeyError):
            pass  # PSI is optional on older kernels; memory checks remain available.
        browsers = {name: {'rss_bytes': 0, 'swap_bytes': 0, 'cpu_percent': 0,
                           'processes': 0, 'largest_processes': []} for name in ('firefox', 'chromium')}
        previous = {}
        ticks_per_second = os.sysconf('SC_CLK_TCK')
        elapsed = now - self._last if self._last is not None else 0
        try:
            entries = list(self.proc.iterdir())
        except OSError:
            entries = []
        for path in entries:
            if not path.name.isdigit():
                continue
            try:
                if path.stat().st_uid != os.getuid():
                    continue
                executable = (path / 'exe').readlink().name.removesuffix(' (deleted)')
                name = 'firefox' if executable in ('firefox', 'firefox-bin') else 'chromium' if executable in ('chrome', 'chromium', 'chromium-browser') else None
                if name is None:
                    continue
                status = fields(path / 'status')
                stat = (path / 'stat').read_text().rsplit(')', 1)[1].split()
                ticks = int(stat[11]) + int(stat[12])
                # Start time disambiguates recycled PIDs. CPU can exceed 100% across cores.
                key = (int(path.name), stat[19])
                previous[key] = ticks
                cpu = max(0, (ticks - self._previous[key]) / ticks_per_second / elapsed * 100) if elapsed > 0 and key in self._previous else 0
                row = {'pid': int(path.name), 'rss_bytes': status.get('VmRSS', 0),
                       'swap_bytes': status.get('VmSwap', 0), 'cpu_percent': round(cpu, 1)}
                group = browsers[name]
                for field in ('rss_bytes', 'swap_bytes', 'cpu_percent'):
                    group[field] += row[field]
                group['processes'] += 1
                group['largest_processes'].append(row)
            except (OSError, ValueError, IndexError):
                continue  # Processes can exit between /proc reads.
        self._previous, self._last = previous, now
        for group in browsers.values():
            group['cpu_percent'] = round(group['cpu_percent'], 1)
            group['largest_processes'] = sorted(group['largest_processes'], key=lambda r: r['rss_bytes'] + r['swap_bytes'], reverse=True)[:5]
        reasons = []
        if available < max(2 * GIB, total * .10):
            reasons.append('Less than 10% RAM or 2 GiB available')
        if pressure.get('full', 0) >= 10 or pressure.get('some', 0) >= 25:
            reasons.append('Sustained memory pressure')
        for name, group in browsers.items():
            if group['rss_bytes'] + group['swap_bytes'] > max(4 * GIB, total * .50):
                reasons.append(name + ' resident memory plus swap exceeds half of RAM')
        self.snapshot = {'state': 'pressure' if reasons else 'ok', 'sampled_at': time.time(),
                         'message': '; '.join(reasons) if reasons else 'Memory headroom available',
                         'memory': {'total_bytes': total, 'available_bytes': available,
                                    'swap_used_bytes': max(0, mem.get('SwapTotal', 0) - mem.get('SwapFree', 0))},
                         'memory_pressure_avg10': pressure, 'browsers': browsers,
                         'note': 'Process RSS includes shared pages; CPU is percent of one core. Swap may be compressed zram.'}
        return self.snapshot
