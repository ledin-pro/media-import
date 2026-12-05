# 04: PR and release readiness

**What to build:** Deliver a reviewable integration PR with cross-platform CI and an accurate scope of Windows support.

**Blocked by:** 02: ASR calibration and skill installation; 03: Windows qualification and benchmark evidence.

**Status:** ready-for-agent

- [ ] Review the integrated changes against the spec and repository standards, then fix actionable findings.
- [ ] Open the PR and verify Windows and macOS CI; record blockers if any.
- [ ] Document qualified routes and limits. Do not publish a PyPI release without separate approval.

## Comments

### Review-fix pass (commit `edbb9f4`, on base `54fc4dd`)

Actionable findings from the standards/spec review were fixed; the PR/CI and
clean-install steps remain with the coordinator.

- **Skill bundle safety.** `install_skill` now rejects symlinks and Windows
  reparse points on the bundle root, its files, the destination, and destination
  parents, and replaces changed files through `paths.atomic_write` (the existing
  retrying atomic writer) instead of `shutil.copyfile`. Bundle links are checked
  against the exact distributed inventory, so a link to a stray file beside the
  bundle fails; anchor-only, external, `mailto:`, and `file#anchor` links are
  handled explicitly.
- **Russian routing.** `_resolve_russian_route` keeps a valid saved Russian
  non-GigaAM profile when GigaAM is unavailable (previously it was dropped and
  replaced by Whisper auto). A required-GPU profile still fails closed, and a
  saved GigaAM profile falls back cleanly when GigaAM disappears.
- **Resume.** `_auto_route_matches` now includes `resolved_docling_device`, so a
  profile that moves a provider between CPU and GPU invalidates resume.
- **First-run inventory.** `asr-profile status/check` reports CPU name/logical
  cores, available memory (Win32 `GlobalMemoryStatusEx`, macOS `vm_stat`, Linux
  `sysconf`), installed engine packages, and `device_baseline`, which stays `cpu`
  on Windows even when `asr_capability` shows a usable GPU. All probes are local,
  bounded, and never import torch.
- **Benchmark gate.** Gating counts warm steady-state runs, so cold + two warm no
  longer satisfies the three-warm-run requirement; summaries expose
  `warm_run_count` and warn when `--cold-model-cache` leaves too few warm runs.
  The duplicated timeout runner is documented as a deliberate standalone
  trade-off (different capture behaviour), not merged.
- **CI.** `harness-windows` runs each script with `--help` instead of the fragile
  `exec_module` sequence; the sdist -> wheel rebuild test proves the bundle
  survives the sdist; `torch`-absence assertions are order-independent.

Verification here (macOS, CPython 3.12.13, CI test dependency set):
`321 passed`; `scripts/test_benchmark_asr.py` 43 passed (cold+2-warm and
cold+3-warm gate cases added); `scripts/test_qualify_windows.py` 41 passed;
`ruff 0.11.13` and `mypy 1.15.0` clean; all four harness scripts `--help` OK;
`git diff --check 8e7b983...HEAD` clean. The integration tip (`54fc4dd`) is the
base, so there was nothing to merge. No host access, push, or publication.
