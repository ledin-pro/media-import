# Windows Vulkan ASR experiment harness

**Status:** resolved

Implement the approved experiment harness from `spec.md` without host access,
installation, or a real GPU run. One pinned `whisper.cpp` executable, matching
model/decode params, operation-level offload proof, a CPU negative control, and
three alternating warm repetitions per device with WER/timestamp/hash checks and
no overclaims.

## Answer

Landed two stdlib-only, model-free tools on `ticket/windows-vulkan-asr`:

- `scripts/compare_vulkan_asr.py` — comparison harness.
- `scripts/test_compare_vulkan_asr.py` — synthetic suite (74 checks) driving a
  fake engine that emits the exact pinned whisper.cpp v1.9.6 log formats.

### Evidence design (validated against pinned source)

Parsing was checked against commit `96ec4d9823e9d0211944172da35f9f29134af990`:

- `ggml/src/ggml-vulkan/ggml-vulkan.cpp` `vk_perf_logger::print_timings`
  (L17011-L17050): `Vulkan Timings:`, `name: N x avg us = total us
  (G GFLOPS/s)`, `Total time: ... us.` Emission is driven by
  `GGML_VK_PERF_LOGGER` (L5548) and `GGML_VK_PERF_LOGGER_FREQUENCY` (L5557).
- `src/whisper.cpp`: `use gpu    = N` (L3828),
  `using VulkanN backend` (L1308), `%12s total size` with
  `VulkanN`/`CPU` buffer names (L1872).
- The `ggml_vulkan: N = <device> (<driver>) | ...` line is `GGML_LOG_DEBUG`
  (L5455), so it can be absent in a release build. The harness fails the
  adapter mapping closed rather than assuming it.

A profiling phase (perf logger on, separate from timing) requires: `use gpu = 1`,
`using VulkanN backend`, a `VulkanN` model buffer, the selected device mapped to
the expected AMD adapter (whitespace/case tolerant, fail-closed if unmapped), and
a nonzero `MUL_MAT` inference op from a `Vulkan Timings:` block. The same
executable with `--no-gpu` under the same profiling env must show `use gpu = 0`,
`CPU` buffers, no Vulkan selection, and no Vulkan ops.

Timed runs remove the profiling env, alternate order for three warm repetitions
per device, confirm the route from INFO-level facts only, and fail if any
`Vulkan Timings:` output leaks into a timed run. Gates: median wall-time
reduction >= 20%, WER degradation <= 2 pp, all repetitions valid, offload and
CPU control proven. The claim is operation-level offload, not "100% GPU".

### Commands run here (macOS, this worktree, fake engine only)

- `python scripts/test_compare_vulkan_asr.py` -> 74 passed, 0 failed.
- `python scripts/test_benchmark_asr.py` -> 43 passed, 0 failed.
- `python scripts/test_qualify_windows.py` -> 41 passed, 0 failed.
- `python -m py_compile scripts/*.py` and `--help` -> OK.

### Not done / explicit blockers

- No Windows host access, no build, no real model or GPU run. A real result needs
  the reference host's pinned build, Vulkan SDK, model, and the public FLEURS
  clips; the harness exits 3 on missing inputs/hash mismatches and 2 on failed
  offload or gates, so it cannot silently pass.
