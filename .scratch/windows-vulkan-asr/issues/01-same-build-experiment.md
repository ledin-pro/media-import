# 01: Compare native whisper.cpp Vulkan against CPU

**Status:** claimed

**Blocked by:** None.

## Evidence to date

On `mxl-win`, Vulkan loader 1.3.301 identifies physical AMD Radeon integrated graphics (device API 1.3.260, driver 31.0.21925.1001). The adapter exposes `storageBuffer16BitAccess`. Built the pinned `96ec4d9` sources in Release with CMake 3.31.12, MSVC 19.44, Khronos headers 1.4.363 and Shaderc `337b018`, without altering the installed Vulkan loader or driver. `whisper-cli.exe` SHA-256 `2308154ce0215cc3fa8f44fb0e126aa3cbcde5730d2f49463482f4016f67bbac`.

The 7.08 s public FLEURS smoke selected physical Radeon via Vulkan0, logged 170 timed inference operations and produced valid timed output. Same executable with `--no-gpu`: CPU buffers, no Vulkan operations, valid output. Separate uninstrumented smoke medians were 8.269 s CPU and 5.690 s Vulkan, WER 7.692% each. This is diagnostic only; the 20-utterance comparison is the gate.
