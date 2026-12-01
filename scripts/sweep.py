#!/usr/bin/env python3
"""Cross-platform (macOS + Windows) evidence-first memory and disk sweep tool.

Safety model:
  - --audit  (default): Strictly read-only measurement of disk, swap/pagefile,
    memory, process buckets, active workloads, orphaned dev servers, and caches.
  - --phase1 : Dry-run by default. With --apply, runs native package-manager
    cache cleaners and gracefully stops verified orphaned dev servers (>=24h).
  - --tier1  : Dry-run by default. Requires BOTH --apply and --confirm-tier1.
    Clears allowlisted regenerable caches/temp/inactive wallpapers and optional
    --extra-dir paths with case-aware protected-root checks, recursive
    symlink/reparse-point/mount-boundary guards, open-handle/lock checks, and
    nested git-repository checks. Never shells out to `rm -rf`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import datetime as dt
import json
import os
import platform
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from pathlib import Path
from typing import Any

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"

ACTIVE_WORKLOAD_TOKENS = (
    "xcodebuild",
    "simctl",
    "codex",
    "claude",
    "gradle",
    "msbuild",
    "cargo",
    "playwright",
    "qemu",
    "docker",
    "wsl",
)

PERSISTENT_SERVICE_TOKENS = (
    "hindsight",
    "postgres",
    "mysqld",
    "mysql",
    "redis-server",
    "mongod",
    "ollama",
    "orbstack",
    "docker",
    "tailscale",
    "sweep.py",
)

TEMP_PROTECTED_TOKENS = (
    "codex-briefs",
    "market",
    "com.apple",
    "claude-",
    "agy",
    "ssh-",
    "tmux-",
    "vscode",
    "launchd",
    "powerlog",
    "hindsight",
    "orbstack",
    "docker",
    "nix",
    "mysql",
    "postgres",
    "microsoft",
    "diagnostics",
    "winget",
    "chocolatey",
)

SCRATCH_PATH_HINTS = (
    "/tmp/",
    "/private/tmp/",
    "\\temp\\",
    "/scratch/",
    "\\scratch\\",
    "worktree",
)

VITE_BIN_RE = re.compile(r"(?:^|[\s/\\])vite(?:\.(?:js|mjs|cjs|cmd|exe))?(?:[\s'\"]|$)")

# Windows file attribute & CreateFileW constants
WIN_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF
WIN_FILE_ATTRIBUTE_READONLY = 0x0001
WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
WIN_FILE_ATTRIBUTE_OFFLINE = 0x1000
WIN_FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x00040000
WIN_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x00400000
WIN_SKIP_ATTR_MASK = (
    WIN_FILE_ATTRIBUTE_REPARSE_POINT
    | WIN_FILE_ATTRIBUTE_OFFLINE
    | WIN_FILE_ATTRIBUTE_RECALL_ON_OPEN
    | WIN_FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
WIN_GENERIC_READ = 0x80000000
WIN_OPEN_EXISTING = 3
WIN_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
WIN_PROCESS_TERMINATE = 0x0001
WIN_ERROR_ACCESS_DENIED = 5
WIN_ERROR_INVALID_PARAMETER = 87

_WIN_KERNEL32: Any = None


def _get_win_kernel32() -> Any:
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is not None:
        return _WIN_KERNEL32
    if not IS_WINDOWS:
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
    k32.GetFileAttributesW.restype = ctypes.c_uint32
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    _WIN_KERNEL32 = k32
    return k32


def win_check_process_terminate_access(pid: int) -> str:
    """Return 'ok', 'denied', or 'gone' using Win32 OpenProcess (locale-independent)."""
    if not IS_WINDOWS:
        return "ok"
    try:
        k32 = _get_win_kernel32()
        handle = k32.OpenProcess(WIN_PROCESS_TERMINATE, 0, pid)
        if handle:
            k32.CloseHandle(handle)
            return "ok"
        err = ctypes.get_last_error()
        if err == WIN_ERROR_ACCESS_DENIED:
            return "denied"
        if err == WIN_ERROR_INVALID_PARAMETER:
            return "gone"
        return "denied"
    except Exception:
        return "denied"


def human_bytes(num_bytes: int) -> str:
    value = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def norm_path_key(path: Path | str) -> str:
    s = os.path.normpath(str(path))
    if IS_MACOS:
        s = unicodedata.normalize("NFC", s)
        return s.lower()
    if IS_WINDOWS:
        return s.lower()
    return s


def run_cmd(
    cmd: list[str],
    *,
    timeout: int = 60,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except Exception as exc:
        return 1, "", str(exc)


def run_powershell(script: str, *, timeout: int = 30) -> tuple[int, str, str]:
    utf8_prefix = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    return run_cmd(
        ["powershell", "-NoProfile", "-Command", utf8_prefix + script],
        timeout=timeout,
    )


def win_get_attributes(path: Path) -> int | None:
    if not IS_WINDOWS:
        return None
    try:
        k32 = _get_win_kernel32()
        attrs = int(k32.GetFileAttributesW(str(path)))
        if attrs == WIN_INVALID_FILE_ATTRIBUTES:
            return None
        return attrs
    except Exception:
        return None


def is_reparse_or_offline(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if IS_WINDOWS:
        attrs = win_get_attributes(path)
        if attrs is None:
            return True
        if attrs & WIN_SKIP_ATTR_MASK:
            return True
    return False


def safe_dir_size_bytes(path: Path, *, timeout: int = 45) -> int:
    if not path.exists() or is_reparse_or_offline(path):
        return 0
    if path.is_file():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    if IS_MACOS and Path("/usr/bin/du").exists():
        rc, out, _ = run_cmd(["/usr/bin/du", "-xsk", str(path)], timeout=timeout)
        if rc == 0 and out.strip():
            try:
                return int(out.strip().split()[0]) * 1024
            except ValueError:
                pass
        if rc == 124:
            return -1
    total = 0
    try:
        root_dev = path.lstat().st_dev
    except OSError:
        return 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    ep = Path(entry.path)
                    if is_reparse_or_offline(ep):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not IS_WINDOWS and st.st_dev != root_dev:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(ep)
                    elif stat.S_ISREG(st.st_mode):
                        total += st.st_size
        except OSError:
            continue
    return total


def newest_mtime_in_entry(entry: Path) -> float | None:
    """Return newest mtime across `entry` and non-symlink/same-fs descendants.

    Returns None on unreadable/missing entry so callers fail closed.
    """
    if is_reparse_or_offline(entry):
        return None
    try:
        st = entry.lstat()
    except OSError:
        return None
    newest = st.st_mtime
    if not stat.S_ISDIR(st.st_mode):
        return newest
    root_dev = st.st_dev
    stack = [entry]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for item in it:
                    ip = Path(item.path)
                    if is_reparse_or_offline(ip):
                        continue
                    try:
                        ist = item.stat(follow_symlinks=False)
                    except OSError:
                        return None
                    if not IS_WINDOWS and ist.st_dev != root_dev:
                        continue
                    if ist.st_mtime > newest:
                        newest = ist.st_mtime
                    if stat.S_ISDIR(ist.st_mode):
                        stack.append(ip)
        except OSError:
            return None
    return newest


def parse_ps_etime_hours(etime: str) -> float:
    """Parse POSIX ps etime ([DD-]HH:MM:SS or MM:SS) into hours."""
    text = etime.strip()
    days = 0
    if "-" in text:
        day_part, text = text.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return 0.0
    parts = text.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0.0
    if len(nums) == 3:
        hours, mins, secs = nums
    elif len(nums) == 2:
        hours, mins, secs = 0, nums[0], nums[1]
    else:
        return 0.0
    return days * 24.0 + hours + mins / 60.0 + secs / 3600.0


def parse_win_creation_age_hours(value: Any) -> float:
    if not value:
        return 0.0
    now = dt.datetime.now(dt.timezone.utc)
    text = str(value).strip()
    # PowerShell ConvertTo-Json serializes DateTime as /Date(1700000000000)/
    m = re.search(r"/Date\((\d+)\)/", text)
    if m:
        ts_ms = int(m.group(1))
        created = dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=dt.timezone.utc)
        return max(0.0, (now - created).total_seconds() / 3600.0)
    # Normalize any 1..9+ fractional second digits to 6 digits for Python 3.9/3.10 fromisoformat
    iso = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        created = dt.datetime.fromisoformat(iso)
        if created.tzinfo is None:
            local_tz = dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
            created = created.replace(tzinfo=local_tz)
        return max(0.0, (now - created.astimezone(dt.timezone.utc)).total_seconds() / 3600.0)
    except ValueError:
        return 0.0


def get_disk_report() -> dict[str, Any]:
    report: dict[str, Any] = {"volumes": [], "snapshots": []}
    if IS_MACOS:
        rc, out, _ = run_cmd(["df", "-k", "/", "/System/Volumes/Data", "/System/Volumes/VM"])
        if rc == 0:
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 9:
                    total_b = int(parts[1]) * 1024
                    used_b = int(parts[2]) * 1024
                    avail_b = int(parts[3]) * 1024
                    report["volumes"].append(
                        {
                            "mount": parts[-1],
                            "total_bytes": total_b,
                            "used_bytes": used_b,
                            "free_bytes": avail_b,
                            "capacity_pct": parts[4],
                        }
                    )
        rc, snap_out, _ = run_cmd(["tmutil", "listlocalsnapshots", "/"])
        if rc == 0:
            report["snapshots"] = [
                ln.strip()
                for ln in snap_out.splitlines()
                if ln.strip() and not ln.strip().startswith("Snapshots for disk")
            ]
    elif IS_WINDOWS:
        ps_cmd = (
            "Get-PSDrive -PSProvider FileSystem | "
            "Where-Object { $null -ne $_.Free } | "
            "Select-Object Name,Root,Used,Free | ConvertTo-Json -Compress"
        )
        rc, out, _ = run_powershell(ps_cmd, timeout=20)
        if rc == 0 and out.strip():
            try:
                data = json.loads(out)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    used_b = int(item.get("Used") or 0)
                    free_b = int(item.get("Free") or 0)
                    total_b = used_b + free_b
                    pct = f"{(used_b / total_b * 100):.0f}%" if total_b > 0 else "0%"
                    report["volumes"].append(
                        {
                            "mount": item.get("Root") or item.get("Name"),
                            "total_bytes": total_b,
                            "used_bytes": used_b,
                            "free_bytes": free_b,
                            "capacity_pct": pct,
                        }
                    )
            except json.JSONDecodeError:
                pass
        if not report["volumes"]:
            root = Path.home().anchor or "C:\\"
            usage = shutil.disk_usage(root)
            report["volumes"].append(
                {
                    "mount": root,
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                    "capacity_pct": f"{usage.used / usage.total * 100:.0f}%",
                }
            )
    else:
        usage = shutil.disk_usage("/")
        report["volumes"].append(
            {
                "mount": "/",
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "capacity_pct": f"{usage.used / usage.total * 100:.0f}%",
            }
        )
    return report


def get_memory_report() -> dict[str, Any]:
    mem: dict[str, Any] = {}
    if IS_MACOS:
        rc, out, _ = run_cmd(["sysctl", "-n", "hw.memsize"])
        if rc == 0 and out.strip().isdigit():
            mem["ram_total_bytes"] = int(out.strip())
        rc, out, _ = run_cmd(["sysctl", "-n", "vm.swapusage"])
        if rc == 0 and out.strip():
            mem["swap_raw"] = out.strip()
        rc, out, _ = run_cmd(["memory_pressure", "-Q"], timeout=15)
        if rc == 0 and out.strip():
            for line in reversed(out.splitlines()):
                if "free percentage" in line.lower():
                    mem["memory_free_pct"] = line.strip()
                    break
        rc, out, _ = run_cmd(["xcrun", "simctl", "list", "devices", "booted"], timeout=15)
        if rc == 0:
            booted = [ln.strip() for ln in out.splitlines() if "(Booted)" in ln]
            mem["booted_simulators"] = booted
    elif IS_WINDOWS:
        ps_cmd = (
            "$os = Get-CimInstance Win32_OperatingSystem; "
            "$pf = @(Get-CimInstance Win32_PageFileUsage | Where-Object { $null -ne $_ } | "
            "Select-Object Name,AllocatedBaseSize,CurrentUsage,PeakUsage); "
            "[PSCustomObject]@{"
            "TotalKB=$os.TotalVisibleMemorySize;"
            "FreeKB=$os.FreePhysicalMemory;"
            "PageFiles=$pf"
            "} | ConvertTo-Json -Compress -Depth 4"
        )
        rc, out, _ = run_powershell(ps_cmd, timeout=20)
        if rc == 0 and out.strip():
            try:
                data = json.loads(out)
                if isinstance(data, dict):
                    total_b = int(data.get("TotalKB") or 0) * 1024
                    free_b = int(data.get("FreeKB") or 0) * 1024
                    mem["ram_total_bytes"] = total_b
                    mem["ram_free_bytes"] = free_b
                    if total_b > 0:
                        mem["memory_free_pct"] = f"{free_b / total_b * 100:.0f}%"
                    raw_pf = data.get("PageFiles") or []
                    if isinstance(raw_pf, dict):
                        raw_pf = [raw_pf]
                    mem["pagefiles"] = [pf for pf in raw_pf if isinstance(pf, dict)]
            except json.JSONDecodeError:
                pass
    return mem


def list_processes() -> list[dict[str, Any]]:
    procs: list[dict[str, Any]] = []
    if IS_WINDOWS:
        ps_cmd = (
            "Get-CimInstance Win32_Process | "
            "Select-Object ProcessId,Name,WorkingSetSize,CreationDate,CommandLine | "
            "ConvertTo-Json -Compress"
        )
        rc, out, _ = run_powershell(ps_cmd, timeout=30)
        if rc == 0 and out.strip():
            try:
                data = json.loads(out)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pid = int(item.get("ProcessId") or 0)
                    rss_b = int(item.get("WorkingSetSize") or 0)
                    cmd = str(item.get("CommandLine") or item.get("Name") or "")
                    age_h = parse_win_creation_age_hours(item.get("CreationDate"))
                    procs.append(
                        {
                            "pid": pid,
                            "rss_bytes": rss_b,
                            "age_hours": round(age_h, 2),
                            "command": cmd,
                        }
                    )
            except json.JSONDecodeError:
                pass
        return procs

    rc, out, _ = run_cmd(["ps", "-axo", "pid,etime,rss,args"], timeout=45)
    if rc != 0:
        return procs
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            rss_b = int(parts[2]) * 1024
        except ValueError:
            continue
        age_h = parse_ps_etime_hours(parts[1])
        procs.append(
            {
                "pid": pid,
                "rss_bytes": rss_b,
                "age_hours": round(age_h, 2),
                "command": parts[3],
            }
        )
    return procs


def classify_process_bucket(command: str) -> str:
    low = command.lower()
    if any(k in low for k in ("simulatorruntime", "coresimulator", "simulator.app", "qemu-system", "emulator")):
        return "Simulators / Emulators"
    if any(k in low for k in ("xcode", "swift-frontend", "swbbuildservice", "xcodebuild", "sourcekit", "msbuild", "devenv")):
        return "IDE / Compilers"
    if any(k in low for k in ("claude", "codex", "antigravity", " agy", "/agy")):
        return "AI Agents"
    if any(k in low for k in ("chrome", "safari", "firefox", "edge", "arc", "brave", "ego lite", "ego helper", "webkit")):
        return "Browsers"
    if any(k in low for k in ("docker", "orbstack", "virtualization", "vmmem", "wsl")):
        return "Containers / VMs"
    if any(k in low for k in ("python", "node", "bun", "deno", "uv", "hindsight")):
        return "Node / Python"
    return "Other / OS"


def get_macos_proc_cwd(pid: int) -> str:
    if not IS_MACOS:
        return ""
    rc, out, _ = run_cmd(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], timeout=10)
    if rc != 0:
        return ""
    for line in out.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def find_orphaned_dev_servers(
    procs: list[dict[str, Any]],
    *,
    min_age_hours: float,
    extra_excludes: list[str],
) -> list[dict[str, Any]]:
    excludes = (
        tuple(t.lower() for t in PERSISTENT_SERVICE_TOKENS)
        + tuple(t.lower() for t in ACTIVE_WORKLOAD_TOKENS)
        + tuple(t.lower() for t in extra_excludes)
    )
    orphans: list[dict[str, Any]] = []
    my_pid = os.getpid()
    for p in procs:
        if p["pid"] == my_pid or p["age_hours"] < min_age_hours:
            continue
        cmd = p["command"]
        low = cmd.lower()
        if any(tok in low for tok in excludes):
            continue
        is_vite = bool(VITE_BIN_RE.search(low)) and (
            "node" in low or "npm exec" in low or "npx" in low
        )
        is_http_server = "http.server" in low and "python" in low
        is_scratch_next = False
        if "next-server" in low:
            # Protect persistent Next.js services: only flag next-server when
            # command line or cwd proves it runs out of a temp/scratch/worktree.
            if any(hint in low for hint in SCRATCH_PATH_HINTS):
                is_scratch_next = True
            elif IS_MACOS:
                cwd = get_macos_proc_cwd(p["pid"]).lower()
                if cwd and not any(tok in cwd for tok in excludes) and any(
                    hint in cwd for hint in SCRATCH_PATH_HINTS
                ):
                    is_scratch_next = True
        if is_vite or is_http_server or is_scratch_next:
            orphans.append(p)
    return orphans


def find_active_workloads(procs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    active: list[dict[str, Any]] = []
    my_pid = os.getpid()
    for p in procs:
        if p["pid"] == my_pid:
            continue
        low = p["command"].lower()
        if "sweep.py" in low:
            continue
        if any(tok in low for tok in ACTIVE_WORKLOAD_TOKENS):
            active.append(
                {
                    "pid": p["pid"],
                    "age_hours": p["age_hours"],
                    "rss_bytes": p["rss_bytes"],
                    "command": p["command"][:160],
                }
            )
    return active[:25]


def get_macos_open_paths() -> tuple[bool, set[str]]:
    if not IS_MACOS:
        return True, set()
    rc, out, _ = run_cmd(["lsof", "-n", "-Fn"], timeout=30)
    if rc != 0:
        return False, set()
    opened: set[str] = set()
    for line in out.splitlines():
        if line.startswith("n/"):
            raw = line[1:]
            k = norm_path_key(raw)
            opened.add(k)
            # lsof reports Unix domain sockets with their bind() path (/tmp/... or /var/...)
            # even though /tmp -> /private/tmp and /var -> /private/var on macOS.
            if k == "/tmp" or k.startswith("/tmp/"):
                opened.add("/private" + k)
            elif k == "/var" or k.startswith("/var/"):
                opened.add("/private" + k)
    return True, opened


def is_path_open_macos(path: Path, open_paths: set[str]) -> bool:
    if not open_paths:
        return False
    res_k = norm_path_key(os.path.realpath(str(path)))
    raw_k = norm_path_key(str(path))
    res_pref = res_k.rstrip("/") + "/"
    raw_pref = raw_k.rstrip("/") + "/"
    for op in open_paths:
        if op == res_k or op == raw_k or op.startswith(res_pref) or op.startswith(raw_pref):
            return True
    return False


def is_file_locked_windows(path: Path) -> bool:
    """Non-mutating exclusive-read probe via CreateFileW (dwShareMode=0).

    Fails closed (returns True) on sharing violation, access denied, or API error.
    Succeeds on unopen read-only files without writing or mutating metadata.
    """
    if not IS_WINDOWS or not path.is_file():
        return False
    try:
        k32 = _get_win_kernel32()
        handle = k32.CreateFileW(
            str(path),
            WIN_GENERIC_READ,
            0,  # dwShareMode=0: fails if any other handle is open
            None,
            WIN_OPEN_EXISTING,
            WIN_FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == WIN_INVALID_HANDLE_VALUE or handle is None:
            return True
        k32.CloseHandle(handle)
        return False
    except Exception:
        return True


def has_locked_file_windows(entry: Path) -> bool:
    """Return True if `entry` or any non-reparse/non-offline file inside it is locked."""
    if not IS_WINDOWS:
        return False
    if is_reparse_or_offline(entry):
        return False
    try:
        st = entry.lstat()
    except OSError:
        return True  # fail closed
    if not stat.S_ISDIR(st.st_mode):
        return is_file_locked_windows(entry)
    stack = [entry]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for item in it:
                    ip = Path(item.path)
                    if is_reparse_or_offline(ip):
                        continue
                    try:
                        ist = item.stat(follow_symlinks=False)
                    except OSError:
                        return True  # fail closed
                    if stat.S_ISDIR(ist.st_mode):
                        stack.append(ip)
                    elif is_file_locked_windows(ip):
                        return True
        except OSError:
            return True  # fail closed
    return False


def has_nested_git_repo(root: Path) -> bool:
    """Detect any `.git` file/dir inside `root` without crossing symlinks/mounts."""
    try:
        root_dev = root.lstat().st_dev
    except OSError:
        return True  # fail closed
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for item in it:
                    if item.name.lower() == ".git":
                        return True
                    ip = Path(item.path)
                    if is_reparse_or_offline(ip):
                        continue
                    try:
                        ist = item.stat(follow_symlinks=False)
                    except OSError:
                        return True  # fail closed on unreadable subtree
                    if not IS_WINDOWS and ist.st_dev != root_dev:
                        continue
                    if stat.S_ISDIR(ist.st_mode):
                        stack.append(ip)
        except OSError:
            return True  # fail closed
    return False


def git_safety_check(path: Path) -> tuple[bool, str]:
    """Verify `path` has zero git-tracked files and contains no nested git repos.

    Returns `(True, "ok")` only when safe; fails closed on git errors.
    Matches tracked paths via `ls-files -z` in Python to avoid git pathspec globbing
    and case-sensitivity mismatches on macOS APFS / Windows NTFS.
    """
    if has_nested_git_repo(path):
        return False, "nested .git repository or unreadable directory inside target"

    git_bin = shutil.which("git")
    if not git_bin:
        cur = Path(os.path.realpath(str(path)))
        for ancestor in (cur, *cur.parents):
            if (ancestor / ".git").exists():
                return False, "inside a git repository and `git` CLI is unavailable"
        return True, "ok"

    git_env = {**os.environ, "LC_ALL": "C", "LANG": "C"}
    target = path if path.is_dir() else path.parent
    rc, top, err = run_cmd(
        [git_bin, "-C", str(target), "rev-parse", "--show-toplevel"],
        timeout=10,
        env=git_env,
    )
    if rc != 0:
        if "not a git repository" in (err or "").lower():
            return True, "ok"
        return False, f"git rev-parse failed (rc={rc}): {(err or '').strip()[:120]}"

    repo_root = Path(os.path.realpath(top.strip()))
    resolved_target = Path(os.path.realpath(str(path)))
    # Case- and Unicode-NFC-aware relative path computation for macOS APFS / Windows NTFS
    repo_key = norm_path_key(repo_root)
    target_key = norm_path_key(resolved_target)
    sep = os.sep
    repo_prefix = repo_key.rstrip(sep) + sep
    if target_key == repo_key:
        rel_posix = ""
    elif target_key.startswith(repo_prefix):
        rel_posix = target_key[len(repo_prefix) :].replace("\\", "/").strip("/")
    else:
        return False, "unable to resolve target path relative to git root"

    rc, out, err = run_cmd(
        [git_bin, "-C", str(repo_root), "ls-files", "-z"],
        timeout=20,
        env=git_env,
    )
    if rc != 0:
        return False, f"git ls-files failed (rc={rc}): {(err or '').strip()[:120]}"

    entries = [e for e in out.split("\x00") if e]
    if not rel_posix:
        tracked = len(entries)
    else:
        prefix = rel_posix + "/"
        tracked = 0
        for e in entries:
            ek = e.replace("\\", "/")
            if IS_MACOS:
                ek = unicodedata.normalize("NFC", ek).lower()
            elif IS_WINDOWS:
                ek = ek.lower()
            if ek == rel_posix or ek.startswith(prefix):
                tracked += 1
    if tracked > 0:
        return False, f"{tracked} git-tracked files inside target"
    return True, "ok"


def validate_deletable_root(path: Path, *, allow_temp_root: bool = False) -> tuple[bool, str]:
    """Ensure a target directory is never a root, home, OS, or personal-data folder."""
    if not path.exists():
        return False, "does not exist"
    if not path.is_dir():
        return False, "not a directory"
    if is_reparse_or_offline(path):
        return False, "symlink, reparse point, or cloud placeholder"
    resolved = Path(os.path.realpath(str(path)))
    home = Path(os.path.realpath(str(Path.home())))

    exact_forbidden = {
        Path(resolved.anchor),
        home,
        home.parent,
        home / "Documents",
        home / "Pictures",
        home / "Downloads",
        home / "Desktop",
        home / "Music",
        home / "Movies",
        home / "Videos",
    }
    if not allow_temp_root:
        exact_forbidden.add(Path(os.path.realpath(tempfile.gettempdir())))
        if IS_MACOS:
            exact_forbidden.add(Path("/private/tmp"))
    prefix_forbidden: set[Path] = set()

    if IS_MACOS:
        exact_forbidden.update(
            {
                Path("/"),
                Path("/Users"),
                Path("/Library"),
                Path("/private"),
                Path("/private/var"),
                home / "Library",
                home / "Library" / "Application Support",
            }
        )
        prefix_forbidden.update(
            {
                Path("/System"),
                Path("/Applications"),
                Path("/usr"),
                Path("/opt"),
                Path("/bin"),
                Path("/sbin"),
                Path("/etc"),
                Path("/private/etc"),
                Path("/private/var/db"),
                Path("/private/var/vm"),
                Path("/private/var/folders"),
                home / "Library" / "CloudStorage",
            }
        )
    elif IS_WINDOWS:
        sys_drive = Path(os.environ.get("SystemDrive", "C:") + "\\")
        exact_forbidden.update(
            {
                sys_drive,
                sys_drive / "Users",
                home / "AppData",
                home / "AppData" / "Local",
                home / "AppData" / "Roaming",
            }
        )
        prefix_forbidden.update(
            {
                sys_drive / "Windows",
                sys_drive / "Program Files",
                sys_drive / "Program Files (x86)",
                home / "OneDrive",
            }
        )
        # Protect any OneDrive* folder under home (e.g. OneDrive - Company)
        try:
            for item in home.iterdir():
                if item.name.lower().startswith("onedrive"):
                    prefix_forbidden.add(item)
        except OSError:
            pass

    res_n = norm_path_key(resolved)
    sep = os.sep
    for fb in exact_forbidden:
        if res_n == norm_path_key(fb):
            return False, f"protected path: {resolved}"
    for pf in prefix_forbidden:
        pf_n = norm_path_key(pf)
        if res_n == pf_n or res_n.startswith(pf_n.rstrip(sep) + sep):
            return False, f"protected system/cloud subtree: {resolved}"
    return True, "ok"


def _unlock_non_symlink(path: Path, is_dir: bool) -> None:
    """Clear read-only/immutable bits strictly on a non-symlink/non-reparse item."""
    if is_reparse_or_offline(path):
        return
    try:
        if IS_MACOS:
            run_cmd(["chflags", "nouchg", str(path)], timeout=10)
            os.chmod(path, 0o700 if is_dir else 0o600)
        elif IS_WINDOWS:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        else:
            os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def remove_entry_safely(
    entry: Path,
    *,
    open_paths: set[str] | None = None,
    expected_dev: int | None = None,
) -> tuple[bool, str]:
    """Bottom-up safe remover: never follows symlinks, never crosses mounts,
    never recalls Windows cloud placeholders, never mutates parent directories.
    """
    if is_reparse_or_offline(entry):
        return False, "skipped symlink/reparse/offline"
    if IS_MACOS and open_paths and is_path_open_macos(entry, open_paths):
        return False, "in use (open handle)"
    try:
        root_st = entry.lstat()
    except OSError as exc:
        return False, str(exc)
    if not IS_WINDOWS and expected_dev is not None and root_st.st_dev != expected_dev:
        return False, "skipped mountpoint crossing filesystem boundary"

    if not stat.S_ISDIR(root_st.st_mode):
        if IS_WINDOWS and is_file_locked_windows(entry):
            return False, "in use (file locked)"
        try:
            entry.unlink()
            return True, "removed"
        except PermissionError:
            _unlock_non_symlink(entry, is_dir=False)
            try:
                entry.unlink()
                return True, "removed"
            except OSError as exc:
                return False, str(exc)
        except OSError as exc:
            return False, str(exc)

    # Directory: walk top-down first to unlock unreadable/immutable dirs strictly inside `entry`,
    # collect nodes safely without crossing symlinks/reparse/mounts, then delete bottom-up.
    root_dev = expected_dev if expected_dev is not None else root_st.st_dev
    uf_immutable = getattr(stat, "UF_IMMUTABLE", 0)
    dirs_postorder: list[Path] = []
    skipped_any = False
    stack: list[tuple[Path, bool]] = [(entry, False)]

    while stack:
        cur, visited = stack.pop()
        if visited:
            dirs_postorder.append(cur)
            continue

        # Ensure directory inside `entry` is readable/searchable/writable & non-immutable before scanning.
        try:
            cur_st = cur.lstat()
        except OSError:
            skipped_any = True
            continue
        needs_unlock = (
            (not IS_WINDOWS and (cur_st.st_mode & 0o700) != 0o700)
            or (IS_MACOS and bool(getattr(cur_st, "st_flags", 0) & uf_immutable))
        )
        if needs_unlock:
            _unlock_non_symlink(cur, is_dir=True)

        stack.append((cur, True))
        try:
            with os.scandir(cur) as it:
                children = list(it)
        except OSError:
            skipped_any = True
            continue

        for item in children:
            cp = Path(item.path)
            if is_reparse_or_offline(cp):
                # On Windows, skip all reparse points / junctions / OneDrive placeholders.
                if IS_WINDOWS:
                    skipped_any = True
                    continue
                # On POSIX, unlinking a nested symlink (e.g. node_modules/.bin/* in _npx)
                # removes only the link entry without following or mutating its target.
                try:
                    cp.unlink()
                except OSError:
                    skipped_any = True
                continue
            try:
                cst = item.stat(follow_symlinks=False)
            except OSError:
                skipped_any = True
                continue
            if not IS_WINDOWS and cst.st_dev != root_dev:
                skipped_any = True
                continue
            if IS_MACOS and open_paths and is_path_open_macos(cp, open_paths):
                skipped_any = True
                continue
            if stat.S_ISDIR(cst.st_mode):
                stack.append((cp, False))
            else:
                if IS_WINDOWS and is_file_locked_windows(cp):
                    skipped_any = True
                    continue
                try:
                    cp.unlink()
                except PermissionError:
                    _unlock_non_symlink(cp, is_dir=False)
                    try:
                        cp.unlink()
                    except OSError:
                        skipped_any = True
                except OSError:
                    skipped_any = True

    for d in dirs_postorder:
        try:
            d.rmdir()
        except PermissionError:
            _unlock_non_symlink(d, is_dir=True)
            try:
                d.rmdir()
            except OSError:
                skipped_any = True
        except OSError:
            skipped_any = True

    if entry.exists():
        return False, "partially kept (protected/in-use/mountpoint items preserved)"
    return (not skipped_any), "removed"


def get_known_cache_dirs() -> list[tuple[str, Path]]:
    home = Path.home()
    dirs: list[tuple[str, Path]] = [
        ("npm_cache", home / ".npm"),
        ("npm_npx", home / ".npm" / "_npx"),
        ("uv_cache", home / ".cache" / "uv"),
        ("go_modcache", home / "go" / "pkg" / "mod"),
        ("bun_install", home / ".bun" / "install"),
    ]
    if IS_MACOS:
        dirs.extend(
            [
                ("private_tmp", Path("/private/tmp")),
                ("homebrew_cache", home / "Library" / "Caches" / "Homebrew"),
                ("pnpm_cache", home / "Library" / "Caches" / "pnpm"),
                ("pip_cache", home / "Library" / "Caches" / "pip"),
                ("xcode_derived", home / "Library" / "Developer" / "Xcode" / "DerivedData"),
                ("coresim_devices", home / "Library" / "Developer" / "CoreSimulator" / "Devices"),
                (
                    "aerial_wallpapers",
                    home / "Library" / "Application Support" / "com.apple.wallpaper" / "aerials" / "videos",
                ),
            ]
        )
    elif IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        temp_dir = Path(tempfile.gettempdir())
        dirs.extend(
            [
                ("npm_cache_win", local_app / "npm-cache"),
                ("npm_npx_win", local_app / "npm-cache" / "_npx"),
                ("user_temp", temp_dir),
                ("crash_dumps", local_app / "CrashDumps"),
                ("pip_cache", local_app / "pip" / "Cache"),
                ("uv_cache_win", local_app / "uv" / "cache"),
                ("pnpm_store_win", local_app / "pnpm" / "store"),
                ("nuget_cache", home / ".nuget" / "packages"),
            ]
        )
    return [(label, p) for label, p in dirs if p.exists() and not is_reparse_or_offline(p)]


def run_audit(
    min_age_hours: float,
    extra_excludes: list[str],
    *,
    skip_caches: bool = False,
) -> dict[str, Any]:
    with ThreadPoolExecutor(max_workers=4) as pool:
        disk_fut = pool.submit(get_disk_report)
        mem_fut = pool.submit(get_memory_report)
        procs_fut = pool.submit(list_processes)

        cache_futs = []
        if not skip_caches:
            for label, path in get_known_cache_dirs():
                cache_futs.append((label, path, pool.submit(safe_dir_size_bytes, path)))

        disk_data = disk_fut.result()
        mem_data = mem_fut.result()
        procs = procs_fut.result()
        caches = []
        for label, path, fut in cache_futs:
            caches.append({"label": label, "path": str(path), "size_bytes": fut.result()})

    buckets: dict[str, dict[str, Any]] = {}
    total_rss = 0
    for p in procs:
        b = classify_process_bucket(p["command"])
        slot = buckets.setdefault(b, {"rss_bytes": 0, "count": 0})
        slot["rss_bytes"] += p["rss_bytes"]
        slot["count"] += 1
        total_rss += p["rss_bytes"]

    sorted_buckets = sorted(
        ({"bucket": k, **v} for k, v in buckets.items()),
        key=lambda x: -x["rss_bytes"],
    )
    orphans = find_orphaned_dev_servers(
        procs, min_age_hours=min_age_hours, extra_excludes=extra_excludes
    )
    active = find_active_workloads(procs)
    caches.sort(key=lambda x: -x["size_bytes"])

    return {
        "timestamp": dt.datetime.now().astimezone().isoformat(),
        "platform": platform.platform(),
        "sys_platform": sys.platform,
        "disk": disk_data,
        "memory": mem_data,
        "processes": {
            "total_count": len(procs),
            "total_rss_bytes": total_rss,
            "buckets": sorted_buckets,
            "active_workloads": active,
            "orphaned_dev_servers": orphans,
        },
        "caches": caches,
    }


def _resolve_tool_cmd(tool: str, args: list[str]) -> list[str] | None:
    exe = shutil.which(tool)
    if not exe:
        return None
    if IS_WINDOWS and exe.lower().endswith((".cmd", ".bat")):
        return ["cmd.exe", "/c", exe, *args]
    return [exe, *args]


def run_phase1(apply: bool, min_age_hours: float, extra_excludes: list[str]) -> dict[str, Any]:
    candidates: list[tuple[str, str, list[str], dict[str, str] | None]] = [
        ("npm", "npm", ["cache", "clean", "--force"], None),
        ("pnpm", "pnpm", ["store", "prune"], None),
        ("uv", "uv", ["cache", "clean"], None),
        ("go", "go", ["clean", "-cache", "-modcache"], None),
        ("bun", "bun", ["pm", "cache", "rm"], None),
        ("dotnet", "dotnet", ["nuget", "locals", "temp", "--clear"], None),
    ]
    if shutil.which("pip3"):
        candidates.append(("pip3", "pip3", ["cache", "purge"], None))
    elif shutil.which("pip"):
        candidates.append(("pip", "pip", ["cache", "purge"], None))
    if IS_MACOS:
        env = dict(os.environ)
        env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
        candidates.append(("brew", "brew", ["cleanup", "--prune=all"], env))

    native_cleaners: list[tuple[str, list[str], dict[str, str] | None]] = []
    for name, tool, tool_args, env in candidates:
        resolved = _resolve_tool_cmd(tool, tool_args)
        if resolved:
            native_cleaners.append((name, resolved, env))

    cleaner_results: list[dict[str, Any]] = []
    for name, cmd, env in native_cleaners:
        if not apply:
            cleaner_results.append({"tool": name, "command": cmd, "status": "would-run"})
            continue
        rc, out, err = run_cmd(cmd, timeout=120, env=env)
        cleaner_results.append(
            {
                "tool": name,
                "command": cmd,
                "exit_code": rc,
                "output_tail": (out or err).strip().splitlines()[-3:],
            }
        )

    # Scan orphaned dev servers AFTER cache cleaners finish to avoid PID-reuse TOCTOU.
    procs = list_processes()
    orphans = find_orphaned_dev_servers(
        procs, min_age_hours=min_age_hours, extra_excludes=extra_excludes
    )

    orphan_report: dict[str, Any] = {
        "found": len(orphans),
        "total_rss_bytes": sum(o["rss_bytes"] for o in orphans),
        "stopped": 0,
        "remaining_pids": [],
        "skipped_permission_pids": [],
        "targets": orphans,
    }

    if apply and orphans:
        attempted: list[int] = []
        skipped_perm: list[int] = []
        failed_pids: list[int] = []
        for proc in orphans:
            pid = proc["pid"]
            if IS_WINDOWS:
                access = win_check_process_terminate_access(pid)
                if access == "denied":
                    skipped_perm.append(pid)
                    continue
                if access == "gone":
                    attempted.append(pid)
                    continue
                rc, _, _ = run_cmd(["taskkill", "/PID", str(pid), "/T"], timeout=10)
                if rc in (0, 128):
                    attempted.append(pid)
                else:
                    # Headless console dev servers (node.exe/python.exe) ignore WM_CLOSE
                    # and require /F on the exact verified PID (already access-checked above).
                    rc_f, _, _ = run_cmd(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=10)
                    if rc_f in (0, 128):
                        attempted.append(pid)
                    else:
                        failed_pids.append(pid)
            else:
                try:
                    os.kill(pid, signal.SIGTERM)
                    attempted.append(pid)
                except ProcessLookupError:
                    attempted.append(pid)
                except PermissionError:
                    skipped_perm.append(pid)
        if attempted:
            time.sleep(2)
        after_pids = {p["pid"] for p in list_processes()}
        remaining = [pid for pid in attempted if pid in after_pids]
        orphan_report["remaining_pids"] = remaining
        orphan_report["skipped_permission_pids"] = skipped_perm
        if failed_pids:
            orphan_report["failed_pids"] = failed_pids
        orphan_report["stopped"] = len(attempted) - len(remaining)

    return {
        "mode": "apply" if apply else "dry-run",
        "native_cleaners": cleaner_results,
        "orphaned_dev_servers": orphan_report,
    }


def run_tier1(
    apply: bool,
    confirm_tier1: bool,
    min_age_hours: float,
    extra_dirs: list[str],
) -> dict[str, Any]:
    mutate = apply and confirm_tier1
    if apply and not confirm_tier1:
        return {
            "error": "Refused: --tier1 --apply also requires --confirm-tier1 after user review.",
            "mode": "blocked",
        }

    lsof_ok, open_paths = get_macos_open_paths() if IS_MACOS else (True, set())
    home = Path.home()
    actions: list[dict[str, Any]] = []
    total_freed = 0

    def process_dir_contents(
        label: str,
        root: Path,
        *,
        require_age_hours: float | None = None,
        check_protected_tokens: bool = False,
        require_user_owned: bool = False,
        check_git: bool = False,
        allow_temp_root: bool = False,
    ) -> None:
        nonlocal total_freed
        ok, reason = validate_deletable_root(root, allow_temp_root=allow_temp_root)
        if not ok:
            actions.append({"label": label, "path": str(root), "status": f"skipped ({reason})"})
            return
        if IS_MACOS and not lsof_ok:
            actions.append(
                {
                    "label": label,
                    "path": str(root),
                    "status": "blocked (lsof open-handle check failed; refusing to delete active files)",
                }
            )
            return
        if check_git:
            git_ok, git_reason = git_safety_check(root)
            if not git_ok:
                actions.append(
                    {
                        "label": label,
                        "path": str(root),
                        "status": f"blocked ({git_reason})",
                    }
                )
                return

        try:
            root_dev = root.lstat().st_dev
            children = list(root.iterdir())
        except OSError as exc:
            actions.append({"label": label, "path": str(root), "status": f"skipped ({exc})"})
            return

        now = time.time()
        uid = os.getuid() if hasattr(os, "getuid") else None
        before = max(0, safe_dir_size_bytes(root))
        candidates = 0
        removed = 0
        kept = 0
        est_candidate_bytes = 0

        for child in children:
            name = child.name
            if check_protected_tokens:
                if name.startswith(".") or any(tok in name.lower() for tok in TEMP_PROTECTED_TOKENS):
                    kept += 1
                    continue
            if is_reparse_or_offline(child):
                kept += 1
                continue
            try:
                st = child.lstat()
            except OSError:
                kept += 1
                continue
            if not IS_WINDOWS and st.st_dev != root_dev:
                kept += 1
                continue
            if require_user_owned and uid is not None and st.st_uid != uid:
                kept += 1
                continue
            if require_age_hours is not None:
                newest = newest_mtime_in_entry(child)
                if newest is None or (now - newest) / 3600.0 < require_age_hours:
                    kept += 1
                    continue
            if IS_MACOS and is_path_open_macos(child, open_paths):
                kept += 1
                continue
            if IS_WINDOWS and has_locked_file_windows(child):
                kept += 1
                continue

            candidates += 1
            if not mutate:
                est_candidate_bytes += max(0, safe_dir_size_bytes(child))
                continue
            ok_rm, _ = remove_entry_safely(
                child,
                open_paths=open_paths,
                expected_dev=None if IS_WINDOWS else root_dev,
            )
            if ok_rm:
                removed += 1
            else:
                kept += 1

        if not mutate:
            actions.append(
                {
                    "label": label,
                    "path": str(root),
                    "mode": "dry-run",
                    "before_bytes": before,
                    "would_remove_entries": candidates,
                    "would_keep_entries": kept,
                    "estimated_reclaim_bytes": est_candidate_bytes,
                }
            )
            return

        after = max(0, safe_dir_size_bytes(root))
        freed = max(0, before - after)
        total_freed += freed
        actions.append(
            {
                "label": label,
                "path": str(root),
                "mode": "apply",
                "before_bytes": before,
                "after_bytes": after,
                "freed_bytes": freed,
                "removed_entries": removed,
                "kept_entries": kept,
            }
        )

    # Cross-platform _npx cache
    process_dir_contents("npm _npx cache", home / ".npm" / "_npx")

    if IS_MACOS:
        process_dir_contents(
            "macOS inactive aerial wallpapers",
            home / "Library" / "Application Support" / "com.apple.wallpaper" / "aerials" / "videos",
        )
        process_dir_contents(
            "macOS stale /private/tmp",
            Path("/private/tmp"),
            require_age_hours=min_age_hours,
            check_protected_tokens=True,
            require_user_owned=True,
            allow_temp_root=True,
        )
    elif IS_WINDOWS:
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        process_dir_contents("Windows npm-cache _npx", local_app / "npm-cache" / "_npx")
        process_dir_contents(
            "Windows CrashDumps",
            local_app / "CrashDumps",
            require_age_hours=min_age_hours,
        )
        process_dir_contents(
            "Windows stale %TEMP%",
            Path(tempfile.gettempdir()),
            require_age_hours=min_age_hours,
            check_protected_tokens=True,
            allow_temp_root=True,
        )

    for raw in extra_dirs:
        p = Path(raw).expanduser()
        process_dir_contents(f"extra-dir: {p.name}", p, check_git=True)

    return {
        "mode": "apply" if mutate else "dry-run",
        "actions": actions,
        "total_freed_bytes": total_freed,
    }


def print_human_audit(data: dict[str, Any]) -> None:
    print(f"System Sweep Audit ({data['platform']}) @ {data['timestamp']}")
    print("\n== Disk Volumes ==")
    for v in data["disk"]["volumes"]:
        print(
            f"  {v['mount']:24s}  used={human_bytes(v['used_bytes']):>10s}  "
            f"free={human_bytes(v['free_bytes']):>10s}  cap={v['capacity_pct']}"
        )
    if data["disk"]["snapshots"]:
        print(f"  APFS local snapshots: {len(data['disk']['snapshots'])}")

    print("\n== Memory & Swap/Pagefile ==")
    mem = data["memory"]
    if "ram_total_bytes" in mem:
        print(f"  Total RAM: {human_bytes(mem['ram_total_bytes'])}")
    if "memory_free_pct" in mem:
        print(f"  Memory free: {mem['memory_free_pct']}")
    if "swap_raw" in mem:
        print(f"  Swap: {mem['swap_raw']}")
    if mem.get("pagefiles"):
        for pf in mem["pagefiles"]:
            if not isinstance(pf, dict):
                continue
            print(
                f"  PageFile {pf.get('Name')}: used={pf.get('CurrentUsage')} MiB / "
                f"alloc={pf.get('AllocatedBaseSize')} MiB"
            )
    if mem.get("booted_simulators"):
        print(f"  Booted iOS Simulators ({len(mem['booted_simulators'])}):")
        for sim in mem["booted_simulators"]:
            print(f"    - {sim}")

    print("\n== Process RSS Buckets ==")
    for b in data["processes"]["buckets"]:
        print(f"  {human_bytes(b['rss_bytes']):>10s} ({b['count']:4d} procs)  {b['bucket']}")

    orphans = data["processes"]["orphaned_dev_servers"]
    print(f"\n== Orphaned Dev Servers (>= threshold): {len(orphans)} ==")
    for o in orphans[:15]:
        print(f"  PID {o['pid']:6d}  age={o['age_hours']:6.1f}h  {human_bytes(o['rss_bytes']):>9s}  {o['command'][:90]}")

    active = data["processes"]["active_workloads"]
    print(f"\n== Active Workloads Detected (DO NOT INTERRUPT): {len(active)} ==")
    for a in active[:10]:
        print(f"  PID {a['pid']:6d}  age={a['age_hours']:6.1f}h  {a['command'][:90]}")

    print("\n== Known Cache / Temp Sizes ==")
    for c in data["caches"]:
        if c["size_bytes"] < 0:
            print(f"   (timeout)  {c['label']:20s}  {c['path']}")
        elif c["size_bytes"] > 0:
            print(f"  {human_bytes(c['size_bytes']):>10s}  {c['label']:20s}  {c['path']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Cross-platform (macOS + Windows) safe memory and disk sweep tool."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", action="store_true", help="Read-only system audit (default)")
    mode.add_argument("--phase1", action="store_true", help="Native cache cleanups + orphaned dev servers")
    mode.add_argument("--tier1", action="store_true", help="Regenerable temp/wallpaper/_npx/extra-dir cleanup")
    parser.add_argument("--apply", action="store_true", help="Execute changes (default is dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying anything")
    parser.add_argument(
        "--confirm-tier1",
        action="store_true",
        help="Required alongside --tier1 --apply to confirm user authorization",
    )
    parser.add_argument(
        "--min-age-hours",
        type=float,
        default=24.0,
        help="Minimum age in hours for stale temp files and orphaned dev servers (default: 24)",
    )
    parser.add_argument(
        "--exclude-proc",
        action="append",
        default=[],
        help="Additional process substring to protect from Phase 1 termination (repeatable)",
    )
    parser.add_argument(
        "--extra-dir",
        action="append",
        default=[],
        help="Additional user-authorized directory to clear contents of in --tier1 (repeatable)",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Skip cache directory size scans during --audit for rapid memory/disk triage",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    args = parser.parse_args(argv)

    if args.min_age_hours < 1.0:
        parser.error("--min-age-hours must be >= 1.0")

    apply_flag = bool(args.apply and not args.dry_run)

    if args.phase1:
        res = run_phase1(apply_flag, args.min_age_hours, args.exclude_proc)
        print(json.dumps(res, indent=2))
        return 0

    if args.tier1:
        res = run_tier1(apply_flag, args.confirm_tier1, args.min_age_hours, args.extra_dir)
        print(json.dumps(res, indent=2))
        return 2 if res.get("mode") == "blocked" else 0

    data = run_audit(args.min_age_hours, args.exclude_proc, skip_caches=args.fast)
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        print_human_audit(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
