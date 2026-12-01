# Windows Reference

Platform-specific diagnostics, traps, and verification checks for Windows 10 and Windows 11 (PowerShell 5.1 / 7+ and Python 3.9+).

## Baseline Commands (PowerShell)
- **Drives:** `Get-PSDrive -PSProvider FileSystem | Select-Object Name, Used, Free`
- **RAM & Pagefile:**
  - `Get-CimInstance Win32_OperatingSystem | Select-Object TotalVisibleMemorySize, FreePhysicalMemory, TotalVirtualMemorySize, FreeVirtualMemory`
  - `Get-CimInstance Win32_PageFileUsage | Select-Object Name, AllocatedBaseSize, CurrentUsage, PeakUsage`
- **Processes with command lines & age:**
  - `Get-CimInstance Win32_Process | Select-Object ProcessId, CreationDate, WorkingSetSize, Name, CommandLine`
- **Volume Shadow Copies (read-only audit, admin prompt if elevated):** `vssadmin list shadows`
- **WSL2 / Docker virtual disks (read-only audit):** check `%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx` and `%LOCALAPPDATA%\Packages\*Linux*\LocalState\ext4.vhdx`

## Known Windows Traps
1. **Never traverse reparse points, junctions, or OneDrive cloud placeholders.**
   - Directories such as `Application Data`, `Local Settings`, `My Documents`, or OneDrive Files On-Demand carry `FILE_ATTRIBUTE_REPARSE_POINT` (`0x0400`) or `FILE_ATTRIBUTE_OFFLINE` (`0x1000`).
   - Traversing or deleting across a junction can follow links outside the target or trigger cloud hydration downloads. `scripts/sweep.py` inspects Win32 file attributes via `ctypes.windll.kernel32.GetFileAttributesW` and skips reparse points and offline placeholders automatically.
2. **File locks prevent unsafe deletion—respect them.**
   - Active apps hold open handles in `%TEMP%` and `%LOCALAPPDATA%\Temp`. Treat `PermissionError` / `OSError` (`WinError 32` sharing violation) as an in-use skip rather than forcing termination of unknown processes.
3. **Exact-PID termination of orphaned dev servers.**
   - Attempt `taskkill /PID <pid> /T` first, falling back to `taskkill /PID <pid> /T /F` strictly on the exact verified PID when headless console processes (`node.exe`, `python.exe`) ignore `WM_CLOSE`. Never run image-name kills (`taskkill /IM node.exe /F`), which would kill active editors, agents, and persistent services.
4. **Native Windows cleanups to pair with `scripts/sweep.py`:**
   - Package caches: `npm cache clean --force`, `pnpm store prune`, `uv cache clean`, `pip cache purge`, `go clean -cache -modcache`, `bun pm cache rm`, `dotnet nuget locals temp --clear`.
   - OS-managed component store (manual, elevated only when needed): `DISM /Online /Cleanup-Image /StartComponentCleanup` and Windows Storage Sense (`ms-settings:storagesense`).
   - WSL2 `ext4.vhdx` compaction (manual, only when WSL is idle): `wsl --shutdown` followed by `Optimize-VHD` or `diskpart compact vdisk`.
5. **Read-only files (`FILE_ATTRIBUTE_READONLY`).** Git packfiles and build outputs on Windows often carry the read-only bit; clear `stat.S_IWRITE` only inside explicitly validated deletion targets.
