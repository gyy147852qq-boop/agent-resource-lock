#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end tests for reslock.  Run: python -m unittest discover -s tests -v"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reslock.py"
HOST = socket.gethostname()


class ReslockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reslock-test-")
        self.env = dict(os.environ, RESLOCK_HOME=self.tmp)
        self.env.pop("RESLOCK_CONFIG", None)
        r = self.cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.cfg = Path(self.tmp) / "config.json"
        cfg = json.loads(self.cfg.read_text(encoding="utf-8"))
        cfg["resources"] = {
            "cpu": {"capacity": 100},
            "gpu": {"capacity": 1},
            "ram": {"capacity": 8192},
        }
        cfg["presets"] = {
            "full": {"cpu": 100, "gpu": 1, "ram": 4096},
            "cpu60": {"cpu": 60},
            "cpu50": {"cpu": 50},
            "cpu40": {"cpu": 40},
            "blender-render": {"cpu": 100, "gpu": 1, "ram": 4096},
        }
        self.cfg.write_text(json.dumps(cfg), encoding="utf-8")
        self._procs = []

    def tearDown(self):
        for p in self._procs:
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(p.pid), "/T", "/F"],
                        capture_output=True,
                        timeout=15,
                    )
                else:
                    p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=5)
            except Exception:
                pass
            for stream in (p.stdout, p.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------- #
    def cli(self, *args, timeout=40):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def cli_bg(self, *args):
        p = subprocess.Popen(
            [sys.executable, str(SCRIPT), *args],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self._procs.append(p)
        return p

    def status(self):
        r = self.cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def acquire(self, *args):
        r = self.cli("acquire", *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for line in r.stdout.splitlines():
            if line.startswith("RESLOCK_LEASE_ID="):
                return line.split("=", 1)[1].strip()
        self.fail("no lease id in output: " + r.stdout)

    def wait_until(self, pred, timeout=15.0, interval=0.15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(interval)
        return False

    def write_lease(self, lid, needs, pid, hb_ago=10.0, mode="run"):
        d = Path(self.tmp) / "leases"
        d.mkdir(parents=True, exist_ok=True)
        now = time.time()
        (d / ("%s.json" % lid)).write_text(
            json.dumps(
                {
                    "id": lid,
                    "label": "fake-" + lid,
                    "mode": mode,
                    "pid": pid,
                    "host": HOST,
                    "needs": needs,
                    "created_at": now - hb_ago - 5,
                    "heartbeat_at": now - hb_ago,
                    "ttl": 30,
                }
            ),
            encoding="utf-8",
        )

    # -- tests ------------------------------------------------------------- #
    def test_status_json_shape(self):
        s = self.status()
        self.assertIn("resources", s)
        self.assertIn("leases", s)
        self.assertIn("waiters", s)
        self.assertEqual(s["resources"]["cpu"]["capacity"], 100)
        self.assertEqual(s["resources"]["gpu"]["free"], 1.0)
        self.assertEqual(s["leases"], [])

    def test_run_acquires_releases_and_propagates_exit(self):
        r = self.cli(
            "run", "-p", "full", "--label", "t1", "--",
            sys.executable, "-c", "print('hello-from-child')",
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("hello-from-child", r.stdout)
        self.assertEqual(self.status()["leases"], [])

        r = self.cli(
            "run", "-p", "cpu40", "--",
            sys.executable, "-c", "import sys; sys.exit(3)",
        )
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.status()["leases"], [])

        h = self.cli("history", "--limit", "50")
        self.assertEqual(h.returncode, 0)
        self.assertIn("acquired", h.stdout)
        self.assertIn("exit=3", h.stdout)

    def test_run_command_not_found(self):
        r = self.cli("run", "-p", "cpu40", "--", "definitely_not_a_real_command_xyz")
        self.assertEqual(r.returncode, 127)
        self.assertEqual(self.status()["leases"], [])

    def test_busy_then_blocks_and_release_frees_capacity(self):
        lid = self.acquire("-p", "full", "--label", "holder", "--ttl", "60")
        r = self.cli("run", "-p", "cpu40", "--", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("RESOURCE_BUSY", r.stdout)

        rel = self.cli("release", lid)
        self.assertEqual(rel.returncode, 0, rel.stdout)
        r = self.cli("run", "-p", "full", "--", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.status()["leases"], [])

    def test_weighted_cpu_pool(self):
        l1 = self.acquire("-p", "cpu60", "--label", "a")
        l2 = self.acquire("-p", "cpu40", "--label", "b")
        s = self.status()
        self.assertEqual(sorted(l["id"] for l in s["leases"]), sorted([l1, l2]))
        self.assertAlmostEqual(s["resources"]["cpu"]["used"], 100.0)
        self.assertEqual(s["resources"]["cpu"]["free"], 0.0)

        r = self.cli("acquire", "-p", "cpu40")
        self.assertEqual(r.returncode, 75)
        self.cli("release", l1)
        l3 = self.acquire("-p", "cpu50", "--label", "c")
        self.assertTrue(l3)

    def test_all_or_nothing_multi_resource(self):
        g = self.acquire("-r", "gpu", "--label", "gpu-holder")
        r = self.cli("acquire", "-p", "full")
        self.assertEqual(r.returncode, 75)
        s = self.status()
        self.assertAlmostEqual(s["resources"]["cpu"]["used"] + s["resources"]["gpu"]["used"] * 100, 100.0)
        # the failed request must not have leaked any cpu/ram claim
        self.assertEqual(len(s["leases"]), 1)
        self.cli("release", g)

    def test_implicit_exclusive_resource(self):
        l1 = self.acquire("-r", "blender", "--label", "blender-a")
        r = self.cli("acquire", "-r", "blender", "--label", "blender-b")
        self.assertEqual(r.returncode, 75)
        self.cli("release", l1)
        l2 = self.acquire("-r", "blender", "--label", "blender-b")
        self.assertTrue(l2)

    def test_dead_run_lease_is_reclaimed_automatically(self):
        self.write_lease("dead00000001", {"cpu": 100.0, "gpu": 1.0}, pid=999999, hb_ago=10.0)
        r = self.cli("acquire", "-p", "full", "--label", "next")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_reap_command_removes_stale_leases_and_waiters(self):
        self.write_lease("dead00000002", {"cpu": 100.0}, pid=999999, hb_ago=10.0)
        q = Path(self.tmp) / "queue"
        q.mkdir(parents=True, exist_ok=True)
        (q / "wdead.json").write_text(
            json.dumps(
                {
                    "id": "wdead",
                    "seq": 1,
                    "pid": 999999,
                    "host": HOST,
                    "needs": {"cpu": 50.0},
                    "label": "dead-waiter",
                    "created_at": time.time() - 120,
                    "heartbeat_at": time.time() - 120,
                    "ttl": 60,
                }
            ),
            encoding="utf-8",
        )
        r = self.cli("reap")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("REAPED leases=1 waiters=1", r.stdout)
        s = self.status()
        self.assertEqual(s["stale"], [])
        self.assertEqual(s["leases"], [])
        self.assertEqual(s["waiters"], [])

    def test_manual_lease_expires_by_ttl(self):
        self.acquire("-p", "full", "--label", "short", "--ttl", "3")
        time.sleep(3.5)
        r = self.cli("acquire", "-p", "full", "--label", "after-expiry")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_renew_extends_and_release_missing(self):
        lid = self.acquire("-p", "cpu40", "--label", "renewable", "--ttl", "3")
        time.sleep(1.0)
        r = self.cli("renew", lid, "--ttl", "20")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        time.sleep(2.5)  # past the original 3 s TTL
        s = self.status()
        self.assertEqual([l["id"] for l in s["leases"]], [lid])
        self.assertEqual(self.cli("release", lid).returncode, 0)
        self.assertEqual(self.cli("release", lid).returncode, 1)

    def test_waiter_is_fifo_for_non_blocking_callers(self):
        holder = self.acquire("-p", "cpu50", "--label", "holder", "--ttl", "60")
        w = self.cli_bg("acquire", "-p", "full", "--label", "waiter", "--wait", "15", "--ttl", "30")
        self.assertTrue(
            self.wait_until(lambda: len(self.status()["waiters"]) == 1),
            "waiter never registered",
        )
        # 50% cpu is free and would fit, but FIFO says: queue behind the earlier waiter.
        r = self.cli("acquire", "-p", "cpu40", "--label", "barger")
        self.assertEqual(r.returncode, 75, "non-blocking caller barged ahead of a waiter")

        self.cli("release", holder)
        self.assertTrue(
            self.wait_until(lambda: len(self.status()["leases"]) == 1),
            "waiter did not acquire after holder released",
        )
        s = self.status()
        self.assertEqual(s["leases"][0]["label"], "waiter")
        self.assertEqual(s["waiters"], [])
        out = w.communicate(timeout=15)[0]
        self.assertIn("RESLOCK_LEASE_ID=", out)

    def test_run_wait_times_out_with_75(self):
        self.acquire("-p", "full", "--label", "holder", "--ttl", "60")
        t0 = time.time()
        r = self.cli("run", "-p", "cpu40", "--wait", "1.2", "--", sys.executable, "-c", "pass")
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("RESOURCE_BUSY", r.stdout)
        self.assertLess(time.time() - t0, 20)

    def test_run_waits_and_then_runs(self):
        holder = self.acquire("-p", "full", "--label", "holder", "--ttl", "60")
        p = self.cli_bg(
            "run", "-p", "cpu40", "--label", "queued-run", "--wait", "20", "--",
            sys.executable, "-c", "print('ran-after-release')",
        )
        self.assertTrue(self.wait_until(lambda: len(self.status()["waiters"]) == 1))
        self.cli("release", holder)
        out, err = p.communicate(timeout=25)
        self.assertEqual(p.returncode, 0, out + err)
        self.assertIn("ran-after-release", out)
        self.assertEqual(self.status()["leases"], [])

    def test_run_timeout_kills_own_tree(self):
        t0 = time.time()
        r = self.cli(
            "run", "-p", "cpu40", "--timeout", "1", "--",
            sys.executable, "-c", "import time; time.sleep(30)",
            timeout=30,
        )
        self.assertEqual(r.returncode, 124, r.stdout + r.stderr)
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(self.status()["leases"], [])

    def test_killed_run_wrapper_is_reclaimed(self):
        p = self.cli_bg(
            "run", "-p", "full", "--label", "doomed", "--",
            sys.executable, "-c", "import time; time.sleep(25)",
        )
        self.assertTrue(self.wait_until(lambda: len(self.status()["leases"]) == 1))
        pid = self.status()["leases"][0]["pid"]
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            os.kill(pid, 9)
            # Reap the dead wrapper like a real parent shell would; the lease
            # must still be reclaimed when pid_alive() sees the zombie/exit.
        try:
            p.wait(timeout=10)
        except Exception:
            pass
        self.assertTrue(
            self.wait_until(
                lambda: self.cli("acquire", "-p", "full", "--label", "after-crash").returncode == 0,
                timeout=15,
            ),
            "lease of killed wrapper was never reclaimed",
        )

    def test_need_overrides_preset(self):
        lid = self.acquire("-p", "full", "--need", "cpu=40", "--label", "override")
        s = self.status()
        lease = [l for l in s["leases"] if l["id"] == lid][0]
        self.assertEqual(lease["needs"]["cpu"], 40.0)
        self.assertEqual(lease["needs"]["gpu"], 1.0)

    def test_invalid_requests(self):
        self.assertEqual(self.cli("acquire", "-p", "nope").returncode, 2)
        self.assertEqual(self.cli("acquire").returncode, 2)
        self.assertEqual(self.cli("acquire", "--need", "cpu=500").returncode, 2)
        self.assertEqual(self.cli("acquire", "--need", "cpu=abc").returncode, 2)
        r = self.cli("run", "-p", "cpu40", "--")
        self.assertEqual(r.returncode, 2)

    def test_config_and_doctor(self):
        r = self.cli("config")
        self.assertEqual(r.returncode, 0)
        self.assertIn(str(self.cfg.resolve()), r.stdout)
        r = self.cli("doctor")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("overall: OK", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)