"""Restart qBittorrent after gluetun reconnects the VPN.

Why (2026-12-12): qBittorrent shares gluetun's network namespace. When gluetun's
health check fails it tears the tunnel down and brings up a new one, and
qBittorrent (libtorrent) never recovers: its DHT stays at 0 nodes and torrents
stop finding peers until the container restarts. This happened in testing and
did not clear in 7+ minutes, even with qBittorrent bound to tun0. It is a known
gluetun + qBittorrent issue, and a restart is the usual fix.

Signal: gluetun logs "Public IP address is" each time a tunnel comes up. Any such
line newer than qBittorrent's own start means the tunnel was rebuilt under it.
Driven by the bot poller; checks at most every CHECK_SECS and never restarts
more often than MIN_GAP_SECS, so a flapping VPN can't cause a restart loop.
"""
from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable

QBIT = os.getenv("MEDIA_CONCIERGE_QBIT_CONTAINER", "qbittorrent")
GLUETUN = os.getenv("MEDIA_CONCIERGE_GLUETUN_CONTAINER", "gluetun")
CHECK_SECS = 60
MIN_GAP_SECS = 300
UP_MARK = "Public IP address is"

Run = Callable[..., subprocess.CompletedProcess]


def _run(*cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)


def reconnected_since_start(run: Run = _run) -> bool:
    """True if gluetun brought a tunnel up after qBittorrent started."""
    r = run("docker", "inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}", QBIT)
    if r.returncode != 0:
        return False
    running, _, started = r.stdout.strip().partition(" ")
    if running != "true" or not started:
        return False
    logs = run("docker", "logs", "--since", started, GLUETUN)
    if logs.returncode != 0:
        return False
    return UP_MARK in logs.stdout + logs.stderr  # gluetun logs to stderr


class VpnHeal:
    def __init__(self) -> None:
        self.last_check = 0.0
        self.last_restart = 0.0

    def tick(self, run: Run = _run, now: float | None = None) -> bool:
        """Restart qBittorrent if the tunnel was rebuilt under it. True if restarted."""
        now = time.time() if now is None else now
        if now - self.last_check < CHECK_SECS:
            return False
        self.last_check = now
        if now - self.last_restart < MIN_GAP_SECS or not reconnected_since_start(run):
            return False
        r = run("docker", "restart", QBIT)
        self.last_restart = now
        if r.returncode == 0:
            print(f"vpn-heal: gluetun reconnected; restarted {QBIT}", flush=True)
            return True
        print(f"vpn-heal: docker restart {QBIT} failed: {r.stderr.strip()[:200]}", flush=True)
        return False
