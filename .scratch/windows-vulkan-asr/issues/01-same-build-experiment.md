# 01: Compare native whisper.cpp Vulkan against CPU

**Status:** resolved

**Blocked by:** None.

## Evidence to date

On `mxl-win`, Vulkan loader 1.3.301 identifies physical AMD Radeon integrated graphics (device API 1.3.260, driver 31.0.21925.1001). The adapter exposes `storageBuffer16BitAccess`. Built the pinned `96ec4d9` sources in Release with CMake 3.31.12, MSVC 19.44, Khronos headers 1.4.363 and Shaderc `337b018`, without altering the installed Vulkan loader or driver. `whisper-cli.exe` SHA-256 `2308154ce0215cc3fa8f44fb0e126aa3cbcde5730d2f49463482f4016f67bbac`.

The 7.08 s public FLEURS smoke selected physical Radeon via Vulkan0, logged 170 timed inference operations and produced valid timed output. Same executable with `--no-gpu`: CPU buffers, no Vulkan operations, valid output. Separate uninstrumented smoke medians were 8.269 s CPU and 5.690 s Vulkan, WER 7.692% each. The one-clip timing is diagnostic only.

## Answer

The full public set passed 3/3 warm repetitions on both devices, with separate profiling and a clean CPU negative control. CPU median 162.023 s (150.776–164.763), Vulkan median 132.086 s (128.512–147.948), a 18.477% reduction. WER 7.744% CPU and 7.071% Vulkan, a −0.673 percentage-point change. Timing missed the predeclared 20% threshold; do not proceed to full-import qualification or integration on this result. Raw public evidence: `scripts/results/mxl-win-2026-12-05/vulkan-vs-cpu.json`. No private audio or driver changes.
