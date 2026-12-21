#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end tests for reslock v2.  Run: python -m unittest discover -s tests -v"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reslock.py"
PY = sys.executable


class ReslockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="reslock-test-")
        self.env = dict(os.environ, RESLOCK_HOME=self.tmp)
        self.env.pop("RESLOCK_CONFIG", None)
        r = self.cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg_file = Path(self.tmp) / "config.json"
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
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
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
        self._procs = []

    def tearDown(self):
        for p in self._procs:
            try:
                if p.poll() is None:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                                       capture_output=True, timeout=15)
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
            [PY, "-X", "utf8", str(SCRIPT), *args],
            env=self.env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )

    def cli_bg(self, *args):
        p = subprocess.Popen(
            [PY, "-X", "utf8", str(SCRIPT), *args],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        self._procs.append(p)
        return p

    def status(self):
        r = self.cli("status", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def wait_until(self, pred, timeout=15.0, interval=0.15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(interval)
        return False

    def spawn_holder(self, need_args, sleep=5.0, label="holder"):
        """Start `reslock run ... sleep` in the background and wait for its lease."""
        code = "import time; time.sleep(%r)" % sleep
        p = self.cli_bg("run", *need_args, "--label", label, "--", PY, "-c", code)
        self.assertTrue(self.wait_until(lambda: len(self.status()["leases"]) >= 1),
                        "holder lease never appeared")
        return p

    # -- tests ------------------------------------------------------------- #
    def test_status_json_shape(self):
        s = self.status()
        self.assertEqual(s["version"], "2.2.0")
        self.assertEqual(s["resources"]["cpu"]["capacity"], 100)
        self.assertEqual(s["resources"]["gpu"]["free"], 1.0)
        self.assertEqual(s["leases"], [])
        self.assertEqual(s["waiters"], [])

    def test_run_passes_exit_code_and_releases(self):
        r = self.cli("run", "-p", "full", "--label", "t1", "--",
                     PY, "-c", "print('from-child')")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("from-child", r.stdout)
        self.assertIn("RESLOCK acquired", r.stderr)
        self.assertIn("RESLOCK released", r.stderr)

        r = self.cli("run", "-p", "cpu40", "--", PY, "-c", "import sys; sys.exit(3)")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.status()["leases"], [])

    def test_run_command_not_found(self):
        r = self.cli("run", "-p", "cpu40", "--", "definitely_not_a_real_command_xyz")
        self.assertEqual(r.returncode, 127)
        self.assertEqual(self.status()["leases"], [])

    def test_busy_returns_75_then_runs_after_holder_exits(self):
        holder = self.spawn_holder(["-p", "full"], sleep=4, label="A")
        s = self.status()
        lease = s["leases"][0]
        self.assertEqual(lease["label"], "A")
        self.assertEqual(lease["needs"]["cpu"], 100.0)
        self.assertEqual(s["resources"]["cpu"]["free"], 0.0)

        r = self.cli("run", "-p", "cpu40", "--label", "B", "--", PY, "-c", "print('nope')")
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("RESOURCE_BUSY", r.stdout)
        self.assertIn("A", r.stdout)  # names the holder

        r = self.cli("run", "-p", "cpu40", "--label", "B", "--wait", "15", "--",
                     PY, "-c", "print('ran-after-A')")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ran-after-A", r.stdout)
        self.assertEqual(holder.wait(timeout=15), 0)
        self.assertEqual(self.status()["leases"], [])

    def test_weighted_cpu_pool(self):
        self.spawn_holder(["-p", "cpu60"], sleep=6, label="h1")
        h2 = self.cli_bg("run", "-p", "cpu40", "--label", "h2", "--",
                         PY, "-c", "import time; time.sleep(6)")
        self.assertTrue(self.wait_until(lambda: len(self.status()["leases"]) == 2),
                        "second lease never appeared")
        s = self.status()
        self.assertAlmostEqual(s["resources"]["cpu"]["used"], 100.0)
        self.assertEqual(s["resources"]["cpu"]["free"], 0.0)
        r = self.cli("run", "-p", "cpu40", "--", PY, "-c", "pass")
        self.assertEqual(r.returncode, 75)
        h2.wait(timeout=15)

    def test_all_or_nothing_and_implicit_exclusive(self):
        self.spawn_holder(["-r", "gpu"], sleep=5, label="gpu-holder")
        r = self.cli("run", "-p", "full", "--", PY, "-c", "pass")
        self.assertEqual(r.returncode, 75)
        s = self.status()
        self.assertEqual(len(s["leases"]), 1)
        self.assertEqual(s["resources"]["cpu"]["used"], 0.0)  # no partial claim leaked

    def test_implicit_exclusive_resource(self):
        self.spawn_holder(["-r", "blender"], sleep=5, label="blender-A")
        r = self.cli("run", "-r", "blender", "--", PY, "-c", "pass")
        self.assertEqual(r.returncode, 75)
        self.assertIn("blender", r.stdout)

    def test_fifo_waiter_blocks_barging_and_runs_on_release(self):
        holder = self.spawn_holder(["-p", "cpu50"], sleep=4, label="A")
        w = self.cli_bg("run", "-p", "full", "--label", "waiter", "--wait", "20", "--",
                        PY, "-c", "print('B ran')")
        self.assertTrue(self.wait_until(lambda: len(self.status()["waiters"]) == 1),
                        "waiter never registered")
        # 50 % cpu is free and would fit, but FIFO says queue behind the waiter.
        r = self.cli("run", "-p", "cpu40", "--label", "barger", "--", PY, "-c", "pass")
        self.assertEqual(r.returncode, 75, "non-blocking caller barged ahead of a waiter")
        self.assertIn("queued behind waiter", r.stdout)

        out, err = w.communicate(timeout=25)
        self.assertEqual(w.returncode, 0, out + err)
        self.assertIn("B ran", out)
        self.assertIn("WAITING resource busy", err)
        self.assertEqual(holder.wait(timeout=15), 0)
        self.assertEqual(self.status()["leases"], [])
        self.assertEqual(self.status()["waiters"], [])

    def test_wait_timeout_returns_75(self):
        self.spawn_holder(["-p", "full"], sleep=4, label="A")
        t0 = time.time()
        r = self.cli("run", "-p", "cpu40", "--wait", "1.2", "--", PY, "-c", "pass")
        self.assertEqual(r.returncode, 75, r.stdout + r.stderr)
        self.assertIn("timed out after", r.stdout)
        self.assertLess(time.time() - t0, 12)

    def test_killed_wrapper_lease_is_reclaimed(self):
        p = self.cli_bg("run", "-p", "full", "--label", "doomed", "--",
                        PY, "-c", "import time; time.sleep(20)")
        self.assertTrue(self.wait_until(lambda: len(self.status()["leases"]) == 1))
        pid = self.status()["leases"][0]["pid"]
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
        else:
            # Kill only the wrapper and do NOT reap it: on POSIX it becomes a
            # zombie, which must still count as dead so the lease is reclaimed.
            os.kill(pid, 9)
        r = self.cli("run", "-p", "full", "--label", "after-crash", "--wait", "10", "--",
                     PY, "-c", "print('reclaimed')")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("reclaimed", r.stdout)

    def test_reap_automatic_on_status(self):
        leases = Path(self.tmp) / "leases"
        leases.mkdir(parents=True, exist_ok=True)
        (leases / "deadbeef0001.json").write_text(json.dumps({
            "id": "deadbeef0001", "label": "ghost", "pid": 999999,
            "needs": {"cpu": 100.0}, "created_at": time.time() - 10,
        }), encoding="utf-8")
        s = self.status()
        self.assertEqual(s["leases"], [])
        self.assertFalse((leases / "deadbeef0001.json").exists())

    def test_need_overrides_preset_and_invalid_requests(self):
        p = self.cli_bg("run", "-p", "full", "--need", "cpu=40", "--label", "override", "--",
                        PY, "-c", "import time; time.sleep(4)")
        self.assertTrue(self.wait_until(lambda: len(self.status()["leases"]) == 1))
        lease = self.status()["leases"][0]
        self.assertEqual(lease["needs"]["cpu"], 40.0)
        self.assertEqual(lease["needs"]["gpu"], 1.0)
        self.assertEqual(lease["label"], "override")
        self.assertIn("override", self.cli("status").stdout)
        p.wait(timeout=15)

        self.assertEqual(self.cli("run", "-p", "nope", "--", PY, "-c", "pass").returncode, 2)
        self.assertEqual(self.cli("run", "--", PY, "-c", "pass").returncode, 2)
        self.assertEqual(self.cli("run", "--need", "cpu=500", "--", PY, "-c", "pass").returncode, 2)
        self.assertEqual(self.cli("run", "--need", "cpu=abc", "--", PY, "-c", "pass").returncode, 2)
        self.assertEqual(self.cli("run", "-p", "cpu40", "--").returncode, 2)
        self.assertEqual(self.cli("acquire", "-p", "cpu40").returncode, 2)  # v1 command removed

    def test_load_records_retries_transient_read_error(self):
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("reslock_mod", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        folder = Path(self.tmp) / "leases"
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / "abc123.json"
        f.write_text(json.dumps({"id": "abc123", "pid": os.getpid(),
                                 "needs": {"cpu": 100.0}, "label": "h"}), encoding="utf-8")
        real_read = Path.read_text
        calls = {"n": 0}

        def flaky(path_self, *a, **kw):
            if path_self.name == "abc123.json" and calls["n"] < 2:
                calls["n"] += 1
                raise PermissionError(13, "simulated Windows replace window")
            return real_read(path_self, *a, **kw)

        with mock.patch.object(Path, "read_text", flaky):
            got = mod.load_records(folder)
        self.assertEqual(calls["n"], 2)
        self.assertEqual([r["id"] for r in got], ["abc123"])

    def test_config_command(self):
        r = self.cli("config")
        self.assertEqual(r.returncode, 0)
        self.assertIn(str((Path(self.tmp) / "config.json").resolve()), r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)