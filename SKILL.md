---
name: system-sweep
description: Audit and safely reclaim RAM, swap/pagefile, and disk space on macOS and Windows. Use when disk space is low, memory pressure or swap is high, orphaned dev servers pile up, or the user asks to optimize, clean, or sweep macOS or Windows memory and storage.
---

# system-sweep

Evidence-first memory and disk optimization for **macOS** and **Windows** using a zero-dependency Python helper ([`scripts/sweep.py`](scripts/sweep.py)) and gated safety tiers.

## Branches & References
- **macOS host:** read [`references/macos.md`](references/macos.md) before running platform checks or aerial-wallpaper/simulator cleanup.
- **Windows host:** read [`references/windows.md`](references/windows.md) before running PowerShell checks, reparse-point guards, or `%TEMP%`/CrashDumps cleanup.
- **Standalone prompt:** [`SYSTEM_PROMPT.md`](SYSTEM_PROMPT.md) carries the portable operating contract for agents without skill loading.

## Procedure

### 1. Audit First (Read-Only)
Run the bundled cross-platform audit and capture the baseline JSON receipt:
```sh
python3 scripts/sweep.py --audit --json
```
On Windows PowerShell use `py -3` or `python`. Inspect active builds, booted simulators/emulators, persistent services, orphaned dev servers (`>= 24h`), and top disk consumers before mutating anything.

**Completion criterion:** Baseline free disk, swap/pagefile, memory headroom, active workloads, and top disk consumers are recorded.

### 2. Run Phase 1 (Zero-Risk Native Caches & Orphaned Dev Servers)
Preview first, then apply once the process list is verified free of persistent services:
```sh
python3 scripts/sweep.py --phase1 --dry-run
python3 scripts/sweep.py --phase1 --apply
```
Phase 1 runs installed native cache cleaners (`npm`, `pnpm`, `uv`, `pip`, `go`, `bun`, `brew`, `dotnet`) and gracefully stops verified orphaned dev servers (`vite`, `http.server`, scratch `next-server`) running `>= 24h`. Pass `--exclude-proc <substring>` for any long-lived local server you want to keep.

**Completion criterion:** Every native cleaner exit code and every stopped PID is recorded with post-Phase-1 disk and swap metrics.

### 3. Propose Tier 1 & Tier 2, Wait for Explicit Approval
Present exact paths, measured sizes, open-handle checks, and git-tracking checks (`git ls-files`) for:
- **Tier 1 (Regenerable):** Stale temp files (`>= 24h`, user-owned, zero open handles), `~/.npm/_npx`, inactive macOS aerial wallpaper videos (keeping any `.mov` currently open by `Wallpaper`), Windows `%LOCALAPPDATA%\CrashDumps`, and user-confirmed untracked QA evidence/trace directories.
- **Tier 2 (Review Required):** Rendered media, local VM images, old build trees, and retired simulators/emulators.

Wait for explicit user authorization naming the tier or paths. Preview and execute approved Tier 1 targets with:
```sh
python3 scripts/sweep.py --tier1 --dry-run [--extra-dir /path/to/untracked/evidence]
python3 scripts/sweep.py --tier1 --apply --confirm-tier1 [--extra-dir /path/to/untracked/evidence]
```

**Completion criterion:** Only authorized targets were removed, zero tracked git files or open handles were disturbed, and per-target freed bytes are recorded.

### 4. Verify & Report With Honest Attribution
Re-run `python3 scripts/sweep.py --audit --json` and compare against the baseline:
- Report exact before/after disk available, used, swap/pagefile, and process counts.
- Attribute direct cache/file savings separately from concurrent swap/pagefile contraction or background jobs finishing.
- Verify active workloads and git working trees remain intact, and list operational fixes that prevent recurrence.
