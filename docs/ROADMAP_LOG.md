# Roadmap log

Closed steps and items of [`ROADMAP.md`](../ROADMAP.md), newest first. Each closed step goes here
as `## <date>: <ID> <title> (PR #<n>)`, with its full text and the gate evidence. IDs listed here are
never reused.

## 2026-12-19: E2.3 Run the CPU tests in the contract's gate (PR #34)

- [E2.3][desk] Add `&& uv run pytest tests/` to `gate` and a `gate-focused` of
  `uv run pytest tests/ -k <pattern>` in `.claude/workflow.md`, and set its testing rules to the
  new suite. Gate: the new `gate` green. Needs: E2.2.

- **Resolution:** `gate` in `.claude/workflow.md` now ends with `uv run pytest tests/`, `gate-focused` is `uv run pytest tests/ -k <pattern>`, and the testing rules and Notes describe the suite.
- **Evidence:** the new `gate` passed locally (ruff F,E9, `uv lock --check`, pytest: 203 passed, 16 skipped); `gate-focused` with `-k hevc_level` passed (9 tests); CI on PR #34. Review: CodeRabbit LGTM.

## 2026-12-16: F6.3 HDR round-trip on a 2.39:1 clip (PR #30)

- [F6.3][owner][modal] HDR round-trip on a 2.39:1 clip, single-session and segmented: MaxFALL rises
  by about 1.33x against the pre-change deploy, MaxCLL is unchanged and the log shows p99.99. Gate:
  those results in docs/PERF-HISTORY.md. Needs: F6.2.

