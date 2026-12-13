"""vpn_heal tests: restart qBittorrent only after gluetun rebuilt the tunnel.

    uv run --no-sync python -m unittest discover -s services/media-concierge/tests
"""
import subprocess
import unittest

from media_concierge import vpn_heal

STARTED = "2026-12-13T01:23:28.2Z"


class FakeDocker:
    def __init__(self, gluetun_logs="", running="true", inspect_rc=0, restart_rc=0):
        self.gluetun_logs = gluetun_logs
        self.running = running
        self.inspect_rc = inspect_rc
        self.restart_rc = restart_rc
        self.calls = []

    def __call__(self, *cmd):
        self.calls.append(cmd)
        if cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, self.inspect_rc, f"{self.running} {STARTED}\n", "")
        if cmd[1] == "logs":
            assert cmd[2:4] == ("--since", STARTED)
            return subprocess.CompletedProcess(cmd, 0, "", self.gluetun_logs)
        if cmd[1] == "restart":
            return subprocess.CompletedProcess(cmd, self.restart_rc, "", "boom" if self.restart_rc else "")
        raise AssertionError(cmd)

    def restarts(self):
        return [c for c in self.calls if c[1] == "restart"]


UP = "INFO [ip getter] Public IP address is 37.19.200.155 (United States, Texas, Dallas)\n"


class VpnHealTest(unittest.TestCase):
    def test_restarts_after_reconnect(self):
        d = FakeDocker(gluetun_logs="WARN [vpn] restarting VPN\n" + UP)
        self.assertTrue(vpn_heal.VpnHeal().tick(d, now=1000))
        self.assertEqual(d.restarts(), [("docker", "restart", "qbittorrent")])

    def test_quiet_when_no_reconnect(self):
        d = FakeDocker(gluetun_logs="INFO [healthcheck] healthy!\n")
        self.assertFalse(vpn_heal.VpnHeal().tick(d, now=1000))
        self.assertEqual(d.restarts(), [])

    def test_skips_when_qbit_not_running_or_missing(self):
        for d in (FakeDocker(gluetun_logs=UP, running="false"), FakeDocker(gluetun_logs=UP, inspect_rc=1)):
            self.assertFalse(vpn_heal.VpnHeal().tick(d, now=1000))
            self.assertEqual(d.restarts(), [])

    def test_rate_limits_checks_and_restarts(self):
        h = vpn_heal.VpnHeal()
        d = FakeDocker(gluetun_logs=UP)
        self.assertTrue(h.tick(d, now=1000))
        self.assertFalse(h.tick(d, now=1030))   # inside CHECK_SECS: no docker calls
        self.assertFalse(h.tick(d, now=1100))   # inside MIN_GAP_SECS: no restart
        self.assertTrue(h.tick(d, now=1000 + vpn_heal.MIN_GAP_SECS))
        self.assertEqual(len(d.restarts()), 2)

    def test_failed_restart_reports_false(self):
        d = FakeDocker(gluetun_logs=UP, restart_rc=1)
        self.assertFalse(vpn_heal.VpnHeal().tick(d, now=1000))


if __name__ == "__main__":
    unittest.main()
