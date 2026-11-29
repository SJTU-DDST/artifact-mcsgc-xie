# Agent Operation Log

## 2026-11-29 WeaveGC migration recovery prototype

- Matched the quiet throughput configuration to baseline-paper-preparation/weavegc.json.
  Created paired local worktrees on branch proto/weavegc-recovery-20261129.
  Host linux-cs-weavegc-recovery-20261129 starts at dec1964f and uses the
  recorded kernel config. Firmware openssd-weavegc-recovery-20261129 starts at 52831c15.
- Added opt-in tagged migration, guarded prefree release, and mount-time replay
  after native fsync recovery. Device metadata lives in board DRAM.
- Built the F2FS module for 6.1.54-csgcmt-csgcmt with the archived export table.
  Checked 524 symbol CRCs against the installed F2FS module and the new NVMe
  call against the installed NVMe core. Rebuilt and linked four AArch64 ELFs
  locally from the archived paper sources plus the firmware edits, using the
  Vitis 2023.1 toolchain, BSPs, and linker scripts read from ddst-31.
- Verified byte-identical wire headers, all 512 batch lengths, capacity and
  epoch transitions, fragment validation and replay ordering in native and
  ASan/UBSan builds. Saved the five binaries with a validated SHA256SUMS in
  /home/xin/work-xie/weavegc-recovery-build-20261129. Testing was offline.