- **Resolution:** bench deploys of d046887 (before PR #29) and a15c2e2 (after) ran a 1080p clip cropped to 2.39:1 and padded back to 1080 with black bars, 2x `HIGHBITRATE_ULTRA` with `truehdr=on`, as a 12 s single-session and a 45 s segmented job; docs/PERF-HISTORY.md "Letterbox-aware MaxFALL on a GPU (F6.3)" has the table, and docs/HDR-AND-CONTAINERS.md now states the measured crop.
- **Evidence:** MaxFALL 2.7 to 3.6 nits (1.33x) single-session and 8.3 to 11.1 nits (1.34x) segmented; MaxCLL 654.8 and 678.8 on both deploys; p99.99 387.1 and 620.3 logged; bars found 270 of 276 rows per edge at 2160. Outputs are the same size and differ only in the MaxFALL byte of each keyframe's CLL SEI. All four containers ran on 620.70.10 hosts. CodeRabbit: LGTM.

### F6: Letterbox-aware MaxFALL and robust MaxCLL (moved from the roadmap)

### F6: Letterbox-aware MaxFALL and robust MaxCLL

- **Status:** Partial; F6.2 measures MaxFALL without letterbox bars and logs the per-frame
  p99.99 MaxCLL (docs/ROADMAP_LOG.md); F6.3, the GPU round-trip on a 2.39:1 clip, is open.
- **Decided 2026-12-14 (owner):** MaxFALL excludes letterbox bars; MaxCLL keeps the raw max as the
  signalled value and the log also prints the 99.99th percentile. Signalling p99.99 and leaving it
  as is were not taken.
- [F6.3][owner][modal] HDR round-trip on a 2.39:1 clip, single-session and segmented: MaxFALL rises
  by about 1.33x against the pre-change deploy, MaxCLL is unchanged and the log shows p99.99. Gate:
  those results in docs/PERF-HISTORY.md. Needs: F6.2.

## 2026-12-16: F6.2 Letterbox-aware MaxFALL and logged p99.99 MaxCLL (PR #29)

- [F6.2][desk] Exclude letterbox bars from the MaxFALL frame average and log the 99.99th-percentile
  MaxCLL beside the raw max in the light-level measurement (`rtx_vsr/video_gpu.py`,
  `rtx_vsr/video_segmented.py`, helpers in `rtx_vsr/hdr.py`), and update docs/HDR-AND-CONTAINERS.md
  "HDR10 output". Gate: `gate` and unit tests on synthetic frames: a 2.39:1 letterboxed frame gives
  the active-area average, and overshoot pixels leave the logged p99.99 below the raw max. Needs: E2.2.

- **Decided 2026-12-16 (agent, recommended; owner may override):** the logged p99.99 is the
  largest per-frame 99.99th percentile (as `hdr-analyze`'s percentile estimator), not one pooled
  over the whole job, which would hide short highlights; bars are one job-wide crop, not per frame,
  with `hdr-analyze`'s non-black row rule (10% of samples above 1% signal) instead of a 1-nit mean.
- **Resolution:** `_HdrLightLevels` (`rtx_vsr/hdr.py`) keeps, per frame on the GPU, each row's peak count of non-black samples, the brightest mean of a grid of candidate letterbox crops (0 to H/4 per edge in H/512 steps) and the largest per-frame p99.99 code. `combine` picks the deepest crop inside the rows that were never non-black (`hdr-analyze`'s row rule, job-wide), so MaxFALL covers the picture area; MaxCLL still signals the raw max. The log line adds `MaxCLL p99.99` and the excluded rows. The video paths are unchanged; `modal_app.py` and `scripts/probe_truehdr.py` export the new pure helpers.
- **Evidence:** `gate` passed; `uv run --frozen pytest tests/` 198 passed, 2 skipped (torch); new `tests/test_light_levels.py` covers a 2.39:1 frame giving the active-area average, dark picture rows staying picture, and overshoot pixels leaving p99.99 below the raw max; the torch parity test passed locally with torch 2.13.0 on CPU. CodeRabbit and a Neon extra pass: LGTM. GPU behaviour and cost are F6.3.

## 2026-12-15: F9.2 Add multi-input / directory batch mode with --max-parallel to modal_client.py (PR #24)

- [F9.2][desk][batch] Add multi-input / directory batch mode with `--max-parallel` to
  `modal_client.py`, submitting jobs in parallel via `/upscale` and downloading outputs as each
  finishes. Gate: `gate` and unit tests against mocked HTTP responses covering parallel submit,
  polling and partial failure reporting. Needs: E2.2.

- **Resolution:** Extended `--input` (`nargs="+"`) with non-recursive sorted directory expansion skipping `*_upscaled.*` and `*.part` (`_expand_inputs`), added `--max-parallel` (default 2) with `ThreadPoolExecutor` submitting, polling, and saving outputs as each finishes, isolated per-job errors via `ClientError` for partial failure reporting, and added thread-safe output/part path reservation (`_reserve_output_path`) protecting batch sources and colliding basenames (CodeRabbit findings F1–F2, plus F3 test synchronization); updated `README.md` and added 15 tests in `tests/test_client.py`.
- **Evidence:** `uv run --frozen pytest tests/` passed (150 passed), `uvx ruff check --select F,E9,PLR0915 .` passed, `uv lock --check` passed, and `gate` passed (`1fafe8b`).

## 2026-12-15: F9.1 Add --clip START+DURATION preview slicing to modal_client.py (PR #23)

- [F9.1][desk][batch] Add `--clip START+DURATION` to `modal_client.py` (local `ffmpeg -c copy`
  slice before upload for ~20 s A/B tuning of `truehdr` peak and `strength` on the TV) and document
  it in `README.md`. Gate: `gate` and unit tests covering argument parsing and ffmpeg slice args.
  Needs: E2.2.

- **Resolution:** Added `--clip START+DURATION` to `modal_client.py` (`_parse_timestamp`, `_parse_clip_spec`, `_extract_clip`), running local `ffmpeg -c copy` with `-abort_on empty_output` (CodeRabbit finding F1) into a `TemporaryDirectory`, saving outputs next to the original input, and rejecting `--call-id` or image inputs; updated `README.md` and added 48 tests in `tests/test_client.py`.
- **Evidence:** `uv run --frozen pytest tests/` passed (135 passed), `uvx ruff check --select F,E9,PLR0915 .` passed, `uv lock --check` passed, and `gate` passed (`cb338d1`).

## 2026-12-15: E2.2 Add tests/test_helpers.py and CPU pytest CI step (PR #22)

- [E2.2][desk][batch] Add `tests/test_helpers.py`: golden MDCV and CLL SEI bytes for the default
  settings, captured from the current `hdr10_sei_nals` output (docs/HDR-AND-CONTAINERS.md "HDR10 output" says they equal
  libx265's), emulation prevention for min luminance 1,
  `patch_cll_sei` keeping the escaped length (including a MaxCLL that is a multiple of 256),
  `insert_sei_before_irap_slice` placement, `parse_hdr_settings` defaults and rejections,
  `_normalize_quality` role checks, and `_hevc_level` up to and above 4096x2176. Add pytest to
  `pyproject.toml` and `uv.lock`, and a pytest step to `.github/workflows/ci.yml`. Gate:
  `uv run pytest tests/` green, and each test fails when its helper's output changes by one byte.

- **Resolution:** Added 87 CPU unit tests in `tests/test_helpers.py` asserting hardcoded golden bytes and boundary expectations for `hdr10_sei_nals`, `patch_cll_sei`, `cll_sei_values`, `insert_sei_before_irap_slice`, `parse_hdr_settings`, `_normalize_quality`, and `_hevc_level`. Added `pytest>=9.2.0` to `[dependency-groups] dev` and `pythonpath = ["."]` in `pyproject.toml`/`uv.lock`, added `uv run --frozen pytest tests/` to `.github/workflows/ci.yml`, and updated step 1 of `docs/VERIFICATION.md`.
- **Evidence:** `uv run --frozen pytest tests/ -v` passed (87 passed in 0.15s); `uvx ruff check --select F,E9,PLR0915 .`, `uv lock --check`, `.venv/bin/python -c "import modal_app"`, and `gate` passed. Tier 2 review (Claude Opus 5.5 high + CodeRabbit CLI substitute for Codex) returned LGTM.

## 2026-12-14: F2.2 Allow-list for verified host drivers (PR #21)

- [F2.2][desk] Implement the allow-list in `modal_app.py` (`_warn_on_driver_mismatch`: no WARNING
  for verified host drivers, a WARNING naming the driver for any other) and update README.md "Three
  pins that are easy to break". Gate: `gate`.

- **Resolution:** `VERIFIED_HOST_DRIVERS` in `modal_app.py` maps each bundled NGX library version to its verified host drivers (580.95.05: 610.57.04 and 620.70.06). `_warn_on_driver_mismatch` prints a plain line for the pinned driver or a verified one, and a `WARNING` naming any other driver. A new pin starts with no verified hosts (review finding F1). README "Three pins that are easy to break" explains the list.
- **Evidence:** `gate` passed on PR #21 (ruff F,E9 and `uv lock --check`; CI green). A CPU check with a stubbed `nvidia-smi`: no WARNING for 580.95.05, 610.57.04 and 620.70.06; a WARNING for 620.70.10; nothing for empty output. With the pin moved to 620.70.10, 610.57.04 and 620.70.06 warn again. The GPU check is F2.3.

## 2026-12-14: E1.17 GPU check of the `rtx_vsr/` split (PR #20)

- [E1.17][owner][modal] Verification protocol steps 3-11 on a bench deploy of the E1.3 split,
  against a bench deploy of the commit before it on the same host driver: byte-identical outputs.
  Gate: the protocol passes and the sizes match. Needs: E1.3.

- **Scope (owner, 2026-12-14):** a reduced run to save credit. A pure move inherits the full protocol already passed by the pre-split code for every path it reproduces byte for byte, so six jobs cover the paths: a PNG, 10 s and 31 s SDR, the same two with `truehdr=on` (the 31 s one as `container=mkv`), and a 10-bit HEVC clip. Dropped: the step 5 repeat run, the step 10 mixed-size sequence, interlaced input and the bad-HDR HTTP 400 check (it needs proxy tokens; E1.15 checked `parse_hdr_settings` on CPU). E1.18 now carries all four, since it runs the full protocol through `modal_client.py`. Jobs went straight to `UpscaleWorker.run` through the Volume, back to back in one warm container per app.
- **Samples:** cut from a 1080p H.264 WEB-DL episode in the Jellyfin library (AC3 5.1). The MKV sample adds an AAC track, an SRT track, two chapters and a 7 s start offset. Runner and outputs: `/srv/data/rtx-vsr-e117/` on the Oracle host.
- **Apps:** `rtx-bench-e117-pre` (`c1dbc6e`) and `rtx-bench-e117-split` (`a963d9b`; HEAD had no code change since). Both stopped after the run. Modal billing: $0.30 and $0.26.
- **Drivers:** the containers landed on 620.70.06 (pre) and 620.70.10 (split), not the same driver. The outputs still matched.
- **Result:** the PNG and all four mp4 outputs are SHA-256 identical. The MKV has the same size, identical stream hashes for all four tracks (`ffmpeg -f streamhash`), and equal `mkvinfo` apart from the random segment and track UIDs and the mux date that mkvmerge writes into every file.
- **Protocol checks on the split outputs:** 3840x2160 Main 10 `yuv420p10le`, level 153; `bt709` on all three colour fields for SDR, `bt2020nc`/`smpte2084`/`bt2020` for HDR. Frame counts 252/777/250 match the sources. The MKV keeps both audio tracks, the subtitles and both chapters, and has mastering display and light level data on all 5 keyframes (`HDR10 light levels` logged, MaxCLL 679). Logs show `hevc_nvenc`, `gpu-encoder=yes`, `sessions=4, segments=4` at 72.6 fps encode, `Matroska muxer: mkvmerge v104.0`, and no warning apart from the driver mismatch line. No flat frames; the 512 px centre-crop Laplacian is 0.4-1.5 (source 1.7), and 0.7-1.2 around the segment seams. `/health` without headers returns 401.

## 2026-12-14: F2.1 Driver pin policy (steering)

- [F2.1][owner] Decide the policy: keep the 580 pin and warn only for drivers not yet verified, or
  move the pin after the verification protocol on both drivers. Gate: the decision recorded in this
  item.

- **Decided 2026-12-14 (owner):** keep the `DRIVER_VERSION` 580.95.05 pin and warn only for host drivers not yet verified (610.57.04 and 620.70.06 are); moving the pin was not taken. F2.2 now implements the allow-list.
- **Evidence:** the owner's answer in the steering session of 2026-12-14.

## 2026-12-14: E2.1 pytest as a dev dependency (steering)

- [E2.1][owner] Decide whether to add pytest as a dev dependency (`[dependency-groups]` in
  `pyproject.toml`). When the owner declines, E2.2 and E2.3 leave the roadmap with the decision
  in the log, and E2 closes. Gate: the decision recorded in this item.

- **Decided 2026-12-14 (owner):** add pytest as a dev dependency; declining it was not taken. E2.2 is startable.
- **Evidence:** the owner's answer in the steering session of 2026-12-14.

## 2026-12-14: F6.1 MaxFALL crop and MaxCLL percentile policy (steering)

- [F6.1][owner] Decide whether MaxFALL excludes letterbox bars and whether MaxCLL uses or logs the
  99.99th percentile alongside raw max. Gate: the decision recorded in this item.

- **Decided 2026-12-14 (owner):** MaxFALL excludes letterbox bars; MaxCLL keeps the raw max as the signalled value and the log also prints the 99.99th percentile. New steps F6.2 (code) and F6.3 (GPU check).
- **Evidence:** the owner's answer in the steering session of 2026-12-14.

## 2026-12-14: F8.1 Where the `mkvdovi` handoff runs (steering)

- [F8.1][owner] Decide where `mkvdovi` runs: a local post-step in `modal_client.py` (`--dovi`,
  keeps the Modal image small) or inside the Modal GPU worker after `_mux_matroska` (400+ fps CUDA
  analysis, no local NVIDIA GPU needed; pairs with `hdr-analyze` E19.5). Gate: the decision
  recorded in this item.

- **Decided 2026-12-14 (owner):** `mkvdovi` runs as a local post-step in `modal_client.py` (`--dovi`); running it in the Modal GPU worker was not taken. F8.2 now needs only E2.2.
- **Evidence:** the owner's answer in the steering session of 2026-12-14.

## 2026-12-14: E1.16 Trim CLAUDE.md (PR #17)

- [E1.16][desk] Trim CLAUDE.md (51486 bytes, budget 24000): move detail to its topic doc or the
  log. Gate: `size-check.sh --all` shows CLAUDE.md within 24,000 bytes, and every hard constraint
  and the verification protocol are still in CLAUDE.md or behind a link from it.

- **Evidence:** `size-check.sh --all` reports no row for CLAUDE.md (9,421 bytes, budget 24,000).
  CLAUDE.md keeps the API contract, the seven hard constraints and the video-path guardrails, and
  links to docs/VIDEO-PIPELINE.md, docs/HDR-AND-CONTAINERS.md and docs/VERIFICATION.md (the full
  verification protocol). Cross-references in README.md, ROADMAP.md, docs/PERF-HISTORY.md and
  `.claude/workflow.md` point at the new sections and at the `rtx_vsr/` modules of PR #16.
- **Review:** Tier 2 run as Tier 1 (builders gemini and claude); CodeRabbit found two checks moved
  verbatim that contradicted recorded measurements (segmented HDR fps, HEVC level above
  4096x2176); both fixed in docs/VERIFICATION.md.
- **Resolution:** CLAUDE.md is 9 KB; the detail lives in three topic docs. The vendored agent skills
  ship separately in PR #18.

## 2026-12-14: E1.3 Split `modal_app.py` into modules under `rtx_vsr/` (PR #16)

- [E1.3][desk] Split `modal_app.py` (3,326 lines, limit 800) into modules by concern, with
  `add_local_python_source` for them in `web_image` and the GPU image, and keep
  `scripts/probe_truehdr.py`'s `inspect` source list working. Gate: `gate`,
  `.venv/bin/python -c "import modal_app"`, and `git diff --color-moved=dimmed-zebra` showing only
  moved blocks plus the import and image lines. Needs: E1.1.

- **Evidence:** `uvx ruff check --select F,E9,PLR0915 . && uv lock --check` passed and `size-check.sh --all`
  is clean for `modal_app.py` (641 lines) and all `rtx_vsr/*.py` modules (max 589 lines in `rtx_vsr/codecs.py`).
  Local `.venv/bin/python` checks confirmed slim web import isolation (`torch`, `numpy`, `cv2`, `PIL`,
  `nvvfx`, `PyNvVideoCodec` blocked via `sys.meta_path`), `scripts/probe_truehdr.py` `_helper_source()`
  producing the identical `ctx["source"]` SHA-256 (`09526ae579a1e3095c450a7dc2c1544ae4c387e64a8c6bd08ad88e54e37df72a`)
  and passing `exec()`, `UpscaleWorker` mixin registration with disjoint method names and `warm`/`teardown`/`run`
  partials, exception identity and pickle round-trip across modules, and pure helper behaviour.
  `git diff --color-moved=dimmed-zebra` shows only moved blocks, imports/`__all__`, mixin class headers,
  `.add_local_python_source("rtx_vsr")`, and four `UpscaleWorker` -> `type(self)` lines on `_dlpack_patched`.
- **Review:** Tier 2; Claude Opus 5.5 (`high`) returned LGTM with 3 P2 notes; Codex (`gpt-6.3-astra`, `high`)
  hit a usage limit until 2:57 PM and was skipped by owner approval.
- **Resolution:** `modal_app.py` (641 lines) retains `app`, `web_image`/`gpu_image` (with `.add_local_python_source("rtx_vsr")`),
  image pins, `_warn_on_driver_mismatch`, `UpscaleWorker` lifecycle (`warm`/`teardown`/`run`), `api` (`E1.13`),
  and re-exports; concern modules live under `rtx_vsr/` (`config.py`, `hdr.py` [`E1.15`], `containers.py`,
  `codecs.py`, `effects.py`, `video.py` [`E1.10`], `video_gpu.py` [`E1.8`], `video_segmented.py` [`E1.7`]).
  GPU bench verification (including a bad-HDR HTTP 400 check) stays with `E1.17`.

## 2026-11-27: E1.12 Split `run` in `modal_client.py` (PR #12)

- [E1.12][desk][batch] Split `run` in `modal_client.py` (76 statements) by phase (argument
  handling, submit, poll, download). Gate: `gate` with its marker removed, and
  `.venv/bin/python modal_client.py --help` prints the same text as on `origin/main`. Needs: E1.1.

- **Evidence:** on PR #12's head, `uvx ruff check --select F,E9,PLR0915 . && uv lock --check`
  passed with the marker removed, and CI passed (`check`, GitGuardian). `modal_client.py --help`
  printed the same 58 lines from the main and branch files, both run under the same file name.
  An uncommitted harness with `requests`, `time.sleep` and `time.monotonic` stubbed ran 11 cases
  (submit, resume, upload and job errors, poll retries, deadline, truncated download, argument
  errors) against both files: output, HTTP calls, exits and written files were equal in all 11.
- **Review:** CodeRabbit CLI 0.9.7 (deep requested), LGTM with no findings, Tier 1. Built by an
  Opus builder in `/ship:roadmap-batch`, routed mode.
- **Resolution:** `run()` calls `_build_parser`, `_parse_args`, `_submit`, `_poll` and `_download`
  in the original order; the largest has 20 statements by ruff's count. The real round-trip through
  the client is E1.18.

## 2026-11-27: E1.1 Turn on Ruff PLR0915 (PR #10)

- [E1.1][desk][batch] Turn on Ruff `PLR0915`: `[tool.ruff.lint.pylint] max-statements = 50` in
  `pyproject.toml`, `uvx ruff check --select F,E9,PLR0915 .` in `.github/workflows/ci.yml`, and mark the current
  violations with `# noqa: PLR0915 -- <step ID>` on their `def` lines: `modal_app.py`
  `_upscale_video_segmented` and its nested `worker` (E1.7), `_upscale_video_gpu` (E1.8),
  `_upscale_video` (E1.10), `api` (E1.13), `parse_hdr_settings` (E1.15); `modal_client.py` `run`
  (E1.12); `scripts/probe_parallel_encode.py` `_run_case` (E1.5), `scripts/probe_truehdr.py` `case`
  (E1.6), `scripts/probe_stages.py` `case` (E1.9), `scripts/probe_p010_encode.py` `encode_once`
  (E1.11), `scripts/probe_encoder_quality.py` `encode` (E1.14), `scripts/probe_nvdec.py` `probe`
  (E1.15). Gate: `uvx ruff check --select F,E9,PLR0915 .`
  green, and a 51-statement probe function in `modal_app.py` makes it fail.

- **Evidence:** on PR #10's head, `uvx ruff check --select F,E9,PLR0915 . && uv lock --check`
  passed, and CI passed (`check`, GitGuardian). A temporary 51-statement function in
  `modal_app.py` failed with `modal_app.py:3329:5: PLR0915 Too many statements (51 > 50)`.
  `ast.dump` was identical before and after on all 8 touched `.py` files, so the markers are
  comments only.
- **Review:** CodeRabbit CLI 0.9.7 (deep requested), LGTM with no findings. The PR is Tier 2
  (`pyproject.toml`, `.github/**`); Claude built it, so one family was left and it ran as Tier 1.
  Built by an Opus builder in `/ship:roadmap-batch`, routed mode.
- **Resolution:** CI runs PLR0915 over the whole repository with `max-statements = 50`, and each
  of the 13 current violations carries `# noqa: PLR0915 -- <step ID>` on its `def` line.
- **Note for the splits:** in one shape (an assignment, 49 `t += 1`, a `return`), ruff 0.17.6
  first reported "51 > 50" at 52 physical lines. A split aimed at exactly 50 statements should
  leave a margin.
- **Docs gaps:** `CLAUDE.md:644` (Verification protocol step 1) and the contract `gate` still name
  `--select F,E9`; E1.2 updates both.
