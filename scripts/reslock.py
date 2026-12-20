#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reslock - cross-session resource lease coordinator for AI agent tasks.

Multiple agent tasks / terminal sessions on one machine often share the same
CPU, GPU and RAM.  Without coordination they start heavy jobs (Blender render,
Godot capture, Unity build, ...) at the same time and freeze the machine.

reslock gives every heavy job a *lease* on a shared, file-based ledger:

  * declare what you need  (cpu=100, gpu=1, ram=6144 or a preset)
  * get it now, queue FIFO for it, or fail fast with exit code 75
  * the lease is renewed by a heartbeat while your command runs
  * it is released on exit, or reclaimed automatically if your task dies

Zero third-party dependencies.  Works on Windows, Linux and macOS (Python 3.8+).
State directory: %LOCALAPPDATA%\\AgentResourceLock on Windows,
~/.local/state/agent-resource-lock elsewhere; override with RESLOCK_HOME.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

VERSION = "1.0.0"
EXIT_OK = 0
EXIT_ERR = 2
EXIT_BUSY = 75
EXIT_TIMEOUT = 124

HOST = socket.gethostname()
DEFAULT_RUN_TTL = 30.0
DEFAULT_LEASE_TTL = 600.0
WAITER_TTL = 60.0
HEARTBEAT_MIN_INTERVAL = 1.0
MUTEX_STALE_AGE = 30.0
MUTEX_MISSING_META_STALE_AGE = 5.0
RUN_DEAD_GRACE = 3.0


# --------------------------------------------------------------------------- #
# platform helpers
# --------------------------------------------------------------------------- #
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _STILL_ACTIVE = 259

    def pid_alive(pid):
        """True if a process with this pid currently exists (Windows)."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        if pid <= 0:
            return False
        h = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            # ERROR_ACCESS_DENIED means the process exists but belongs to
            # someone else; treat it as alive so we never steal its lease.
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            if not _k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            _k32.CloseHandle(h)

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    def phy_ram_mb():
        m = _MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if _k32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return int(m.ullTotalPhys // (1024 * 1024))
        return 8192

else:

    def _is_zombie(pid):
        """A killed-but-not-yet-reaped process still answers kill(pid, 0).
        Treat zombies as dead so a SIGKILLed wrapper cannot hold a lease forever."""
        try:
            with open("/proc/%d/stat" % pid, "rb") as f:
                data = f.read()
            rp = data.rfind(b")")
            if rp != -1 and data[rp + 2:rp + 3] in (b"Z", b"X", b"x"):
                return True
        except OSError:
            pass
        if sys.platform == "darwin":
            try:
                out = subprocess.run(
                    ["ps", "-o", "stat=", "-p", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=3,
                ).stdout.strip()
                if out[:1] == "Z":
                    return True
            except Exception:
                pass
        return False

    def pid_alive(pid):
        """True if a process with this pid currently exists (POSIX)."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return not _is_zombie(pid)
        except OSError:
            return False
        return not _is_zombie(pid)

    def phy_ram_mb():
        try:
            with open("/proc/meminfo", "r", encoding="ascii") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) // 1024
        except OSError:
            pass
        try:
            return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")) // (1024 * 1024)
        except (ValueError, OSError, AttributeError):
            return 8192


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def now():
    return time.time()


def fmt_num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f.is_integer() else ("%g" % f)


def fmt_needs(needs):
    if not needs:
        return "-"
    return ",".join("%s=%s" % (k, fmt_num(v)) for k, v in needs.items())


