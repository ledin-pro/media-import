# Native Windows Vulkan ASR experiment

Use one pinned Windows x64 `whisper.cpp` build on `mxl-win`, identical weights, decode settings and public audio. Prefer isolated CMake/Vulkan SDK and existing MSVC; no driver, global PATH or power changes, no private recording. Ask before any system installation.

1. Verify loader/device capabilities and record build versions/hashes. Use one public clip to prove actual inference operations on physical Radeon with profiling; same executable with `--no-gpu` must return valid output without Vulkan operations. Enumeration alone does not count.
2. Turn profiling off. Run three warm repetitions per device on the same public FLEURS subset, alternating order and avoiding concurrent heavy jobs. Check timed output and WER with the same normalization, report medians, ranges and failed runs.
3. Recommend full-import qualification only if Vulkan reduces median wall time by at least 20% and raises WER by no more than 2 percentage points. Report exact blockers if setup or genuine offload fails. No integration, GPU default, profile change, or release in this experiment.
