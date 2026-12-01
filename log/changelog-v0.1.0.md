## v0.1.0 (2026-12-02)

Initial cross-platform release of **system-sweep** for **macOS** and **Windows**.

### Highlights
- **Portable System Prompt & Agent Skill:** [`SYSTEM_PROMPT.md`](SYSTEM_PROMPT.md) and [`SKILL.md`](SKILL.md) enforce an evidence-first, four-stage memory & disk sweep (Audit → Protect Live Work → Two Gated Tiers → Verify & Attribute Honestly).
- **Zero-Dependency Cross-Platform CLI (`scripts/sweep.py`):**
  - `--audit` (`--json`): Read-only snapshot of disk usage, APFS local snapshots, swap/pagefile, memory headroom, process RSS buckets, active workloads, orphaned dev servers (`>= 24h`), and caches on both macOS and Windows.
  - `--phase1` (`--dry-run` default; `--apply` to run): Native cache cleaners (`npm`, `pnpm`, `uv`, `pip`, `go`, `bun`, `brew`, `dotnet`) plus graceful stop (`SIGTERM` / `taskkill /PID /T`) of verified orphaned dev servers while excluding persistent services.
  - `--tier1` (`--apply --confirm-tier1` required): Safe removal of `~/.npm/_npx`, inactive macOS aerial wallpapers (preserving the open active `.mov`), stale `/private/tmp` or `%TEMP%` (`>= 24h`), Windows `CrashDumps`, and optional untracked `--extra-dir` targets.
- **Built-in Safety Guards:** Protected system/home/user roots, symlink + Windows reparse-point/OneDrive offline placeholder refusal, open-handle/file-lock skips, git-tracked file blocking (`git ls-files`), and zero shell `rm -rf`.
- **Platform Guides:** [`references/macos.md`](references/macos.md) and [`references/windows.md`](references/windows.md).
