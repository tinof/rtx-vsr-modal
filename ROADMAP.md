# rtx-vsr-modal Roadmap

This is the single source of truth for open `rtx-vsr-modal` work. Closed steps, measurements and
long evidence are in [`docs/ROADMAP_LOG.md`](docs/ROADMAP_LOG.md); measured performance history is
in [`docs/PERF-HISTORY.md`](docs/PERF-HISTORY.md).

> **North star:** NVIDIA RTX Video Super Resolution as an authenticated Modal job queue that turns
> 1080p sources into correct 4K (SDR or HDR10) at the encoder's speed limit; success is the
> docs/VERIFICATION.md protocol passing on the hosts Modal gives us.

Status meanings: **Open** has not shipped; **Partial** has useful pieces in place but does not meet
the gate; **Core complete** meets the gate but keeps named follow-up work; **Deferred** is
intentionally not scheduled. Items with no step left move to the log.

**Step format.** Every open step is one line that `/ship:roadmap-next` reads:
`- [<ID>][tags] <step>. Gate: <evidence>.` with an optional `Needs: <ID>[, <ID>]` for a prerequisite
(`Needs: <ID> (code)` also accepts a step that has landed with its gate pending). IDs are
`<item>.<n>` (for example `E1.2`), assigned once and never reused or renumbered. A new step takes 1 +
the highest number ever used for that item in `ROADMAP.md`, `docs/ROADMAP_LOG.md` and
`Roadmap-Step:` commit trailers. A step without a gate, or with `Gate: TODO(owner)`, waits for the
owner. Steps are shaped for `/ship:roadmap-batch` ("Batch-ready steps" in the format reference): each
names the files it changes, its gate runs unattended, and evidence only the owner can give is its
own `owner` step. GPU evidence costs Modal credit, so it is always an `[owner][modal]` step.

| Tag | Meaning |
|---|---|
| `desk` | Code or doc work; needs nothing |
| `owner` | Needs the owner: a decision, material or a test only they can run |
| `batch` | Routed to an unattended `/ship:roadmap-batch` run; set by `/ship:roadmap-init` or `/ship:roadmap-assess` with the owner's yes |
| `reassess` | A stop point: its outcome decides what follows, so the next run re-plans |
| `modal` | Deploys a bench app or runs a GPU job on Modal (probe `modal-auth`; spends credit) |

**How to update.** Format: `~/.claude/skills/ship/reference/roadmap-format.md`. This file holds open
work only; closed steps, Done notes and measurements go to the log.
- When a step ships, `/ship:land` removes its line, rewrites the item's Status to its current state (at
  most three lines), and adds the step's full text with the gate evidence to the log under
  `## <date>: <ID> <title> (PR #<n>)`.
- A step whose gate needs evidence that does not exist yet stays, with `Landed: PR #<n>; gate
  pending.` appended.
- An item with no steps left moves to the log.

**Which command.** All of them read the same ready queue (`roadmap-ready.sh`).

| Command | Does | Use it when |
|---|---|---|
| `/ship:roadmap-status` | Shows goals, lanes, what shipped and what waits for the owner; builds nothing | Any time, to see where the project stands and which command is next |
| `/ship:roadmap-next` | Builds one startable step, the first of the Focus and the queue, and ships it | The default. Always for a hard step or one that needs a decision on the way |
| `/ship:roadmap-batch` | Builds the startable `[batch]` steps unattended | The status page lists steps under "Batch now" |
| `/ship:roadmap-steer` | The weekly session with the owner: outcomes, decisions taken, open questions, Focus, batch routing | Once a week, or when the direction changes |

### Waiting for the owner

Steps that need a decision, material or a test only the owner can provide. Other steps of the
same item stay startable. `/ship:roadmap-next` reads this list; remove an entry when it is settled.

- **F2.1: driver pin policy for a mixed fleet.** Options: keep `DRIVER_VERSION` 580.95.05 and warn
  only for drivers not yet verified; move the pin to a newer driver after the verification protocol
  on both 610 and 620 hosts.
- **E2.1: pytest as a dev dependency.** A CPU test suite needs it; adding a dependency is the
  owner's call.
