"""Find a ciadpi strategy that gets through this network's DPI, the way DPIscord does it.

DPIscord (github.com/alimali54/dpiscord, windows/DPIscord.bat) walks byedpi/strategies.txt top to
bottom, starts ciadpi with each line and keeps the first one for which
`curl -I --socks5 ... https://discord.com/api/v9/experiments` connects. This does the same, but:
- on its own test ports (8868/8869), so the running bot (8858/8859) and the DPIscord app (8848/8849)
  are never touched; DPIscord's `taskkill /im ciadpi.exe` would kill both (the bot's copies are renamed dt-*.exe for that reason too);
- through the same chain the bot uses (sing-box HTTP proxy -> ciadpi), not ciadpi alone;
- checking discord.com and the gateway host; a strategy passes when the TLS handshake completes and
  an HTTP answer comes back (any status, like curl -I without -f);
- all test processes sit in a kill-on-close Job Object: cancelling or a crash leaves nothing behind.

Run from source for a console check:  python dpi_finder.py [start_index]
"""
import logging
import os
import socket
import ssl
import tempfile
import threading
import time

from dpi import DpiManager, write_singbox_config
from i18n import LL, L
from paths import STRATEGIES_PATH

log = logging.getLogger('dpi_finder')

TEST_CIADPI_PORT = 8868
TEST_SINGBOX_PORT = 8869
TEST_TARGETS = (('discord.com', '/api/v9/experiments'), ('gateway.discord.gg', '/'))
PROBE_TIMEOUT = 5.0


def load_strategies(path=STRATEGIES_PATH):
    """Non-empty lines, comments (#) skipped, duplicates removed, order kept."""
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            lines = [line.strip() for line in f]
    except OSError:
        return []
    seen, out = set(), []
    for line in lines:
        if line and not line.startswith('#') and line not in seen:
            seen.add(line)
            out.append(line)
    return out


def _read_until(sock, marker, deadline, limit=65536):
    data = b''
    while marker not in data:
        if time.time() > deadline or len(data) > limit:
            raise socket.timeout('timed out')
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError('closed')
        data += chunk
    return data


def probe(proxy_port, host, path, timeout=PROBE_TIMEOUT):
    """HTTPS HEAD through the HTTP proxy on proxy_port. True if TLS completed and an HTTP answer came back."""
    deadline = time.time() + timeout
    try:
        with socket.create_connection(('127.0.0.1', proxy_port), timeout=timeout) as raw:
            raw.settimeout(max(0.5, deadline - time.time()))
            raw.sendall(f'CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n'.encode())
            head = _read_until(raw, b'\r\n\r\n', deadline)
            if b' 200' not in head.split(b'\r\n', 1)[0]:
                return False
            ctx = ssl.create_default_context()
            with ctx.wrap_socket(raw, server_hostname=host) as tls:
                tls.settimeout(max(0.5, deadline - time.time()))
                tls.sendall((f'HEAD {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: Mozilla/5.0\r\n'
                             f'Connection: close\r\n\r\n').encode())
                answer = _read_until(tls, b'\r\n', deadline)
                return answer.startswith(b'HTTP/')
    except (OSError, ssl.SSLError, ConnectionError):
        return False


def probe_all(proxy_port, timeout=PROBE_TIMEOUT):
    return all(probe(proxy_port, host, path, timeout) for host, path in TEST_TARGETS)


class StrategyFinder:
    """run() blocks (call it from a worker thread). on_progress(index, total, strategy) before each test."""

    def __init__(self, strategies=None, on_progress=None, cancel=None):
        self.strategies = load_strategies() if strategies is None else list(strategies)
        self.on_progress = on_progress or (lambda i, n, s: None)
        self.cancel = cancel or threading.Event()

    def run(self, start_index=0):
        """(index, strategy) of the first working strategy, or None (none worked / cancelled).
        Raises SystemExit if the DPI files are missing or sing-box won't start."""
        if not self.strategies:
            raise SystemExit(L('Strategy list is empty or missing', 'Strateji listesi boş ya da yok') + f': {STRATEGIES_PATH}')
        config = os.path.join(tempfile.gettempdir(), 'DiscordTracker-dpitest-sing-box.json')
        mgr = DpiManager(strategy=self.strategies[0], ciadpi_port=TEST_CIADPI_PORT,
                         singbox_port=TEST_SINGBOX_PORT, singbox_config=config)
        try:
            write_singbox_config(config, TEST_CIADPI_PORT, TEST_SINGBOX_PORT)
            mgr.check_files()
            mgr.kill_stale()
            mgr._spawn('sing-box')
            if not mgr.wait_port(TEST_SINGBOX_PORT, 10):
                raise SystemExit(L('sing-box could not be started for the test.', 'sing-box test için başlatılamadı.'))
            total = len(self.strategies)
            for index in range(start_index, total):
                if self.cancel.is_set():
                    return None
                strategy = self.strategies[index]
                self.on_progress(index, total, strategy)
                mgr.strategy = strategy
                proc = mgr._spawn('ciadpi')
                ok = False
                if mgr.wait_port(TEST_CIADPI_PORT, 2.0) and proc.poll() is None and not self.cancel.is_set():
                    ok = probe_all(TEST_SINGBOX_PORT)
                mgr.stop_one('ciadpi')
                log.info(LL('DPI test %d/%d %s: %s', 'DPI testi %d/%d %s: %s'), index + 1, total,
                         LL('worked', 'çalıştı') if ok else LL('failed', 'olmadı'), strategy)
                if ok:
                    return index, strategy
            return None
        finally:
            mgr.stop()
            mgr.close()
            try:
                os.remove(config)
            except OSError:
                pass


if __name__ == '__main__':
    import sys
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    finder = StrategyFinder(on_progress=lambda i, n, s: print(f'{i + 1}/{n}: {s}', flush=True))
    t0 = time.time()
    print(L('result:', 'sonuç:'), finder.run(start), f"({time.time() - t0:.1f} {L('s', 'sn')})")
