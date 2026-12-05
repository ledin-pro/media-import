# 03: Windows qualification and benchmark evidence

**What to build:** Make the native Windows qualification and benchmark reproducible and distinguish passed routes from dependency blockers and experiments.

**Blocked by:** 01: Native Windows import.

**Status:** resolved

- [x] Reconcile the existing measurements and qualification evidence with the integration candidate; record build differences.
- [x] Verify reproducible commands, validation gates, redacted results, and blocked-route reporting.
- [x] Do not recopy the private recording. Vulkan and full OCR/Office parity are not release gates.

## Answer

The benchmark and qualification harness plus its public-fixture results land on this branch under
`scripts/`. They are stdlib-only, model-free tools with self-contained synthetic test suites; the
committed `scripts/results/mxl-win-2026-12-04/` files are the reference host's redacted outputs for
public FLEURS and synthetic fixtures.

### What landed

- `scripts/benchmark_asr.py` and `scripts/qualify_windows.py` with `scripts/test_benchmark_asr.py`
  (40 checks) and `scripts/test_qualify_windows.py` (41 checks). Both pass here; the qualification
  suite takes one documented skip when PyMuPDF is absent.
- Reproducible public evidence: `scripts/MXL-WIN.md` pins the FLEURS revision and digests, the
  external whisper.cpp/Const-me/ggml-small artifacts with SHA-256s, and copy-paste commands for the
  self-tests, a smoke run, three warm repeats, and the synthetic route qualification. Public
  numeric results are cross-checked against the committed JSON (D3D11 re-derivation: 136.27 s ->
  97.82 s, -28.2% wall, WER 8.55% -> 15.81%, +7.26 pp on the 17 shared clips).
- Build/provenance record: the page now separates (a) public FLEURS + external-engine runs,
  (b) the pre-hardening port-snapshot wheel (`7ca7a69`) used for the timed and native route runs,
  and (c) the integration candidate on this branch. It states plainly that the current wheel was not
  re-measured on the reference host, so the wall times are not attributed to it. Where the initial
  fixture summary and the later targeted reruns differ, the targeted rerun governs that route.
- Route status is explicit: passed routes vs dependency blockers (image OCR, legacy Office) vs the
  external D3D11 experiment vs unqualified routes. CPU stays the Windows default.

### Privacy

- No private-recording-derived numbers are committed. The former "Full recording" table (input
  duration/bytes, per-run wall times) and the 90 s private-sample timing were removed from
  `scripts/MXL-WIN.md`; the page now points to local qualification artifacts and states the private
  source and outputs were removed. The two private numeric JSONs are intentionally absent (see the
  commit note) and are retained only in the originals' untracked location outside this PR.
- No internal host access details (SSH/RDP/VPN) or private absolute paths are in the committed
  files; the host is described only by public hardware/OS facts.

### CI and verification

- `.github/workflows/test.yml` gains a `harness` job (Linux + macOS, Python 3.11/3.12) that runs both
  self-test suites and compiles/help-checks all four `scripts/*.py`, and a `harness-windows` job that
  imports both tools and prints `--help` on native Windows. Full timed runs stay manual because they
  need the reference host's hardware, models, and FFmpeg; that is documented rather than gated.

### Commands run here (macOS, this worktree)

- `python scripts/test_benchmark_asr.py` -> 40 passed, 0 failed.
- `python scripts/test_qualify_windows.py` -> 41 passed, 0 failed (1 documented skip: no PyMuPDF).
- `python -m py_compile scripts/*.py` and `--help` on both tools -> OK.
- `git diff` reviewed for private/host leakage -> none.

This ticket did not re-run the native Windows host and does not claim new Windows measurements; it
makes the existing evidence reproducible and removes the private derivatives from the public copy.
Vulkan and full OCR/Office parity remain out of scope.
