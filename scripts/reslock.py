#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""reslock v2 - simple cross-session resource queue for AI agent tasks.

Two commands (plus `config`):

    reslock status [--json]                      what is busy right now
    reslock run [needs] [--wait SEC] -- CMD...   run CMD under a lease, queue if busy
    reslock config                               print config path and content

A lease lives exactly as long as its `reslock run` wrapper process: when the
command ends the lease is released, and if the wrapper is killed the lease is
reclaimed automatically by the next caller (pid-based liveness, no heartbeats,
no TTLs).

Needs:
    -p, --preset NAME          named bundle from config.json (comma separated allowed)
    -r, --resource NAME[=N]    e.g. -r gpu   -r cpu=50   -r blender
    --need cpu=100,gpu=1,ram=6144
Built-in pools: cpu (0-100 % of the machine), gpu (1 slot), ram (MB, default
50% of physical RAM).  Any resource name not in config.json is an exclusive
lock (capacity 1), e.g. `-r blender` means "only one Blender job at a time".

State dir: %LOCALAPPDATA%\\AgentResourceLock on Windows,
~/.local/state/agent-resource-lock elsewhere; override with RESLOCK_HOME.
Config: <state>/config.json (override with RESLOCK_CONFIG).

Exit codes: child's own exit code (0-125) | 75 busy / wait timeout |
2 usage error | 126/127 command could not start / not found | 130 Ctrl-C.
Zero third-party dependencies, Python 3.8+, Windows / Linux / macOS.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

VERSION = "2.0.1"
EXIT_BUSY = 75
EXIT_ERR = 2
MUTEX_STALE_AGE = 30.0
MUTEX_NO_META_STALE_AGE = 5.0


# --------------------------------------------------------------------------- #
# platform helpers
# --------------------------------------------------------------------------- #
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _STILL_ACTIVE = 259

    def pid_alive(pid):
        """True if a process with this pid exists (Windows)."""
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return False
        if pid <= 0:
            return False
        h = _k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() == 5  # access denied => exists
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
        """Killed-but-not-yet-reaped processes still answer kill(pid, 0)."""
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
                    capture_output=True, text=True, timeout=3,
                ).stdout.strip()
                if out[:1] == "Z":
                    return True
            except Exception:
                pass
        return False

    def pid_alive(pid):
        """True if a live process with this pid exists (POSIX)."""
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
# helpers, paths, config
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
    return ",".join("%s=%s" % (k, fmt_num(v)) for k, v in needs.items()) or "-"


