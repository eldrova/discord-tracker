"""DPI bypass scoped to this bot only.

Runs its own ciadpi (SOCKS5 desync) + sing-box (HTTP/SOCKS front that sends only
Discord domains through ciadpi) on ports separate from the DPIscord app
instance (8848/8849, never touched here). Both binaries ship in the bot's own
dpi\\ folder, so the folder can be copied to another PC as is.

The ciadpi strategy (its desync arguments) is a setting (settings.json
"dpi_strategy"): what works depends on the ISP, so dpi_finder.py searches
dpi\\strategies.txt for one on each new PC.

The children are put in a Windows Job Object with KILL_ON_JOB_CLOSE, so they
die with this Python process however it ends (window closed, taskkill /F, crash).
Stale instances left by older versions are cleaned up at start.

macOS has no job objects: the children are stopped on a normal exit, and copies left behind by a crash are
killed by kill_stale() at the next start (matched by our file names + our port / config, nothing else).
"""
import asyncio
import ctypes
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import time

MAC = sys.platform == 'darwin'
if not MAC:
    from ctypes import wintypes

from i18n import LL, L, T
from paths import DPI_DIR, SINGBOX_CONFIG

log = logging.getLogger('dpi')

DEFAULT_STRATEGY = '-r 1+s'   # what DPIscord picked on the owner's line; only a fallback, never assumed
CIADPI_PORT = 8858
SINGBOX_PORT = 8859
# Own file names: DPIscord's opendiscord.vbs runs `taskkill /F /T /IM ciadpi.exe` and `... sing-box.exe` every
# time it starts Discord, which matched (and killed) this bot's copies too. Same binaries, renamed.
# macOS: DPIscord's mac script runs `pkill -9 -f ciadpi` / `... sing-box`, which matches anywhere in the command
# line, so the prefix does not protect against it there; the watchdog restarts what it kills.
CIADPI_NAME = 'dt-ciadpi' if MAC else 'dt-ciadpi.exe'
SINGBOX_NAME = 'dt-sing-box' if MAC else 'dt-sing-box.exe'
_POPEN_FLAGS = {} if MAC else {'creationflags': subprocess.CREATE_NO_WINDOW}


def strategy_args(strategy):
    """ciadpi arguments of a strategy line. Plain whitespace split on purpose: shlex would eat the
    backslash in values like `--oob-data \\x48` (ciadpi parses that escape itself)."""
    return str(strategy or '').split()


def write_singbox_config(path, ciadpi_port, singbox_port):
    """Copy of dpi\\sing-box.json with other ports (the strategy finder runs on its own ports)."""
    with open(SINGBOX_CONFIG, encoding='utf-8') as f:
        config = json.load(f)
    for inbound in config['inbounds']:
        inbound['listen_port'] = singbox_port
    for outbound in config['outbounds']:
        if outbound.get('tag') == 'proxy':
            outbound['server_port'] = ciadpi_port
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(config, f, indent=2)


# --- Windows Job Object (kill children when this process dies) ---------------
if not MAC:
    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            'ReadOperationCount', 'WriteOperationCount', 'OtherOperationCount',
            'ReadTransferCount', 'WriteTransferCount', 'OtherTransferCount')]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [('PerProcessUserTimeLimit', ctypes.c_longlong), ('PerJobUserTimeLimit', ctypes.c_longlong),
                    ('LimitFlags', wintypes.DWORD), ('MinimumWorkingSetSize', ctypes.c_size_t),
                    ('MaximumWorkingSetSize', ctypes.c_size_t), ('ActiveProcessLimit', wintypes.DWORD),
                    ('Affinity', ctypes.c_size_t), ('PriorityClass', wintypes.DWORD),
                    ('SchedulingClass', wintypes.DWORD)]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [('BasicLimitInformation', _BasicLimit), ('IoInfo', _IoCounters),
                    ('ProcessMemoryLimit', ctypes.c_size_t), ('JobMemoryLimit', ctypes.c_size_t),
                    ('PeakProcessMemoryUsed', ctypes.c_size_t), ('PeakJobMemoryUsed', ctypes.c_size_t)]