- **F1.1, F1.2, F3.1: paid GPU measurement runs.** Each needs a bench deploy and Modal credit.
- **F6.1: MaxFALL crop and MaxCLL percentile policy.** Whether MaxFALL should exclude letterbox
  bars and whether MaxCLL should use or log the 99.99th percentile alongside raw max.
- **F7.1: acceptance gate not stated.** Whether to support truly interlaced 50i/60i sources.
- **F8.1: where the `mkvdovi` Dolby Vision handoff runs.** Options: local post-step in
  `modal_client.py` (`--dovi`, keeps the Modal image small); or inside the Modal GPU worker after
  `_mux_matroska` (400+ fps CUDA analysis, no local NVIDIA GPU needed).
- **E1.2: two contract lines that describe the lint.** `.claude/workflow.md` Testing rules ("`gate`
  checks syntax and undefined names only") and Notes ("ruff F,E9 and the lock check") miss
  `PLR0915`, which CI runs since E1.1. Options: add both lines to E1.2's text; leave them.
  Recommended: add them to E1.2, because E1.2 already edits that file's `gate`.

## Priorities

Order (2026-11-26, owner): hygiene first. A clean log and an unattended test gate come first, then
the refactors those tests protect, then measurements and product work, then deferred refinements.

1. **Clean logs on a mixed driver fleet** (F2). Outcome: a worker log on any current Modal host
   shows no warning unless something is really wrong, so step 8 of the verification protocol can
   pass. Gate: F2.3.
2. **A CPU test gate** (E2). Outcome: the pure helpers that shape every HDR file and every request
   are checked on each PR without a GPU. Gate: E2.3.
3. **Code size** (E1). Outcome: no Python file over 800 lines and no function over 50 statements
   without a tracked step, and CLAUDE.md fits its budget. Gate: `size-check.sh --all` clean and the
   E1 evidence steps passed.
4. **Measurements the docs say are missing** (F1). Outcome: the strength advice and the HDR cost on
   current drivers rest on measured figures. Gate: F1.1 and F1.2 in docs/PERF-HISTORY.md.
5. **STREAMING quality modes** (F3). Outcome: modes 21 and 23 are either usable with documented
   behaviour or rejected for a recorded reason. Gate: F3.2, and F3.4 when they are accepted.
6. **Faster segmented HDR** (F4). Outcome: long HDR jobs run at close to SDR speed. Gate: F4.2.
7. **Two jobs per container** (F5). Outcome: concurrency above 1 is safe to turn on. Gate: F5.2.
8. **Deferred refinements** (F6, F7). Outcome: each has a decision. Gate: F6.1 and F7.1 decided.
9. **Dolby Vision Profile 8.1 handoff** (F8). Outcome: a TrueHDR MKV job can finish as a lossless
   Dolby Vision Profile 8.1 CM v4.0 MKV via `hdr-analyze` (`mkvdovi --peak-estimator percentile`)
   without a second re-encode. Gate: F8.3.
10. **TV-series client workflow** (F9). Outcome: `modal_client.py` previews 60 s A/B clips, checks
    whether a 1080p file carries real HD detail, and runs a full season in parallel on Modal. Gate:
    F9.1, F9.2 and F9.3.

## Features and measurements

### F1: Measurements the docs say are missing

- **Status:** Open; strength figures are still-frame only, and the HDR cost on 620.70.06 hosts is
  not known.
- Strength: README.md "Effect strength" and docs/HDR-AND-CONTAINERS.md "Matroska output" say noise and flicker at reduced
  strength were not measured. Measuring `strength < 1.0` on `HIGHBITRATE_ULTRA` also tests a
  grain-preserving preset (closer to CB1 NScale's look) for clean modern 1080p streams. HDR:
  docs/HDR-AND-CONTAINERS.md "HDR10 output" (cost bullet) says no SDR run of the same inputs was made on a 620 host.
- [F1.1][owner][modal] Measure detail, flat-region noise and temporal flicker (static-patch
  frame difference, `scripts/preprocess_sweep.py`) at strength 1.0, 0.5 and 0.0 for
  `HIGHBITRATE_ULTRA` and for the `DEBLUR_ULTRA` preprocess on the reference clip; record the
  figures in docs/PERF-HISTORY.md and the advice in README.md "Effect strength". Gate: the figures
  per strength in docs/PERF-HISTORY.md.
- [F1.2][owner][modal] Run the same short (<30 s) and segmented (>=30 s) clips as SDR and as HDR in
  one warm bench container, log the host driver, and record the HDR cost per path in
  docs/PERF-HISTORY.md; replace the "not known" sentence in docs/HDR-AND-CONTAINERS.md "HDR10 output". Gate: SDR and HDR
  fps for both paths from one container in docs/PERF-HISTORY.md.

### F2: Host driver pin for a mixed fleet

- **Status:** Open; the image pins `DRIVER_VERSION` 580.95.05 while the 2026-11-25 hosts ran
  610.57.04 and 620.70.06, so every log carries the mismatch WARNING.
- `modal_app.py:143` (`DRIVER_VERSION`), `modal_app.py:253` (`_warn_on_driver_mismatch`). VSR and
  TrueHDR loaded on both drivers (CLAUDE.md hard constraint 1).
- [F2.1][owner] Decide the policy: keep the 580 pin and warn only for drivers not yet verified, or
  move the pin after the verification protocol on both drivers. Gate: the decision recorded in this
  item.
- [F2.2][desk] Implement the F2.1 choice in `modal_app.py` (`DRIVER_VERSION`,
  `_warn_on_driver_mismatch`) and update README.md "Three pins that are easy to break". Gate:
  `gate`. Needs: F2.1.
- [F2.3][owner][modal] Verification protocol steps 3-8 on a bench deploy, on a 610 and on a 620
  host: NGX loads, and the log warns only where the F2.1 policy says. Gate: the protocol passes on
  both drivers. Needs: F2.2.

### F3: STREAMING_MEDIUM and STREAMING_ULTRA quality modes

- **Status:** Open; nvidia-vfx 0.2.0.0 adds modes 21 and 23, which the service rejects until they
  are probed and decided (docs/HDR-AND-CONTAINERS.md "Quality modes and preprocess").
- `UPSCALE_QUALITIES` at `rtx_vsr/config.py:119`, validated by `_normalize_quality` at
  `rtx_vsr/config.py:203`.
- [F3.1][owner][modal] Probe modes 21 and 23 on RTX-PRO-6000: whether they change resolution, and
  detail, noise and flicker against `HIGHBITRATE_ULTRA` on the reference clip
  (`scripts/compare_frames.py`, `scripts/preprocess_sweep.py`); record in docs/PERF-HISTORY.md.
  Gate: the probe results in docs/PERF-HISTORY.md.
- [F3.2][owner] Decide whether modes 21 and 23 are accepted, and in which role (`quality` or
  `preprocess`). Gate: the decision recorded in this item. Needs: F3.1.
- [F3.3][desk][batch] Add the accepted modes to `UPSCALE_QUALITIES` (or `SAME_RES_QUALITIES`) in
  `modal_app.py` and to README.md "Choosing a quality mode". Gate: `gate`, and
  `.venv/bin/python -c "import modal_app"` with `_normalize_quality` accepting the new names in the
  decided role and rejecting them in the other. Needs: F3.2.
- [F3.4][desk] Update docs/HDR-AND-CONTAINERS.md "Quality modes and preprocess" to the F3.2 decision. Gate: CLAUDE.md names the modes and
  their role. Needs: F3.3.

### F4: Segmented HDR encode speed (the `sz` stream scheme)

- **Status:** Open; the segmented HDR encode phase runs 14-18% slower than SDR because every
  thread's device-wide sync waits on all threads' extra work (docs/HDR-AND-CONTAINERS.md "HDR10 output" (cost bullet)).
- The `sz` scheme in `scripts/probe_parallel_encode.py` orders the encoder's input copy with events
  instead of a host sync and stayed byte-identical there (docs/VIDEO-PIPELINE.md "Traps in the video path"). In
  production the sync is still mandatory.
- [F4.1][desk] Replace the device-wide `torch.cuda.synchronize()` in `_upscale_video_segmented`
  (`modal_app.py`) with the `sz` event ordering, treating nvvfx `run()` as legacy-stream work.
  Gate: `gate`.
- [F4.2][owner][modal] Four warm runs byte-identical, exact P010 checksums equal across threads,
  verification protocol steps 4-10 (seams included), and segmented HDR encode fps against the
  pre-change deploy in the same window. Gate: those results in docs/PERF-HISTORY.md. Needs: F4.1.

### F5: Input concurrency per container

- **Status:** Open; `MODAL_WORKER_CONCURRENCY` above 1 is unsafe because the job input and final
  output still live on the Volume mount, where a `reload()` destroys in-flight jobs (docs/VIDEO-PIPELINE.md
  "Input concurrency blockers").
- [F5.1][desk] Move each job's input and final output into its local `scratch_dir` in
  `UpscaleWorker.run()` and the `_upscale_*` methods (`modal_app.py`), and copy only the finished
  output to the Volume before `commit()`. Gate: `gate`.
- [F5.2][owner][modal] Bench deploy with `MODAL_WORKER_CONCURRENCY=2` and
  `MODAL_WORKER_MAX_CONTAINERS=1`: two overlapping jobs both finish with outputs byte-identical to
  serial runs in the same container, and a default (`concurrency=1`) job is byte-identical to the
  pre-change deploy. Gate: those results in docs/PERF-HISTORY.md. Needs: F5.1.

### F6: Letterbox-aware MaxFALL and robust MaxCLL

- **Status:** Deferred; letterbox bars count in the frame average, so MaxFALL reads about 1.33x low
  on 2.39:1 sources (docs/HDR-AND-CONTAINERS.md "HDR10 output"). Both `libreelec-CB1` (L5 active area) and `hdr-analyze`
  (7-probe crop) exclude letterbox bars before metering, and `hdr-analyze` measured raw pixel max
  over-reading TrueHDR overshoot pixels (2971-3347 PQ vs ~2771 / ~500 nits at p99.99).
- [F6.1][owner] Decide whether MaxFALL excludes letterbox bars and whether MaxCLL uses or logs the
  99.99th percentile alongside raw max. Gate: the decision recorded in this item.

### F7: Truly interlaced sources

- **Status:** Deferred; interlace-flagged PsF input is woven correctly, but truly interlaced
  50i/60i content would need a deinterlacer (bwdif) ahead of VSR (docs/VIDEO-PIPELINE.md "Traps in the video path").
- [F7.1][owner] Decide whether to support truly interlaced 50i/60i sources. Gate: TODO(owner).

### F8: Dolby Vision Profile 8.1 handoff (`hdr-analyze`)

- **Status:** Open (2026-12-14 research); `rtx-vsr-modal` writes static HDR10 SEI only. Chaining
  `hdr-analyze` (`mkvdovi --peak-estimator percentile`, CM v4.0 `--look auto`) adds per-scene
  Dolby Vision Profile 8.1 metadata bit-identically with no second re-encode, unlocking native
  Dolby Vision tone mapping on OLED TVs (e.g. LG C9).
- [F8.1][owner] Decide where `mkvdovi` runs: a local post-step in `modal_client.py` (`--dovi`,
  keeps the Modal image small) or inside the Modal GPU worker after `_mux_matroska` (400+ fps CUDA
  analysis, no local NVIDIA GPU needed; pairs with `hdr-analyze` E19.5). Gate: the decision
  recorded in this item.
- [F8.2][desk] Implement the F8.1 choice in `modal_client.py` (or `modal_app.py`) passing
  `--peak-estimator percentile` for TrueHDR MKV outputs and refusing non-HDR/non-MKV combinations
  with a clear error, and document it in `README.md`. Gate: `gate` and unit tests covering the
  command invocation and rejection paths. Needs: F8.1, E2.2.
- [F8.3][owner][modal] Round-trip on a 1080p SDR clip (`--truehdr --container mkv` + DV handoff):
  verify bit-identical HEVC base layer, valid Profile 8.1 CM v4.0 RPU and playback on the LG OLED
  C9. Gate: verification output recorded in `docs/ROADMAP_LOG.md`. Needs: F8.2.

### F9: Season batching, clip preview and source pre-flight

- **Status:** Open (2026-12-14 research); `modal_client.py` currently submits one file at a time
  and blocks until download, with no built-in clip preview or source detail check.
- [F9.1][desk][batch] Add `--clip START+DURATION` to `modal_client.py` (local `ffmpeg -c copy`
  slice before upload for ~20 s A/B tuning of `truehdr` peak and `strength` on the TV) and document
  it in `README.md`. Gate: `gate` and unit tests covering argument parsing and ffmpeg slice args.
  Needs: E2.2.
- [F9.2][desk][batch] Add multi-input / directory batch mode with `--max-parallel` to
  `modal_client.py`, submitting jobs in parallel via `/upscale` and downloading outputs as each
  finishes. Gate: `gate` and unit tests against mocked HTTP responses covering parallel submit,
  polling and partial failure reporting. Needs: E2.2.
- [F9.3][desk][batch] Add `--check-source` pre-flight to `modal_client.py` running the 540p
  downscale/upscale detail check (docs/HDR-AND-CONTAINERS.md "Quality modes and preprocess") and warning when a 1080p file carries little
  real HD detail or is interlaced. Gate: `gate` and unit tests on synthetic sharp vs. pre-upscaled
  frames. Needs: E2.2.

## Engineering backlog

### E1: Code size

- **Status:** Open; CI lints functions over 50 statements (E1.1), client `run` is split
  (E1.12), and `modal_app.py` is split into `rtx_vsr/` (E1.3, log). `scripts/probe_parallel_encode.py`
  (914 lines), 12 marked functions, `CLAUDE.md` (51,486 bytes), and GPU bench verification remain open.
- CI selects Ruff `PLR0915` since E1.1; `gate` does not until E1.2. Ruff's CLI `--select` overrides
  any `pyproject.toml` selection, so the command itself must change. A `modal_app.py` split is not a pure
  move: new modules need `add_local_python_source` in both images, and `scripts/probe_truehdr.py`
  reads `modal_app.py`'s sources through `inspect`. AGENTS.md is a symlink to CLAUDE.md.
- [E1.2][desk] Follow the lint in the agent files: `gate` in `.claude/workflow.md` to
  `uvx ruff check --select F,E9,PLR0915 . && uv lock --check`, its `python` size bullet to `function 50 by ruff PLR0915`, and CLAUDE.md
  "Verification protocol" step 1 to `uvx ruff check --select F,E9,PLR0915 .`. Gate: the new `gate` green and
  `size-check.sh --all` reads the section. Needs: E1.1.
- [E1.4][desk] Split `scripts/probe_parallel_encode.py` (914 lines, limit 800) into two probes that
  each stay standalone (own image, no shared local module). Gate: `gate`, and each new file's
  `--help` or case list covers every case of the old one. Needs: E1.1.
- [E1.5][desk] Split `_run_case` in `scripts/probe_parallel_encode.py` (537 statements) by case.
  Gate: `gate` with its marker removed. Needs: E1.4.
- [E1.6][desk] Split `case` in `scripts/probe_truehdr.py` (371 statements) by case. Gate: `gate`
  with its marker removed. Needs: E1.1.
- [E1.7][desk] Split `_upscale_video_segmented` (180 statements) and its nested `worker` (102) by
  phase, in the module E1.3 gives it. Gate: `gate` with both markers removed. Needs: E1.3.
- [E1.8][desk] Split `_upscale_video_gpu` (169 statements) by phase, in the module E1.3 gives it.
  Gate: `gate` with its marker removed. Needs: E1.3.
- [E1.9][desk] Split `case` in `scripts/probe_stages.py` (156 statements) by case. Gate:
  `gate` with its marker removed. Needs: E1.1.
- [E1.10][desk] Split `_upscale_video` (132 statements) by phase, in the module E1.3 gives it.
  Gate: `gate` with its marker removed. Needs: E1.3.
- [E1.11][desk] Split `encode_once` in `scripts/probe_p010_encode.py` (99 statements) by
  phase. Gate: `gate` with its marker removed. Needs: E1.1.
- [E1.13][desk] Split `api` (65 statements) in the module E1.3 gives it, one function per route.
  Gate: `gate` with its marker removed. Needs: E1.3.
- [E1.14][desk] Split `encode` in `scripts/probe_encoder_quality.py` (62 statements) by
  phase. Gate: `gate` with its marker removed. Needs: E1.1.
- [E1.15][desk] Split the two shortest: `probe` in `scripts/probe_nvdec.py` (60 statements)
  and `parse_hdr_settings` (57) in the module E1.3 gives it. Gate: `gate` with both markers
  removed, and a `.venv/bin/python` check that `parse_hdr_settings` returns equal settings and
  raises equal errors on `origin/main` and on the branch for the default, the README.md examples and
  an invalid string. Needs: E1.3.
- [E1.16][desk] Trim CLAUDE.md (51486 bytes, budget 24000): move detail to its topic doc or the
  log. Gate: `size-check.sh --all` shows CLAUDE.md within 24,000 bytes, and every hard constraint
  and the verification protocol are still in CLAUDE.md or behind a link from it.
- [E1.17][owner][modal] Verification protocol steps 3-11 on a bench deploy of the E1.3 split,
  against a bench deploy of the commit before it on the same host driver: byte-identical outputs.
  Gate: the protocol passes and the sizes match. Needs: E1.3.
- [E1.18][owner][modal] Verification protocol steps 3-11 on a bench deploy after the function
  splits, through `modal_client.py` for the image and video round-trips, against a bench deploy of
  the E1.3 commit on the same host driver: byte-identical outputs. Gate: the protocol passes and the
  sizes match. Needs: E1.7, E1.8, E1.10, E1.12, E1.13, E1.15.
- [E1.19][owner][modal] Run each split probe once on Modal and compare its printed results with a
  run of the pre-split probe in the same window. Gate: equal results per probe, or each difference
  explained by run-to-run noise the probe already reports. Needs: E1.4, E1.5, E1.6, E1.9, E1.11,
  E1.14, E1.15.

### E2: CPU tests for the pure helpers

- **Status:** Open; there is no test suite, and `gate` checks syntax and undefined names only.
- Pure helpers that run without a GPU: `hdr10_sei_nals` (`rtx_vsr/hdr.py:194`),
  `insert_sei_before_irap_slice` (`:206`), `patch_cll_sei` (`:248`), `parse_hdr_settings`
  (`:71`), `_normalize_quality` (`rtx_vsr/config.py:203`), `_hevc_level` (`rtx_vsr/codecs.py:60`).
- [E2.1][owner] Decide whether to add pytest as a dev dependency (`[dependency-groups]` in
  `pyproject.toml`). When the owner declines, E2.2 and E2.3 leave the roadmap with the decision
  in the log, and E2 closes. Gate: the decision recorded in this item.
- [E2.2][desk][batch] Add `tests/test_helpers.py`: golden MDCV and CLL SEI bytes for the default
  settings, captured from the current `hdr10_sei_nals` output (docs/HDR-AND-CONTAINERS.md "HDR10 output" says they equal
  libx265's), emulation prevention for min luminance 1,
  `patch_cll_sei` keeping the escaped length (including a MaxCLL that is a multiple of 256),
  `insert_sei_before_irap_slice` placement, `parse_hdr_settings` defaults and rejections,
  `_normalize_quality` role checks, and `_hevc_level` up to and above 4096x2176. Add pytest to
  `pyproject.toml` and `uv.lock`, and a pytest step to `.github/workflows/ci.yml`. Gate:
  `uv run pytest tests/` green, and each test fails when its helper's output changes by one byte.
  Needs: E2.1.
- [E2.3][desk] Add `&& uv run pytest tests/` to `gate` and a `gate-focused` of
  `uv run pytest tests/ -k <pattern>` in `.claude/workflow.md`, and set its testing rules to the
  new suite. Gate: the new `gate` green. Needs: E2.2.

## Explicit non-goals

- Fixing in-process NVDEC's RGB truncation (about -0.43 luma levels) here: it needs a rebuilt
  PyNvVideoCodec wheel.
- `mdcv`/`clli` boxes in the mp4: the copy remux cannot attach the side data, and the in-band SEI
  carries the same metadata.
- NVEncC for VSR on Linux and GPUs other than `RTX-PRO-6000`: settled (docs/VIDEO-PIPELINE.md "Settled decisions").
- NVIDIA's Maxine VFX SDK: the fallback if the `libnvidia-ngx.so.1` install breaks, not scheduled
  work.
- Replacing `nvvfx.TrueHDR` with diffusion SDR-to-HDR (e.g. LumaFlux: ~5.3 s/frame at 1080p, ~100
  GPU-hours per 45-min episode) or replacing RTX VSR with diffusion upscalers (SeedVR2, FlashVSR,
  STAR) for clean modern 1080p TV series (checked 2026-12-14); archival SD/DVD rescue belongs in a
  separate pipeline if ever needed.
- Bundling `CB1 NScale` (separately licensed closed-source shader runtime for LibreELEC-CB1 images;
  not usable in Modal).
