# system-sweep

Cross-platform (**macOS** + **Windows**) system prompt, agent skill, and zero-dependency Python CLI for evidence-first memory, swap/pagefile, and disk optimization.

## Why This Exists
Blind cleanup scripts delete live build artifacts, kill active dev/memory daemons, follow Windows junctions into user data, or stall traversing macOS cloud/device mounts (`CloudStorage`, `CoreDevice/DeviceFS`). `system-sweep` enforces a strict four-stage workflow:

1. **Audit first (read-only):** Measure disk free/used, swap/pagefile, memory headroom, process RSS grouped by subsystem, active workloads, orphaned dev servers (`>= 24h`), and known caches.
2. **Protect live work:** Automatically detect active builds/QA runs (`xcodebuild`, `simctl`, `codex`, `claude`, `gradle`, `msbuild`), persistent services (`hindsight`, databases, `ollama`), open file handles (`lsof` on macOS; file locks on Windows), Windows reparse points / OneDrive offline placeholders, and git-tracked files.
3. **Two gated cleanup tiers:**
   - **Phase 1 (zero-risk):** Native package-manager cache cleanups (`npm`, `pnpm`, `uv`, `pip`, `go`, `bun`, `brew`, `dotnet`) and graceful termination of verified orphaned dev servers (`>= 24h`).
   - **Tier 1 (explicit user confirmation):** Regenerable temp files (`>= 24h`, user-owned, zero open handles), `~/.npm/_npx`, inactive macOS aerial wallpapers (preserving any `.mov` currently open by `Wallpaper`), Windows `%LOCALAPPDATA%\CrashDumps`, and optional untracked `--extra-dir` evidence/trace directories.
4. **Verify & attribute honestly:** Re-measure disk, inodes, swap/pagefile, and git cleanliness, separating direct savings from concurrent swap contraction.

## Quickstart

### As a System Prompt (Any Coding Agent)
Paste [`SYSTEM_PROMPT.md`](SYSTEM_PROMPT.md) into your agent's system prompt or project instructions.

### As a Skill (Claude Code / Codex / Antigravity)
Copy or symlink this repository into your agent's skills directory so [`SKILL.md`](SKILL.md) is discovered automatically:

**macOS:**
```sh
git clone https://github.com/cskwork/system-sweep.git ~/.agents/skills/system-sweep
```

**Windows (PowerShell):**
```powershell
git clone https://github.com/cskwork/system-sweep.git "$HOME\.agents\skills\system-sweep"
```

### Direct CLI Usage (Python 3.9+, stdlib only)

**1. Read-only audit (macOS or Windows):**
```sh
python3 scripts/sweep.py --audit
python3 scripts/sweep.py --audit --json
```
*(On Windows PowerShell, use `py -3 scripts\sweep.py --audit`.)*

**2. Phase 1 — Preview, then apply safe native cache cleanups & stop orphaned dev servers (`>= 24h`):**
```sh
python3 scripts/sweep.py --phase1 --dry-run
python3 scripts/sweep.py --phase1 --apply
```
Protect any custom long-running process with `--exclude-proc <substring>`.

**3. Tier 1 — Preview, then apply regenerable temp/wallpaper/`_npx`/evidence cleanup:**
```sh
python3 scripts/sweep.py --tier1 --dry-run
python3 scripts/sweep.py --tier1 --apply --confirm-tier1
```
Optionally include user-approved untracked QA evidence or trace directories (blocked automatically if any git-tracked files exist inside):
```sh
python3 scripts/sweep.py --tier1 --apply --confirm-tier1 --extra-dir /path/to/untracked/evidence
```

## Platform Support & Safety Guards

| Safety Guard | macOS | Windows |
|---|---|---|
| Single-filesystem / mount boundary | `du -x` + `st_dev` check | Win32 `GetFileAttributesW` skips reparse points (`0x0400`) & OneDrive offline placeholders (`0x1000`, `0x40000`, `0x400000`) |
| Open file handles | `lsof -n` (fail-closed) preserves open active aerial wallpapers, `_npx`, and in-use `/private/tmp` items | Non-mutating Win32 `CreateFileW` exclusive-read probe (`dwShareMode=0`) skips locked `%TEMP%` and `CrashDumps` files |
| Protected roots | Case-insensitive checks refuse `/`, `/Users`, `/System`, `/Applications`, `/etc`, `/Library`, `~`, `~/Documents`, `~/Library/CloudStorage`, `/private/tmp` as `--extra-dir`, etc. | Refuses drive roots, `C:\Windows`, `Program Files`, `C:\Users`, `%USERPROFILE%`, `Documents`, `OneDrive*`, `%TEMP%` as `--extra-dir`, etc. |
| Git protection | Refuses `--extra-dir` containing tracked files (`git ls-files`) or any nested `.git` repo (fails closed on git errors) | Same |
| Process termination | `SIGTERM` only (never blind `kill -9`), scanned after cache cleaners to avoid PID reuse | `taskkill /PID <pid> /T` (falling back to `/T /F` on exact verified PID for headless console dev servers; never `/IM`) |
| No shell `rm -rf` | Pure Python bottom-up safe traversal checking mounts, symlinks, and open handles at every level | Pure Python bottom-up safe traversal checking reparse points, cloud placeholders, and file locks at every level |

## Reference Docs
- [`SYSTEM_PROMPT.md`](SYSTEM_PROMPT.md) — Portable system prompt for any LLM agent
- [`SKILL.md`](SKILL.md) — Agent skill definition
- [`references/macos.md`](references/macos.md) — macOS diagnostics, APFS/swap notes, and known traps
- [`references/windows.md`](references/windows.md) — Windows PowerShell diagnostics, reparse-point guards, and WSL2/DISM notes

## License
[MIT](LICENSE)