def fmt_dur(sec):
    sec = max(0, int(round(float(sec))))
    if sec < 60:
        return "%ds" % sec
    if sec < 3600:
        return "%dm%02ds" % (sec // 60, sec % 60)
    return "%dh%02dm" % (sec // 3600, (sec % 3600) // 60)


def die(msg):
    print("reslock: " + msg, file=sys.stderr)
    raise SystemExit(EXIT_ERR)


def state_dir():
    env = os.environ.get("RESLOCK_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "AgentResourceLock"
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
    return Path(env).expanduser().resolve() if env else state_dir() / "config.json"


def atomic_write_json(path, data):
    """Temp file + os.replace: readers never see a half-written JSON file."""
    tmp = path.with_name(".%s.%d.%s.tmp" % (path.name, os.getpid(), uuid.uuid4().hex[:6]))
    payload = json.dumps(data, ensure_ascii=False)
    last = None
    for _ in range(4):
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # Windows: reader has it open for an instant
            last = exc
            time.sleep(0.05)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
    raise last  # pragma: no cover


def default_config():
    budget = max(2048, (int(phy_ram_mb() * 0.5) // 1024) * 1024)

    def clamp(v):
        return int(min(v, budget))

    return {
        "version": 2,
        "resources": {
            "cpu": {"capacity": 100, "unit": "%"},
            "gpu": {"capacity": 1, "unit": "slot"},
            "ram": {"capacity": budget, "unit": "MB"},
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


def load_config():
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
# cross-process mutex: atomic mkdir, critical sections are milliseconds
# --------------------------------------------------------------------------- #
class MutexTimeout(RuntimeError):
    pass


class FileMutex:
    def __init__(self, timeout=15.0):
        self.dir = mutex_dir()
        self.timeout = timeout

    def _stale(self):
        try:
            st = self.dir.stat()
        except OSError:
            return False
        try:
            meta = json.loads((self.dir / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return (now() - st.st_mtime) > MUTEX_NO_META_STALE_AGE
        if not pid_alive(meta.get("pid", 0)):
            return True
        try:
            return (now() - float(meta.get("created_at", 0))) > MUTEX_STALE_AGE
        except (TypeError, ValueError):
            return True

    def __enter__(self):
        self.dir.parent.mkdir(parents=True, exist_ok=True)
        deadline = now() + self.timeout
        while True:
            try:
                os.mkdir(self.dir)
                break
            except FileExistsError:
                if self._stale():
                    shutil.rmtree(self.dir, ignore_errors=True)
                    continue
                if now() >= deadline:
                    raise MutexTimeout("could not acquire state mutex: %s" % self.dir)
                time.sleep(0.02 + random.random() * 0.03)
            except OSError as exc:
                raise MutexTimeout("cannot create state mutex %s: %s" % (self.dir, exc))
        try:
            (self.dir / "meta.json").write_text(
                json.dumps({"pid": os.getpid(), "created_at": now()}), encoding="utf-8"
            )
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
# ledger: leases/<id>.json and queue/<id>.json (one file per record)
# --------------------------------------------------------------------------- #
def load_records(folder, attempts=5):
    """Read every record file; retry briefly on transient read errors.

    On Windows a reader that opens a file at the exact moment another process
    replaces it can get PermissionError(13).  Silently skipping that file would
    hide a live lease from the capacity check, so retry instead of skipping.
    """
    out = []
    try:
        files = list(folder.glob("*.json"))
    except OSError:
        return out
    for f in files:
        d = None
        for i in range(attempts):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                break
            except FileNotFoundError:
                break  # released between glob and read
            except (OSError, ValueError):
                time.sleep(0.05 * (i + 1))
        if isinstance(d, dict) and d.get("id") and isinstance(d.get("needs"), dict) and "pid" in d:
            out.append(d)
    return out


def remove_record(folder, rid):
    try:
        (folder / ("%s.json" % rid)).unlink()
    except OSError:
        pass


def cleanup_locked():
    """Drop leases/waiters whose wrapper process is gone.  Caller holds mutex."""
    for folder in (leases_dir(), queue_dir()):
        for rec in load_records(folder):
            if not pid_alive(rec.get("pid", 0)):
                remove_record(folder, rec["id"])


def try_acquire(cfg, needs, label, pid, waiter=None, cmd=""):
    """Atomic check-and-claim.  Returns (lease, None) or (None, busy_reason)."""
    my_wid = waiter["id"] if waiter else None
    my_seq = waiter["seq"] if waiter else None
    with FileMutex():
        cleanup_locked()
        active = load_records(leases_dir())

        # FIFO: never jump ahead of an earlier waiter that wants a shared resource.
        for w in sorted(load_records(queue_dir()), key=lambda x: x.get("seq", 0)):
            if w.get("id") == my_wid:
                continue
            if my_seq is not None and w.get("seq", 0) >= my_seq:
                continue
            if set(w.get("needs", {})) & set(needs):
                return None, "queued behind waiter %s (%s)" % (w.get("id"), w.get("label", "?"))

        # Capacity: all requested resources must fit, otherwise claim nothing.
        for res, amt in needs.items():
            cap = capacity_of(cfg, res)
            holders = [l for l in active if res in l.get("needs", {})]
            used = sum(float(l["needs"].get(res, 0)) for l in holders)
            if cap is None:
                if holders:
                    return None, "%s is held by %s (%s)" % (
                        res, holders[0]["id"], holders[0].get("label", "?"))
            elif used + float(amt) > cap + 1e-9:
                who = ", ".join("%s(%s)" % (l["id"], l.get("label", "?")) for l in holders) or "n/a"
                return None, "%s needs %s but only %s/%s free (holders: %s)" % (
                    res, fmt_num(amt), fmt_num(max(0.0, cap - used)), fmt_num(cap), who)

        lid = uuid.uuid4().hex[:12]
        lease = {
            "id": lid,
            "label": label,
            "pid": int(pid),
            "needs": {k: float(v) for k, v in needs.items()},
            "created_at": now(),
            "cwd": os.getcwd(),
            "cmd": (cmd or "")[:200],
        }
        leases_dir().mkdir(parents=True, exist_ok=True)
        atomic_write_json(leases_dir() / ("%s.json" % lid), lease)
        if my_wid:
            remove_record(queue_dir(), my_wid)
        return lease, None


def acquire_with_wait(cfg, needs, label, pid, wait_s, cmd):
    waiter = None
    if wait_s and wait_s > 0:
        waiter = {"id": "w" + uuid.uuid4().hex[:8], "seq": time.time_ns()}
        queue_dir().mkdir(parents=True, exist_ok=True)
        atomic_write_json(
            queue_dir() / ("%s.json" % waiter["id"]),
            {
                "id": waiter["id"],
                "seq": waiter["seq"],
                "pid": os.getpid(),
                "needs": {k: float(v) for k, v in needs.items()},
                "label": label,
                "created_at": now(),
            },
        )
    deadline = now() + (wait_s or 0)
    announced = False
    try:
        while True:
            lease, reason = try_acquire(cfg, needs, label, pid, waiter=waiter, cmd=cmd)
            if lease:
                return lease, None
            if not wait_s or wait_s <= 0:
                return None, reason
            if not announced:
                print("WAITING resource busy: %s" % reason, file=sys.stderr, flush=True)
                announced = True
            if now() >= deadline:
                return None, "timed out after %ss; last blocker: %s" % (fmt_num(wait_s), reason)
            time.sleep(0.4 + random.random() * 0.25)
    finally:
        if waiter:
            remove_record(queue_dir(), waiter["id"])


def release_lease(lid):
    with FileMutex():
        remove_record(leases_dir(), lid)


# --------------------------------------------------------------------------- #
# needs parsing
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
    # explicit -r/--need override preset values for the same resource
    for spec in list(args.resource or []) + list(args.need or []):
        needs.update(parse_spec(spec))
    if not needs:
        die("no resources requested. Use -p PRESET, -r RES[=N] or --need r=a,r2=b. Presets: "
            + (", ".join(sorted(presets)) or "(none)"))
    for res, amt in needs.items():
        cap = capacity_of(cfg, res)
        if cap is not None and amt > cap + 1e-9:
            die("requested %s=%s exceeds capacity %s in %s" % (
                res, fmt_num(amt), fmt_num(cap), cfg_path()))
    return needs


def default_label(cmd):
    return "%s:%s" % (Path.cwd().name or "task", Path(cmd[0]).name if cmd else "cmd")


# --------------------------------------------------------------------------- #
# subcommands
# --------------------------------------------------------------------------- #
def kill_child(proc):
    """Stop the child we started and its descendants (own process tree only)."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=15)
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
            proc.wait(timeout=5)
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


def cmd_run(args, cfg):
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        die("run: no command given. Usage: reslock run [needs] [--wait SEC] -- CMD [ARGS...]")
    needs = resolve_needs(cfg, args)
    label = args.label or default_label(cmd)
    lease, err = acquire_with_wait(cfg, needs, label, os.getpid(), args.wait, " ".join(cmd))
    if not lease:
        print("RESOURCE_BUSY needs=%s reason=%s" % (fmt_needs(needs), err))
        return EXIT_BUSY
    print("RESLOCK acquired lease=%s label=%r needs=%s" % (lease["id"], label, fmt_needs(needs)),
          file=sys.stderr, flush=True)
    rc = 1
    try:
        try:
            proc = subprocess.Popen(cmd, start_new_session=(os.name != "nt"))
        except FileNotFoundError:
            print("reslock: command not found: %s" % cmd[0], file=sys.stderr)
            rc = 127
        except OSError as exc:
            print("reslock: failed to start command: %s" % exc, file=sys.stderr)
            rc = 126
        else:
            try:
                rc = proc.wait()
            except KeyboardInterrupt:
                kill_child(proc)
                rc = 130
    finally:
        release_lease(lease["id"])
        print("RESLOCK released lease=%s exit=%s" % (lease["id"], rc), file=sys.stderr, flush=True)
    if isinstance(rc, int) and rc < 0:
        rc = 128 + (-rc)
    return int(rc)


def cmd_status(args, cfg):
    with FileMutex():
        cleanup_locked()
        active = load_records(leases_dir())
        waiters = sorted(load_records(queue_dir()), key=lambda x: x.get("seq", 0))
    t = now()
    names = list(cfg.get("resources", {}).keys())
    for lease in active:
        for r in lease.get("needs", {}):
            if r not in names:
                names.append(r)
    usage = {}
    for r in names:
        cap = capacity_of(cfg, r)
        used = sum(float(l["needs"].get(r, 0)) for l in active if r in l.get("needs", {}))
        usage[r] = (cap, used)

    if args.json:
        print(json.dumps({
            "version": VERSION,
            "state_dir": str(state_dir()),
            "config_path": str(cfg_path()),
            "resources": {
                r: {
                    "capacity": cap,
                    "used": used,
                    "free": max(0.0, cap - used) if cap is not None else (1.0 if used == 0 else 0.0),
                    "implicit": cap is None,
                }
                for r, (cap, used) in usage.items()
            },
            "leases": [dict(l, age_s=round(t - float(l.get("created_at", t)), 1)) for l in active],
            "waiters": [{"id": w.get("id"), "label": w.get("label", ""), "needs": w.get("needs", {}), "pid": w.get("pid")}
                        for w in waiters],
        }, ensure_ascii=False, indent=2))
        return 0

    print("reslock %s  state=%s" % (VERSION, state_dir()))
    print("RESOURCES")
    width = max([len(n) for n in names] + [4])
    for r in names:
        cap, used = usage[r]
        holders = [l for l in active if r in l.get("needs", {})]
        who = ", ".join("%s(%s)" % (l["id"], l.get("label", "?")) for l in holders)
        if cap is None:
            print("  %-*s  [%s]  %s/excl  <- %s" % (width, r, "#" * 10 if used else "." * 10, fmt_num(used), who))
            continue
        fill = int(round(min(1.0, used / cap) * 10)) if cap else 0
        bar = "#" * fill + "." * (10 - fill)
        print("  %-*s  [%s]  %s/%s%s" % (width, r, bar, fmt_num(used), fmt_num(cap), ("  <- " + who) if holders else ""))
    print("LEASES (%d active)" % len(active))
    if not active:
        print("  (none)")
    for l in sorted(active, key=lambda x: x.get("created_at", 0)):
        print("  %s  pid=%-6s age=%-7s needs=%s  label=%r" % (
            l["id"], l.get("pid", "-"), fmt_dur(t - float(l.get("created_at", t))),
            fmt_needs(l.get("needs", {})), l.get("label", "")))
    print("WAITERS (%d)" % len(waiters))
    if not waiters:
        print("  (none)")
    for w in waiters:
        print("  %s  pid=%-6s needs=%s  label=%r" % (
            w.get("id"), w.get("pid", "-"), fmt_needs(w.get("needs", {})), w.get("label", "")))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def add_need_args(p):
    p.add_argument("-p", "--preset", action="append", default=[], help="preset name (comma separated allowed)")
    p.add_argument("-r", "--resource", action="append", default=[],
                   help="resource[=amount], e.g. gpu, cpu=50, blender (unknown names are exclusive locks)")
    p.add_argument("--need", action="append", default=[],
                   help="comma separated resource=amount list, e.g. cpu=100,gpu=1,ram=6144")
    p.add_argument("--label", default=None, help="task/owner label shown in status")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="reslock",
        description="Simple cross-session resource queue: heavy jobs wait in line instead of freezing the PC.",
        epilog="Commands: status | run | config.  Wrap every heavy command with `run`.",
    )
    parser.add_argument("--version", action="version", version="reslock %s" % VERSION)
    sub = parser.add_subparsers(dest="command_name", required=True)

    sp = sub.add_parser("status", help="show resources, active leases and waiters")
    sp.add_argument("--json", action="store_true", help="machine-readable output")

    pr = sub.add_parser("run", help="run a command under a lease (queue with --wait, auto release)")
    add_need_args(pr)
    pr.add_argument("--wait", type=float, default=0.0,
                    help="seconds to queue for a free slot (0 = fail fast with exit 75)")
    pr.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...]")

    sub.add_parser("config", help="print config path and content")
    return parser


def main(argv=None):
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass
    args = build_parser().parse_args(argv)
    name = args.command_name
    if name == "config":
        cfg = load_config()
        print("# %s" % cfg_path())
        print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0
    cfg = load_config()
    try:
        if name == "status":
            return cmd_status(args, cfg)
        if name == "run":
            return cmd_run(args, cfg)
    except MutexTimeout as exc:
        print("reslock: %s. Run `reslock status` again, or remove %s if no reslock is running."
              % (exc, mutex_dir()), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())