def fmt_dur(sec):
    sec = max(0, int(round(float(sec))))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm%02ds" % (sec // 60, sec % 60)
    return "%dh%02dm" % (sec // 3600, (sec % 3600) // 60)


def die(msg, code=EXIT_ERR):
    print("reslock: " + msg, file=sys.stderr)
    raise SystemExit(code)


def state_dir():
    env = os.environ.get("RESLOCK_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
        return Path(base) / "AgentResourceLock"
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "state"
    return base / "agent-resource-lock"


def leases_dir():
    return state_dir() / "leases"


def queue_dir():
    return state_dir() / "queue"


def mutex_dir():
    return state_dir() / ".mutex"


def cfg_path():
    env = os.environ.get("RESLOCK_CONFIG")
    if env:
        return Path(env).expanduser().resolve()
    return state_dir() / "config.json"


def lease_path(lid):
    return leases_dir() / ("%s.json" % lid)


def waiter_path(wid):
    return queue_dir() / ("%s.json" % wid)


def atomic_write_json(path, data):
    """Write JSON via temp file + os.replace so readers never see half a file."""
    path = Path(path)
    tmp = path.with_name(".%s.%d.%s.tmp" % (path.name, os.getpid(), uuid.uuid4().hex[:6]))
    payload = json.dumps(data, ensure_ascii=False)
    last_exc = None
    for _ in range(4):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # Windows: target briefly opened by a reader
            last_exc = exc
            time.sleep(0.05)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    raise last_exc  # pragma: no cover


def append_history(entry):
    try:
        p = state_dir() / "history.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def default_config():
    ram = phy_ram_mb()
    budget = max(2048, (int(ram * 0.5) // 1024) * 1024)

    def clamp(v):
        return int(min(v, budget))

    return {
        "version": 1,
        "resources": {
            "cpu": {
                "capacity": 100,
                "unit": "%",
                "description": "CPU share in percent of the whole machine. 100 = saturates all cores.",
            },
            "gpu": {
                "capacity": 1,
                "unit": "slot",
                "description": "GPU slot. 1 = only one GPU-bound job at a time.",
            },
            "ram": {
                "capacity": budget,
                "unit": "MB",
                "description": "Memory budget in MB (defaults to 50% of physical RAM).",
            },
        },
        "presets": {
            "heavy": {"cpu": 100, "ram": clamp(8192)},
            "medium": {"cpu": 50, "ram": clamp(4096)},
            "light": {"cpu": 25, "ram": clamp(1024)},
            "gpu": {"gpu": 1, "cpu": 50, "ram": clamp(4096)},
            "blender-render": {"cpu": 100, "gpu": 1, "ram": clamp(6144)},
            "blender-light": {"cpu": 50, "ram": clamp(2048)},
            "godot-render": {"cpu": 100, "gpu": 1, "ram": clamp(4096)},
            "unity-build": {"cpu": 100, "ram": clamp(8192)},
        },
    }


def load_config(create=True):
    p = cfg_path()
    if p.exists():
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            die("config is not valid JSON: %s (%s)" % (p, exc))
        if not isinstance(cfg, dict) or not isinstance(cfg.get("resources"), dict):
            die("config missing a 'resources' object: %s" % p)
        if not isinstance(cfg.get("presets"), dict):
            cfg["presets"] = {}
        return cfg
    cfg = default_config()
    if create:
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(p, cfg)
        except OSError as exc:
            die("cannot create config %s: %s" % (p, exc))
    return cfg


def capacity_of(cfg, res):
    """Configured capacity, or None for implicit exclusive resources."""
    r = cfg.get("resources", {}).get(res)
    if r is None:
        return None
    try:
        return float(r.get("capacity", 1))
    except (TypeError, ValueError, AttributeError):
        return 1.0


# --------------------------------------------------------------------------- #
# cross-process mutex built on atomic mkdir()
# --------------------------------------------------------------------------- #
class MutexTimeout(RuntimeError):
    pass


class FileMutex:
    """Tiny cross-process mutex.  Critical sections are milliseconds long."""

    def __init__(self, timeout=15.0):
        self.dir = mutex_dir()
        self.timeout = timeout
        self.meta = {"pid": os.getpid(), "host": HOST, "created_at": now()}

    def is_stale(self):
        try:
            st = self.dir.stat()
        except OSError:
            return False
        try:
            meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return (now() - st.st_mtime) > MUTEX_MISSING_META_STALE_AGE
        try:
            created = float(meta.get("created_at", 0))
        except (TypeError, ValueError):
            created = 0.0
        if meta.get("host") == HOST and not pid_alive(meta.get("pid", 0)):
            return True
        return (now() - created) > MUTEX_STALE_AGE

    def __enter__(self):
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        deadline = now() + self.timeout
        while True:
            try:
                os.mkdir(self.dir)  # atomic: exactly one winner
                break
            except FileExistsError:
                if self.is_stale():
                    shutil.rmtree(self.dir, ignore_errors=True)
                    continue
                if now() >= deadline:
                    raise MutexTimeout("could not acquire state mutex: %s" % self.dir)
                time.sleep(0.02 + random.random() * 0.03)
            except OSError as exc:
                raise MutexTimeout("cannot create state mutex %s: %s" % (self.dir, exc))
        try:
            (self.dir / "meta.json").write_text(json.dumps(self.meta), encoding="utf-8")
        except OSError:
            pass
        return self

    def __exit__(self, *exc):
        try:
            (self.dir / "meta.json").unlink()
        except OSError:
            pass
        try:
            os.rmdir(self.dir)
        except OSError:
            shutil.rmtree(self.dir, ignore_errors=True)
        return False


# --------------------------------------------------------------------------- #
# leases and waiters
# --------------------------------------------------------------------------- #
def load_leases():
    out = []
    try:
        files = list(leases_dir().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and "id" in d and isinstance(d.get("needs"), dict):
            out.append(d)
    return out


def lease_alive(lease, t):
    """Liveness rules:
    - run lease on this host: alive while the wrapper pid exists; once the pid
      is gone it stays valid for a 3 s grace period, then can be reclaimed.
    - manual lease: alive until heartbeat_at + ttl.
    - foreign host: heartbeat based.
    """
    try:
        hb = float(lease.get("heartbeat_at", 0))
        ttl = float(lease.get("ttl", DEFAULT_LEASE_TTL))
    except (TypeError, ValueError):
        return False
    if lease.get("host") != HOST:
        return t < hb + ttl
    if lease.get("mode") == "run":
        if pid_alive(lease.get("pid", 0)):
            return True
        return t < hb + min(ttl, RUN_DEAD_GRACE)
    return t < hb + ttl


def expires_in(lease, t):
    """Seconds left; None means 'tied to a live local process'."""
    if lease.get("mode") == "run" and lease.get("host") == HOST and pid_alive(lease.get("pid", 0)):
        return None
    try:
        return max(0.0, float(lease.get("heartbeat_at", 0)) + float(lease.get("ttl", 0)) - t)
    except (TypeError, ValueError):
        return 0.0


def load_waiters_raw():
    out = []
    try:
        files = list(queue_dir().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and "id" in d and isinstance(d.get("needs"), dict):
            out.append(d)
    return out


def waiter_alive(w, t):
    try:
        hb = float(w.get("heartbeat_at", 0))
        ttl = float(w.get("ttl", WAITER_TTL))
    except (TypeError, ValueError):
        return False
    if w.get("host") == HOST and not pid_alive(w.get("pid", 0)):
        return False
    return t < hb + ttl


def reap_locked(t):
    """Delete dead leases / stale waiters.  Caller must hold the mutex."""
    reaped_l, reaped_w = [], []
    for lease in load_leases():
        if not lease_alive(lease, t):
            try:
                lease_path(lease["id"]).unlink()
            except OSError:
                pass
            reaped_l.append(lease)
            append_history(
                {
                    "ts": t,
                    "event": "expired",
                    "lease_id": lease.get("id"),
                    "label": lease.get("label", ""),
                    "needs": lease.get("needs", {}),
                    "age_s": round(t - float(lease.get("created_at", t)), 1),
                }
            )
    for w in load_waiters_raw():
        if not waiter_alive(w, t):
            try:
                waiter_path(w["id"]).unlink()
            except OSError:
                pass
            reaped_w.append(w)
    return reaped_l, reaped_w


def try_acquire(cfg, needs, label, mode, pid, ttl, waiter=None, workdir=None, cmd=None):
    """Atomic check-and-claim.  Returns (lease, None) or (None, busy_reason)."""
    my_wid = waiter["id"] if waiter else None
    my_seq = waiter["seq"] if waiter else None
    with FileMutex():
        t = now()
        reap_locked(t)
        active = [l for l in load_leases() if lease_alive(l, t)]

        # 1) FIFO: respect waiters that registered before us.
        for w in sorted(load_waiters_raw(), key=lambda x: x.get("seq", 0)):
            if not waiter_alive(w, t):
                continue
            if w.get("id") == my_wid:
                continue
            if my_seq is not None and w.get("seq", 0) >= my_seq:
                continue
            if set(w.get("needs", {})) & set(needs):
                return (
                    None,
                    "queued behind waiter %s (%s, needs=%s)"
                    % (w.get("id"), w.get("label", "?"), fmt_needs(w.get("needs", {}))),
                )

        # 2) Capacity for every requested resource (all-or-nothing).
        for res, amt in needs.items():
            cap = capacity_of(cfg, res)
            holders = [l for l in active if res in l.get("needs", {})]
            used = sum(float(l["needs"].get(res, 0)) for l in holders)
            if cap is None:
                if holders:
                    return (
                        None,
                        "%s is exclusively held by lease %s (%s)"
                        % (res, holders[0].get("id"), holders[0].get("label", "?")),
                    )
            elif used + float(amt) > cap + 1e-9:
                who = "; ".join("%s(%s)" % (l.get("id"), l.get("label", "?")) for l in holders) or "n/a"
                return (
                    None,
                    "%s needs %s but only %s/%s free (holders: %s)"
                    % (res, fmt_num(amt), fmt_num(max(0.0, cap - used)), fmt_num(cap), who),
                )

        # 3) Claim.
        lid = uuid.uuid4().hex[:12]
        lease = {
            "id": lid,
            "label": label,
            "mode": mode,
            "pid": int(pid),
            "host": HOST,
            "needs": {k: float(v) for k, v in needs.items()},
            "created_at": t,
            "heartbeat_at": t,
            "ttl": float(ttl),
            "cwd": workdir or os.getcwd(),
            "cmd": (cmd or "")[:300],
            "version": VERSION,
        }
        leases_dir().mkdir(parents=True, exist_ok=True)
        atomic_write_json(lease_path(lid), lease)
        if my_wid:
            try:
                waiter_path(my_wid).unlink()
            except OSError:
                pass
        append_history(
            {
                "ts": t,
                "event": "acquired",
                "lease_id": lid,
                "label": label,
                "mode": mode,
                "pid": int(pid),
                "needs": lease["needs"],
            }
        )
        return lease, None


def acquire_with_wait(cfg, needs, label, mode, pid, ttl, wait_s, cmd=None):
    """Acquire now or queue (FIFO) up to wait_s seconds.  Returns (lease, reason)."""
    waiter = None
    if wait_s and wait_s > 0:
        waiter = {"id": uuid.uuid4().hex[:10], "seq": time.time_ns()}
        queue_dir().mkdir(parents=True, exist_ok=True)
        t0 = now()
        atomic_write_json(
            waiter_path(waiter["id"]),
            {
                "id": waiter["id"],
                "seq": waiter["seq"],
                "pid": os.getpid(),
                "host": HOST,
                "needs": {k: float(v) for k, v in needs.items()},
                "label": label,
                "created_at": t0,
                "heartbeat_at": t0,
                "ttl": WAITER_TTL,
            },
        )
    deadline = now() + (wait_s or 0)
    last_touch = now()
    announced = False
    try:
        while True:
            lease, reason = try_acquire(cfg, needs, label, mode, pid, ttl, waiter=waiter, cmd=cmd)
            if lease:
                return lease, None
            if not wait_s or wait_s <= 0:
                return None, reason
            if not announced:
                print("WAITING resource busy: %s" % reason, file=sys.stderr, flush=True)
                announced = True
            if now() >= deadline:
                return None, "timed out after %ss; last blocker: %s" % (fmt_num(wait_s), reason)
            if waiter and now() - last_touch >= 5.0:
                p = waiter_path(waiter["id"])
                try:
                    w = json.loads(p.read_text(encoding="utf-8"))
                    w["heartbeat_at"] = now()
                    atomic_write_json(p, w)
                except (OSError, ValueError):
                    pass
                last_touch = now()
            time.sleep(0.35 + random.random() * 0.3)
    finally:
        if waiter:
            try:
                waiter_path(waiter["id"]).unlink()
            except OSError:
                pass


def release_lease(lid, event="released", extra=None):
    with FileMutex():
        p = lease_path(lid)
        if not p.exists():
            return None
        try:
            lease = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            lease = {"id": lid, "needs": {}}
        try:
            p.unlink()
        except OSError:
            pass
        entry = {
            "ts": now(),
            "event": event,
            "lease_id": lid,
            "label": lease.get("label", ""),
            "needs": lease.get("needs", {}),
        }
        if extra:
            entry.update(extra)
        append_history(entry)
        return lease


class LeaseHeartbeat(threading.Thread):
    """Refreshes heartbeat_at of a run lease while the wrapped command lives."""

    def __init__(self, lease_id, interval):
        super().__init__(daemon=True, name="reslock-hb-%s" % lease_id)
        self.lease_id = lease_id
        self.interval = max(HEARTBEAT_MIN_INTERVAL, interval)
        self._stop_evt = threading.Event()

    def run(self):
        p = lease_path(self.lease_id)
        while not self._stop_evt.wait(self.interval):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                data["heartbeat_at"] = now()
                atomic_write_json(p, data)
            except FileNotFoundError:
                return
            except (OSError, ValueError):
                continue

    def stop(self):
        self._stop_evt.set()


def kill_tree(proc, grace=5.0):
    """Terminate a child and its descendants (own process tree only)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=grace)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# needs resolution
# --------------------------------------------------------------------------- #
def parse_spec(s):
    out = {}
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            k, v = k.strip(), v.strip()
        else:
            k, v = part, "1"
        if not k:
            die("invalid resource spec '%s'" % part)
        try:
            val = float(v)
        except ValueError:
            die("invalid amount in '%s': must be a number" % part)
        if not (val > 0):
            die("invalid amount in '%s': must be > 0" % part)
        out[k] = val
    return out


def resolve_needs(cfg, args):
    needs = {}
    presets = cfg.get("presets", {})
    for p in args.preset or []:
        for name in [x.strip() for x in str(p).split(",") if x.strip()]:
            if name not in presets:
                die("unknown preset '%s'. Available: %s" % (name, ", ".join(sorted(presets)) or "(none)"))
            if not isinstance(presets[name], dict):
                die("preset '%s' must be an object of resource -> amount" % name)
            for k, v in presets[name].items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    needs[k] = float(v)
    # explicit --resource / --need override preset values for the same resource
    for spec in list(args.resource or []) + list(args.need or []):
        needs.update(parse_spec(spec))
    if not needs:
        die(
            "no resources requested. Use -p PRESET, -r RES[=AMT] or --need r=a,r2=b. Known presets: "
            + (", ".join(sorted(presets)) or "(none)")
        )
    for res, amt in needs.items():
        cap = capacity_of(cfg, res)
        if cap is not None and amt > cap + 1e-9:
            die(
                "requested %s=%s exceeds capacity %s in %s; lower the request or raise the capacity"
                % (res, fmt_num(amt), fmt_num(cap), cfg_path())
            )
    return needs


def default_label(cmd):
    cwd = Path.cwd().name or "task"
    exe = Path(cmd[0]).name if cmd else "cmd"
    return "%s:%s" % (cwd, exe)


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #
def cmd_run(args, cfg):
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        die("run: no command given. Usage: reslock run [needs] [--wait SEC] -- CMD [ARGS...]")
    needs = resolve_needs(cfg, args)
    label = args.label or default_label(cmd)
    ttl = args.ttl if args.ttl else DEFAULT_RUN_TTL
    if ttl < 3:
        die("--ttl must be >= 3 seconds")
    t0 = now()
    lease, err = acquire_with_wait(cfg, needs, label, "run", os.getpid(), ttl, args.wait, cmd=" ".join(cmd))
    if not lease:
        print("RESOURCE_BUSY needs=%s reason=%s" % (fmt_needs(needs), err))
        return EXIT_BUSY
    print(
        "RESLOCK acquired lease=%s label=%r needs=%s" % (lease["id"], label, fmt_needs(needs)),
        file=sys.stderr,
        flush=True,
    )
    hb = LeaseHeartbeat(lease["id"], ttl / 3.0)
    hb.start()
    proc = None
    rc = 1
    timed_out = False
    interrupt = None
    try:
        try:
            proc = subprocess.Popen(cmd, start_new_session=(os.name != "nt"))
        except FileNotFoundError:
            print("reslock: command not found: %s" % cmd[0], file=sys.stderr)
            rc = 127
        except OSError as exc:
            print("reslock: failed to start command: %s" % exc, file=sys.stderr)
            rc = 126
        if proc is not None:
            try:
                if args.timeout and args.timeout > 0:
                    try:
                        rc = proc.wait(timeout=args.timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        kill_tree(proc)
                        rc = EXIT_TIMEOUT
                        print(
                            "reslock: command timed out after %ss and was terminated" % fmt_num(args.timeout),
                            file=sys.stderr,
                        )
                    except KeyboardInterrupt:
                        interrupt = True
                        kill_tree(proc)
                        rc = 130
                else:
                    rc = proc.wait()
            except KeyboardInterrupt:
                interrupt = True
                kill_tree(proc)
                rc = 130
    finally:
        hb.stop()
        hb.join(timeout=2.0)
        dur = round(now() - t0, 1)
        extra = {"exit": rc, "duration_s": dur, "cmd": " ".join(cmd)[:300], "timeout": timed_out}
        if interrupt:
            extra["interrupted"] = True
        release_lease(lease["id"], "done", extra)
        print(
            "RESLOCK released lease=%s exit=%s duration=%s" % (lease["id"], rc, fmt_dur(dur)),
            file=sys.stderr,
            flush=True,
        )
    if isinstance(rc, int) and rc < 0:
        rc = 128 + (-rc)
    return int(rc)


def cmd_acquire(args, cfg):
    needs = resolve_needs(cfg, args)
    label = args.label or ("manual@%s" % (Path.cwd().name or "task"))
    ttl = args.ttl if args.ttl else DEFAULT_LEASE_TTL
    if ttl < 3:
        die("--ttl must be >= 3 seconds")
    lease, err = acquire_with_wait(cfg, needs, label, "lease", os.getpid(), ttl, args.wait)
    if not lease:
        print("RESOURCE_BUSY needs=%s reason=%s" % (fmt_needs(needs), err))
        return EXIT_BUSY
    print("ACQUIRED lease=%s label=%r needs=%s ttl=%ss" % (lease["id"], label, fmt_needs(needs), fmt_num(ttl)))
    print("RESLOCK_LEASE_ID=%s" % lease["id"])
    return EXIT_OK


def cmd_renew(args, cfg):
    with FileMutex():
        p = lease_path(args.lease_id)
        if not p.exists():
            print("NOT_FOUND lease=%s (already released or expired)" % args.lease_id)
            return 1
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print("NOT_FOUND lease=%s (unreadable)" % args.lease_id)
            return 1
        d["heartbeat_at"] = now()
        if args.ttl:
            if args.ttl < 3:
                die("--ttl must be >= 3 seconds")
            d["ttl"] = float(args.ttl)
        atomic_write_json(p, d)
        left = d.get("ttl", 0)
    print("RENEWED lease=%s ttl=%ss" % (args.lease_id, fmt_num(left)))
    return EXIT_OK


def cmd_release(args, cfg):
    lease = release_lease(args.lease_id)
    if lease is None:
        print("NOT_FOUND lease=%s (already released or expired)" % args.lease_id)
        return 1
    print("RELEASED lease=%s label=%r" % (args.lease_id, lease.get("label", "")))
    return EXIT_OK


def cmd_reap(args, cfg):
    with FileMutex():
        rl, rw = reap_locked(now())
    print("REAPED leases=%d waiters=%d" % (len(rl), len(rw)))
    for lease in rl:
        print(
            "  expired lease=%s label=%r needs=%s"
            % (lease.get("id"), lease.get("label", ""), fmt_needs(lease.get("needs", {})))
        )
    return EXIT_OK


def cmd_status(args, cfg):
    t = now()
    cm = FileMutex(timeout=3.0)
    try:
        cm.__enter__()
    except MutexTimeout:
        cm = None
    try:
        leases = load_leases()
        active = [l for l in leases if lease_alive(l, t)]
        stale = [l for l in leases if not lease_alive(l, t)]
        waiters = sorted(
            [w for w in load_waiters_raw() if waiter_alive(w, t)],
            key=lambda x: x.get("seq", 0),
        )
    finally:
        if cm:
            cm.__exit__(None, None, None)

    names = list(cfg.get("resources", {}).keys())
    for lease in active:
        for r in lease.get("needs", {}):
            if r not in names:
                names.append(r)

    usage = {}
    for r in names:
        cap = capacity_of(cfg, r)
        used = sum(float(l["needs"].get(r, 0)) for l in active if r in l.get("needs", {}))
        usage[r] = {"capacity": cap, "used": used, "implicit": cap is None}

    if args.json:
        res_out = {}
        for r, u in usage.items():
            cap, used = u["capacity"], u["used"]
            res_out[r] = {
                "capacity": cap,
                "used": used,
                "free": (max(0.0, cap - used) if cap is not None else (1.0 if used == 0 else 0.0)),
                "implicit": u["implicit"],
            }
        leases_out = []
        for l in active:
            item = dict(l)
            item["alive"] = True
            item["age_s"] = round(t - float(l.get("created_at", t)), 1)
            item["expires_in"] = expires_in(l, t)
            leases_out.append(item)
        print(
            json.dumps(
                {
                    "version": VERSION,
                    "now": t,
                    "state_dir": str(state_dir()),
                    "config_path": str(cfg_path()),
                    "resources": res_out,
                    "leases": leases_out,
                    "stale": [l.get("id") for l in stale],
                    "waiters": [
                        {
                            "id": w.get("id"),
                            "label": w.get("label", ""),
                            "needs": w.get("needs", {}),
                            "pid": w.get("pid"),
                        }
                        for w in waiters
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return EXIT_OK

    print("reslock %s  host=%s  state=%s" % (VERSION, HOST, state_dir()))
    print("RESOURCES")
    width = max([len(n) for n in names] + [4])
    for r in names:
        cap = usage[r]["capacity"]
        used = usage[r]["used"]
        holders = [l for l in active if r in l.get("needs", {})]
        if cap is None:
            bar = ("#" * 10) if used else ("." * 10)
            print("  %-*s  [%s]  %s/excl (implicit)  <- %s" % (
                width, r, bar, fmt_num(used),
                ", ".join("%s(%s)" % (l.get("id"), l.get("label", "?")) for l in holders)))
            continue
        frac = min(1.0, used / cap) if cap else 0.0
        fill = int(round(frac * 10))
        bar = "#" * fill + "." * (10 - fill)
        extra = ""
        if holders:
            extra = "  <- " + ", ".join("%s(%s)" % (l.get("id"), l.get("label", "?")) for l in holders)
        print("  %-*s  [%s]  %s/%s%s" % (width, r, bar, fmt_num(used), fmt_num(cap), extra))

    head = "LEASES (%d active" % len(active)
    if stale:
        head += ", %d stale; run `reslock reap`" % len(stale)
    head += ")"
    print(head)
    if not active:
        print("  (none)")
    for l in sorted(active, key=lambda x: x.get("created_at", 0)):
        age = fmt_dur(t - float(l.get("created_at", t)))
        left = expires_in(l, t)
        if left is None:
            exp = "pid %s alive" % l.get("pid")
        else:
            exp = "expires in %ss" % fmt_num(left)
        print("  %s  %-5s pid=%-6s age=%-7s %-16s needs=%s  label=%r" % (
            l.get("id", "?"),
            l.get("mode", "?"),
            l.get("pid", "-"),
            age,
            exp,
            fmt_needs(l.get("needs", {})),
            l.get("label", ""),
        ))

    print("WAITERS (%d)" % len(waiters))
    if not waiters:
        print("  (none)")
    for w in waiters:
        print("  %s  needs=%s  pid=%s  label=%r" % (
            w.get("id", "?"), fmt_needs(w.get("needs", {})), w.get("pid"), w.get("label", "")))
    return EXIT_OK


def cmd_history(args):
    p = state_dir() / "history.jsonl"
    if not p.exists():
        print("(no history yet)")
        return EXIT_OK
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        print("cannot read history: %s" % exc, file=sys.stderr)
        return 1
    limit = max(1, int(args.limit))
    for line in lines[-limit:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        ts = time.strftime("%m-%d %H:%M:%S", time.localtime(float(e.get("ts", 0))))
        extra = ""
        if "exit" in e:
            extra += " exit=%s" % e.get("exit")
        if "duration_s" in e:
            extra += " dur=%s" % fmt_dur(e.get("duration_s", 0))
        if "age_s" in e:
            extra += " age=%s" % fmt_dur(e.get("age_s", 0))
        print("%s  %-9s %-12s label=%r needs=%s%s" % (
            ts,
            e.get("event", "?"),
            e.get("lease_id", "-"),
            e.get("label", ""),
            fmt_needs(e.get("needs", {})),
            extra,
        ))
    return EXIT_OK


def cmd_doctor():
    print("reslock %s" % VERSION)
    print("python: %s (%s)" % (sys.version.split()[0], sys.executable))
    print("platform: %s  host: %s  pid: %s" % (sys.platform, HOST, os.getpid()))
    sd = state_dir()
    print("state_dir: %s" % sd)
    ok = True
    try:
        sd.mkdir(parents=True, exist_ok=True)
        probe = sd / (".probe-%d" % os.getpid())
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        print("state_dir writable: OK")
    except OSError as exc:
        print("state_dir writable: FAIL (%s)" % exc)
        ok = False
    cfg = load_config()
    print(
        "config: %s (resources=%s, presets=%d)"
        % (cfg_path(), ",".join(cfg.get("resources", {}).keys()), len(cfg.get("presets", {})))
    )
    print(
        "physical_ram_mb: %d  ram_budget_mb: %s"
        % (phy_ram_mb(), fmt_num(capacity_of(cfg, "ram") or 0))
    )
    m = mutex_dir()
    if m.exists():
        print("mutex dir exists: %s (stale=%s)" % (m, FileMutex().is_stale()))
    else:
        print("mutex dir: absent (clean)")
    t = now()
    leases = load_leases()
    active = [l for l in leases if lease_alive(l, t)]
    stale = [l for l in leases if not lease_alive(l, t)]
    waits = load_waiters_raw()
    live_w = [w for w in waits if waiter_alive(w, t)]
    print(
        "leases: %d active, %d stale; waiters: %d live, %d stale"
        % (len(active), len(stale), len(live_w), len(waits) - len(live_w))
    )
    orphans = list(sd.rglob("*.tmp")) if sd.exists() else []
    print("orphan tmp files: %d" % len(orphans))
    hist = sd / "history.jsonl"
    if hist.exists():
        try:
            print("history: %s (%d bytes)" % (hist, hist.stat().st_size))
        except OSError:
            pass
    print("overall: %s" % ("OK" if ok else "ISSUES FOUND"))
    return EXIT_OK if ok else 1


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def add_need_args(p):
    p.add_argument("-p", "--preset", action="append", default=[], help="preset name (repeatable / comma separated)")
    p.add_argument(
        "-r",
        "--resource",
        action="append",
        default=[],
        help="resource[=amount], e.g. gpu or cpu=50 or blender (unknown names are implicit exclusive locks)",
    )
    p.add_argument(
        "--need",
        action="append",
        default=[],
        help="comma separated resource=amount list, e.g. cpu=100,gpu=1,ram=6144",
    )
    p.add_argument("--label", default=None, help="human-readable task/owner label shown in status")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="reslock",
        description="Cross-session resource lease coordinator for concurrent AI agent tasks.",
    )
    parser.add_argument("--version", action="version", version="reslock %s" % VERSION)
    sub = parser.add_subparsers(dest="command_name", required=True)

    sp = sub.add_parser("status", help="show resource usage, active leases and waiters")
    sp.add_argument("--json", action="store_true", help="machine-readable output")

    pr = sub.add_parser("run", help="run a command while holding a lease (heartbeat + auto release)")
    add_need_args(pr)
    pr.add_argument("--wait", type=float, default=0.0, help="seconds to queue for a free slot (0 = fail fast, exit 75)")
    pr.add_argument("--ttl", type=float, default=None, help="heartbeat TTL seconds (default 30)")
    pr.add_argument("--timeout", type=float, default=0.0, help="terminate the command tree after N seconds (0 = no limit)")
    pr.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...]")

    pa = sub.add_parser("acquire", help="manually acquire a lease (prefer `run`; remember to release)")
    add_need_args(pa)
    pa.add_argument("--wait", type=float, default=0.0, help="seconds to queue for a free slot (0 = fail fast, exit 75)")
    pa.add_argument("--ttl", type=float, default=None, help="lease TTL seconds (default 600; extend with renew)")

    prn = sub.add_parser("renew", help="heartbeat / extend a manual lease")
    prn.add_argument("lease_id")
    prn.add_argument("--ttl", type=float, default=None, help="new TTL seconds")

    pre = sub.add_parser("release", help="release a lease")
    pre.add_argument("lease_id")

    sub.add_parser("reap", help="remove expired leases and stale waiters")
    sub.add_parser("config", help="print config path and content")

    ph = sub.add_parser("history", help="show recent acquire/release history")
    ph.add_argument("--limit", type=int, default=20)

    sub.add_parser("doctor", help="diagnose environment and state directory")
    return parser


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    name = args.command_name
    if name == "doctor":
        return cmd_doctor()
    if name == "history":
        return cmd_history(args)
    if name == "config":
        cfg = load_config()
        print("# %s" % cfg_path())
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return EXIT_OK
    cfg = load_config()
    try:
        if name == "status":
            return cmd_status(args, cfg)
        if name == "run":
            return cmd_run(args, cfg)
        if name == "acquire":
            return cmd_acquire(args, cfg)
        if name == "renew":
            return cmd_renew(args, cfg)
        if name == "release":
            return cmd_release(args, cfg)
        if name == "reap":
            return cmd_reap(args, cfg)
    except MutexTimeout as exc:
        print(
            "reslock: %s. Another process may be stuck; run `reslock doctor` or remove %s after confirming no reslock is running."
            % (exc, mutex_dir()),
            file=sys.stderr,
        )
        return 1
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())