# macOS Reference

Platform-specific diagnostics, traps, and verification checks for macOS (Apple Silicon and Intel).

## Baseline Commands
- **Disk & APFS container:** `df -h / /System/Volumes/Data /System/Volumes/VM` and `diskutil apfs list`
- **Local APFS snapshots:** `tmutil listlocalsnapshots /` (if snapshots pin purged space, list them before running `tmutil thinlocalsnapshots / <bytes> 4`)
- **Memory & swap:** `sysctl hw.memsize vm.swapusage`, `vm_stat`, `memory_pressure | tail -n 5`
- **Process buckets:** `ps -axo pid,etime,rss,args`
- **Booted iOS Simulators:** `xcrun simctl list devices booted` and `xcrun simctl runtime list`

## Known macOS Traps
1. **Always pass `-x` to `du` and skip `~/Library/CloudStorage`.**
   - `/Users/<user>/Library/Developer/CoreDevice/DeviceFS` mounts attached iOS devices inside `~/Library`; `du` without `-x` can stall traversing device mounts.
   - `~/Library/CloudStorage/*` (Google Drive, iCloud, Dropbox FileProvider) lives on `disk3s5`, so even `du -x` triggers slow FileProvider stats. Scan peer directories individually instead of walking `CloudStorage`.
2. **`/tmp` is a symlink to `/private/tmp`.** Measure `/private/tmp`, not `/tmp` (`du -xsh /tmp` reports `0B`).
3. **Swap lives on `/System/Volumes/VM`**, which shares the APFS container ceiling with `/System/Volumes/Data`. High simulator or VM concurrency (e.g., 5–7 booted iOS simulators on 36 GiB RAM) can allocate 20–32 GiB of swap and make Data appear nearly full.
4. **Active Aerial Wallpapers (`~/Library/Application Support/com.apple.wallpaper/aerials/videos`).**
   - Check `lsof -n` for `Wallpaper` before deleting `.mov` files; preserve the currently open `.mov` and delete only inactive cached videos.
   - Remind the user to disable **Shuffle Aerials** in System Settings → Wallpaper if they want to prevent macOS from re-downloading them.
5. **Read-only Xcode / evidence files.** Old Xcode artifacts may carry `uchg` flags or read-only mode bits (`0444`/`0555`). Clear `nouchg` and `u+rwX` only inside an explicitly authorized, verified target path.
6. **Reboot-reclaimed directories.** `/private/var/folders` (Darwin user caches) and residual `/System/Volumes/VM` swapfiles clear cleanly on reboot after active builds/QA jobs finish.
