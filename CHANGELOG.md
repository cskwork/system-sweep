# Changelog

All notable changes to `system-sweep` are documented in this file.

## [v0.1.0] - 2026-12-02

### Added
- Portable cross-platform system prompt ([`SYSTEM_PROMPT.md`](SYSTEM_PROMPT.md)) and agent skill ([`SKILL.md`](SKILL.md)) for evidence-first macOS and Windows memory and disk optimization.
- Platform reference guides for macOS ([`references/macos.md`](references/macos.md)) and Windows ([`references/windows.md`](references/windows.md)).
- Zero-dependency Python 3.9+ CLI ([`scripts/sweep.py`](scripts/sweep.py)) supporting:
  - Read-only `--audit` (`--json` supported) covering disk volumes, APFS snapshots, swap/pagefile, RAM headroom, process RSS buckets, active workloads, orphaned dev servers (`>= 24h`), and known caches.
  - Gated `--phase1` (`--dry-run` default; `--apply` to execute) for native package-manager cache cleanups (`npm`, `pnpm`, `uv`, `pip`, `go`, `bun`, `brew`, `dotnet`) and graceful termination of verified orphaned dev servers.
  - Double-gated `--tier1` (`--apply --confirm-tier1`) with protected-root checks, symlink/Win32 reparse-point & OneDrive offline guards, open-handle checks (`lsof` on macOS, lock probe on Windows), and git-tracked file checks for `--extra-dir`.