_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_JobObjectExtendedLimitInformation = 9


def _create_kill_on_close_job():
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    info = _ExtendedLimit()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, _JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return k32, job


def _port_open(port, timeout=0.5):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=timeout):
            return True
    except OSError:
        return False


class DpiManager:
    """ciadpi + sing-box pair. The bot uses the defaults; dpi_finder runs a second pair on test ports."""

    def __init__(self, strategy=None, dpi_dir=DPI_DIR, ciadpi_port=CIADPI_PORT, singbox_port=SINGBOX_PORT,
                 singbox_config=SINGBOX_CONFIG):
        if strategy is None:
            import settings
            strategy = settings.load()['dpi_strategy']
        self.strategy = str(strategy or '').strip()
        self.ciadpi_exe = os.path.join(dpi_dir, CIADPI_NAME)
        self.singbox_exe = os.path.join(dpi_dir, SINGBOX_NAME)
        self.ciadpi_port, self.singbox_port, self.singbox_config = ciadpi_port, singbox_port, singbox_config
        self.proxy_url = f'http://127.0.0.1:{singbox_port}'
        self.procs = {}           # name -> Popen
        self.restarts = {'ciadpi': 0, 'sing-box': 0}
        self.restart_times = {'ciadpi': [], 'sing-box': []}
        self.alert = None         # optional async callable(key, text), set by the bot once Telegram is up
        self.crash_alert_count = 3        # more than this many restarts ...
        self.crash_alert_window = 600     # ... within this many seconds -> alert
        self.started_at = None
        self._k32, self._job = (None, None) if MAC else _create_kill_on_close_job()
        self._watchdog_task = None

    def _commands(self):
        return {
            'ciadpi': [self.ciadpi_exe, *strategy_args(self.strategy), '-i', '127.0.0.1',
                       '-p', str(self.ciadpi_port)],
            'sing-box': [self.singbox_exe, 'run', '-c', self.singbox_config],
        }

    def check_files(self):
        for path in (self.ciadpi_exe, self.singbox_exe, self.singbox_config):
            if not os.path.exists(path):
                raise SystemExit(L('DPI file not found', 'DPI dosyası bulunamadı') + f': {path}')

    def _kill_stale_mac(self):
        out = subprocess.run(['ps', '-axww', '-o', 'pid=,command='], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True).stdout
        port_re = re.compile(r'-p\s+%d(\s|$)' % self.ciadpi_port)
        killed = []
        for line in out.splitlines():
            pid, _, command = line.strip().partition(' ')
            exe = os.path.basename(command.split(' ', 1)[0])
            ours = ((exe in ('ciadpi', CIADPI_NAME) and port_re.search(command)) or
                    (exe in ('sing-box', SINGBOX_NAME) and self.singbox_config in command))
            if ours and pid.isdigit() and int(pid) != os.getpid():
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    killed.append(pid)
                except OSError:
                    pass
        return killed

    def kill_stale(self):
        """Kill ciadpi/sing-box instances this bot left behind (our ports / our config), nothing else."""
        if MAC:
            killed = self._kill_stale_mac()
            if killed:
                log.warning(LL('Old DPI processes closed: %s', 'Eski DPI süreçleri kapatıldı: %s'), ', '.join(killed))
                time.sleep(0.5)
            return killed
        script = (
            "Get-CimInstance Win32_Process | Where-Object { "
            "($_.Name -in @('ciadpi.exe', '%s') -and $_.CommandLine -match '-p\\s+%d(\\s|$)') -or "
            "($_.Name -in @('sing-box.exe', '%s') -and $_.CommandLine -like '*%s*') } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; $_.ProcessId }"
        ) % (CIADPI_NAME, self.ciadpi_port, SINGBOX_NAME, self.singbox_config)
        out = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        killed = [p for p in out.stdout.split() if p.isdigit()]
        if killed:
            log.warning(LL('Old DPI processes closed: %s', 'Eski DPI süreçleri kapatıldı: %s'), ', '.join(killed))
            time.sleep(0.5)
        return killed

    def _spawn(self, name):
        proc = subprocess.Popen(self._commands()[name], **_POPEN_FLAGS,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if self._job and not self._k32.AssignProcessToJobObject(self._job, int(proc._handle)):
            log.error(LL('%s could not be added to the job object: %s', "%s job object'e eklenemedi: %s"), name, ctypes.WinError(ctypes.get_last_error()))
        self.procs[name] = proc
        log.debug(LL('%s started (pid %s)', '%s başlatıldı (pid %s)'), name, proc.pid)
        return proc

    def stop_one(self, name, timeout=5):
        proc = self.procs.pop(name, None)
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()

    def wait_port(self, port, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _port_open(port, timeout=0.3):
                return True
            time.sleep(0.1)
        return False

    def start(self, timeout=10.0):
        if not self.strategy:
            raise SystemExit(L('No DPI setting (strategy). Settings > DPI > "Find" searches for one that works here.',
                               'DPI ayarı (strateji) yok. Ayarlar > DPI > "Bul" ile bu ağda çalışanı ara.'))
        self.check_files()
        self.kill_stale()
        for port in (self.ciadpi_port, self.singbox_port):
            if _port_open(port):
                raise SystemExit(L(f'Port {port} is used by another program.',
                                   f'Port {port} başka bir program tarafından kullanılıyor.'))
        self._spawn('ciadpi')
        self._spawn('sing-box')
        log.info(LL('DPI strategy: %s', 'DPI stratejisi: %s'), self.strategy)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _port_open(self.ciadpi_port) and _port_open(self.singbox_port):
                self.started_at = time.time()
                log.info(LL('DPI proxy ready: %s', 'DPI proxy hazır: %s'), self.proxy_url)
                print(L('DPI proxy ready', 'DPI proxy hazır') + f': {self.proxy_url}')
                return
            time.sleep(0.2)
        self.stop()
        raise SystemExit(L('DPI proxy could not be started (ciadpi / sing-box).',
                           'DPI proxy başlatılamadı (ciadpi / sing-box).'))

    def close(self):
        """Close the job handle: Windows kills whatever is still in it (used by the finder)."""
        if self._job:
            self._k32.CloseHandle(wintypes.HANDLE(self._job))
            self._job = None

    def stop(self):
        if self._watchdog_task:
            self._watchdog_task.cancel()
        for name, proc in self.procs.items():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                log.info(LL('%s stopped', '%s durduruldu'), name)

    def status(self):
        return {name: (proc.poll() is None) for name, proc in self.procs.items()}

    def start_watchdog(self, interval=15.0):
        if self._watchdog_task is None:
            self._watchdog_task = asyncio.ensure_future(self._watchdog(interval))

    async def _watchdog(self, interval):
        while True:
            await asyncio.sleep(interval)
            await self._check_once()

    async def _check_once(self):
        for name, proc in list(self.procs.items()):
            if proc.poll() is None:
                continue
            self.restarts[name] += 1
            now = time.time()
            recent = [t for t in self.restart_times[name] if now - t < self.crash_alert_window] + [now]
            self.restart_times[name] = recent
            # A single crash is handled quietly (warning only); repeated crashes alert below.
            log.warning(LL('%s exited (exit code %s), restarting (#%d)', '%s kapanmış (çıkış kodu %s), yeniden başlatılıyor (#%d)'),
                        name, proc.returncode, self.restarts[name])
            try:
                self._spawn(name)
            except Exception:
                log.exception(LL('%s could not be restarted', '%s yeniden başlatılamadı'), name)   # ERROR -> alerted by the log handler
                continue
            if len(recent) > self.crash_alert_count and self.alert is not None:
                await self.alert(f'dpi_crashloop:{name}',
                                 T(f"⚠️ DPI problem: {name} crashed {len(recent)} times in the last "
                                   f"{self.crash_alert_window // 60} minutes and was restarted.\n"
                                   f"The DPI strategy may no longer work. Details: logs\\bot.log",
                                   f"⚠️ DPI sorunu: {name} son {self.crash_alert_window // 60} dakikada "
                                   f"{len(recent)} kez çöktü ve yeniden başlatıldı.\n"
                                   f"DPI stratejisi artık çalışmıyor olabilir. Ayrıntı: logs\\bot.log"))
