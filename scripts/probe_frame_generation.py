"""Video Frame Generation (nvvfx.VideoFrameGeneration), probed before it went into rtx_vsr.

Standalone image (CLAUDE.md): no `import modal_app`. Frames come from the staged clip.

Cases (one single-use container each):
  api        The wheel's API surface (signature, modes, properties), load and run at the
             clip's size in every mode, per-run timing at source size and at 2x, output
             shape/dtype/range, RGB10A2, identical inputs, a forced and a real shot change.
  quality    Ground truth by decimation: from frames (a, b, c) generate b' between a and
             c and score it against the real b (PSNR on BT.709 luma). Every mode, plus
             the blend and repeat baselines. Twice the real motion per step, so it ranks
             the modes; it does not predict the absolute quality of a 2x job.
  order      VFG at source size then VSR, against VSR then VFG at output size, both
             scored against VSR of the real middle frame.
  threads    Four threads (own VFG + VSR each, device-wide sync as in production)
             against a one-thread reference: exact hashes. Also the one-thread run in
             reverse order, which shows whether the effect keeps temporal state.
  shots      Writes the generated frames of the worst-scoring triplets as PNG strips
             (real | LOW | MEDIUM | HIGH) to the Volume under /probe-vfg/out/.
  cuts       Every consecutive pair of the clip, as a 2x job sees them: the change between
             the two frames (mean absolute difference on a 1/8 subsample) against whether
             automatic shot-change detection fired (output equals the previous frame).
             Writes previous | generated | current strips of the largest undetected changes.
  enc30      One NVENC session with the production kwargs: parameter sets and the
  enc60      reconfigure fields, without and with a frame rate. One encoder per process.

    modal volume put rtx-upscaler-jobs <clip>.mkv /probe-vfg/input.mkv
    modal run scripts/probe_frame_generation.py [--cases api,quality,order,threads,shots]
"""

import modal

DRIVER_VERSION = "580.95.05"
DRIVER_RUN_URL = (
    f"https://us.download.nvidia.com/XFree86/Linux-x86_64/{DRIVER_VERSION}"
    f"/NVIDIA-Linux-x86_64-{DRIVER_VERSION}.run"
)
FFMPEG_URL = (
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-09-30-13-08"
    "/ffmpeg-n8.1.3-9-g29e619e767-linux64-gpl-8.1.tar.xz"
)
FFMPEG_SHA256 = "97ce978979194b5cf7e06a5e68020dbdaa7a4f3294c5452b6a1bc347100dbb79"
image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("curl", "xz-utils", "libsm6", "libxext6", "libxrender1", "libglib2.0-0")
    .run_commands(
        f"curl -fsSL -o /tmp/nv.run {DRIVER_RUN_URL}",
        "sh /tmp/nv.run --extract-only --target /tmp/nvx",
        f"cp /tmp/nvx/libnvidia-ngx.so.{DRIVER_VERSION} /usr/lib/x86_64-linux-gnu/",
        f"ln -sf /usr/lib/x86_64-linux-gnu/libnvidia-ngx.so.{DRIVER_VERSION}"
        " /usr/lib/x86_64-linux-gnu/libnvidia-ngx.so.1",
        "ldconfig",
        "rm -rf /tmp/nv.run /tmp/nvx",
        f"curl -fsSL -o /tmp/ff.tar.xz {FFMPEG_URL}",
        f"echo '{FFMPEG_SHA256}  /tmp/ff.tar.xz' | sha256sum -c -",
        "mkdir -p /opt/ffmpeg",
        "tar -xJf /tmp/ff.tar.xz -C /opt/ffmpeg --strip-components=1",
        "cp /opt/ffmpeg/bin/ffmpeg /opt/ffmpeg/bin/ffprobe /usr/local/bin/",
        "rm -rf /tmp/ff.tar.xz /opt/ffmpeg",
    )
    .uv_pip_install("numpy==2.5.2", "pillow==12.3.0", "torch==2.13.0", "nvidia-vfx==0.2.1.0",
                    "PyNvVideoCodec==3.0.0")
)
app = modal.App("rtx-probe-vfg", image=image)
vol = modal.Volume.from_name("rtx-upscaler-jobs")
CLIP = "/jobs/probe-vfg/input.mkv"
OUT = "/jobs/probe-vfg/out"
MODES = ("LOW", "MEDIUM", "HIGH")
# The production encoder kwargs (rtx_vsr.codecs._nvenc_encoder_kwargs at its defaults).
ENCODER_KWARGS = dict(
    codec="hevc", preset="P5", tuning_info="uhq", rc="vbr", cq="20", multipass="fullres",
    tier="high", aq="10", temporalaq="1", lookahead="32", bf="5", gop="250",
)


def _read_frames(proc, size: int):
    """Yield `size`-byte frames from the decoder's stdout until it ends.

    A decoder that ends its output with a failing exit status raises, so a case never scores
    a partial clip as if it were whole. Closing the generator early kills the decoder, and
    that is not reported.
    """
    ended = False
    try:
        while True:
            buffer = proc.stdout.read(size)
            if len(buffer) < size:
                ended = True
                break
            yield buffer
    finally:
        if not ended:
            proc.kill()
        status = proc.wait()
    if status:
        raise RuntimeError(f"decoder ended with exit status {status}")


def _largest_undetected(rows, count: int) -> set[int]:
    """Frame indices of the `count` largest changes that HIGH did not detect.

    `rows` holds (change, index, MEDIUM fired, HIGH fired); the strips are written with HIGH.
    """
    missed = sorted((row for row in rows if not row[3]), reverse=True)
    return {index for _, index, _, _ in missed[:count]}


@app.function(gpu="RTX-PRO-6000", cpu=6, memory=32768, timeout=1800,
              volumes={"/jobs": vol}, single_use_containers=True)
def case(name: str, frames: int = 600, skip: int = 0) -> str:  # noqa: PLR0915
    import hashlib
    import inspect
    import json
    import subprocess
    import threading
    import time
    import traceback
    from pathlib import Path

    import numpy as np
    import nvvfx
    import torch

    lines: list[str] = []

    def p(*parts) -> None:
        text = " ".join(str(x) for x in parts)
        print(f"[{name}] {text}", flush=True)
        lines.append(text)

    smi = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                         capture_output=True, text=True).stdout.strip()
    p(f"host: {smi}")
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,avg_frame_rate", "-of", "json", CLIP],
        capture_output=True, text=True, check=True).stdout)["streams"][0]
    width, height = probe["width"], probe["height"]
    p(f"clip: {width}x{height} at {probe['avg_frame_rate']} fps")

    def md5(t) -> str:
        return hashlib.md5(t.contiguous().cpu().numpy().tobytes()).hexdigest()

    def decode(count: int, start: int = 0, pix_fmt: str = "rgb24"):
        """Yield `count` frames after `start` as host arrays (the production swscale flags)."""
        size = width * height * (4 if pix_fmt == "x2bgr10le" else 3)
        proc = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-hwaccel", "cuda", "-i", CLIP,
             "-map", "0:v:0", "-an", "-fps_mode", "passthrough",
             "-vf", f"select=gte(n\\,{start}),scale=in_color_matrix=bt709:in_range=tv"
                    ":flags=bicubic+accurate_rnd+full_chroma_int",
             "-frames:v", str(count), "-f", "rawvideo", "-pix_fmt", pix_fmt, "pipe:1"],
            stdout=subprocess.PIPE)
        for buffer in _read_frames(proc, size):
            if pix_fmt == "x2bgr10le":
                yield np.frombuffer(buffer, dtype="<i4").reshape(height, width)
            else:
                yield np.frombuffer(buffer, dtype=np.uint8).reshape(height, width, 3)

    def to_cuda(frame):
        """(H,W,3) uint8 -> (3,H,W) float [0,1] on the GPU, as _upscale_rgb_batch does."""
        return torch.from_numpy(frame.copy()).cuda().permute(2, 0, 1).float().div(255.0).contiguous()

    def make_vfg(mode: str, w: int = width, h: int = height, **options):
        effect = nvvfx.VideoFrameGeneration(getattr(nvvfx.VideoFrameGeneration.Mode, mode),
                                            **options)
        effect.input_width, effect.input_height = w, h
        effect.load()
        return effect

    def make_vsr(w: int, h: int):
        effect = nvvfx.VideoSuperRes(nvvfx.VideoSuperRes.QualityLevel.HIGHBITRATE_ULTRA)
        effect.output_width, effect.output_height = w, h
        effect.load()
        return effect

    def run(effect, *inputs, **kwargs):
        return torch.from_dlpack(effect.run(*inputs, **kwargs).image).clone()

    luma_weights = torch.tensor([0.2126, 0.7152, 0.0722], device="cuda").view(3, 1, 1)

    def psnr(a, b) -> float:
        mse = (((a.clamp(0, 1) - b.clamp(0, 1)) * luma_weights).sum(0) ** 2).mean().item()
        return 99.0 if mse <= 0 else float(-10 * np.log10(mse))

    def triplets(count: int, start: int = 0):
        """(a, b, c) CUDA frames with a and c two source frames apart."""
        window = []
        for frame in decode(count, start):
            window.append(to_cuda(frame))
            if len(window) == 3:
                yield tuple(window)
                window.pop(0)

    def summary(values) -> str:
        v = np.asarray(values)
        return (f"mean {v.mean():.2f} dB, median {np.median(v):.2f}, p5 {np.percentile(v, 5):.2f}, "
                f"min {v.min():.2f} (n={len(v)})")

    try:
        if name == "api":
            vfg_class = nvvfx.VideoFrameGeneration
            p("nvvfx", getattr(nvvfx, "__version__", "?"),
              "members:", [n for n in dir(nvvfx) if not n.startswith("_")])
            p("Mode:", [(m.name, int(m)) for m in vfg_class.Mode])
            p("ImageEncoding:", [(m.name, int(m)) for m in vfg_class.ImageEncoding])
            p("attributes:", [n for n in dir(vfg_class) if not n.startswith("_")])
            for attr in ("__init__", "run", "run_at_timestep", "load"):
                doc = (getattr(vfg_class, attr).__doc__ or "").strip()
                p(f"{attr}: {doc[:900]}")
            with contextlib_suppress():
                p("signature:", inspect.signature(vfg_class.__init__))
            source = [to_cuda(f) for f in decode(40, skip)]
            a, b = source[0], source[1]
            for mode in MODES:
                started = time.perf_counter()
                effect = make_vfg(mode)
                torch.cuda.synchronize()
                p(f"{mode}: load {time.perf_counter() - started:.2f}s; frame_multiplier="
                  f"{getattr(effect, 'frame_multiplier', '?')}, auto shot change="
                  f"{getattr(effect, 'automatic_shot_change_detection_enabled', '?')}")
                out = run(effect, a, b)
                p(f"{mode}: out {tuple(out.shape)} {out.dtype} min {out.min().item():.4f} "
                  f"max {out.max().item():.4f}; PSNR vs a {psnr(out, a):.2f}, vs b "
                  f"{psnr(out, b):.2f}, vs blend {psnr(out, (a + b) / 2):.2f}")
                same = run(effect, a, a)
                p(f"{mode}: identical inputs -> PSNR vs input {psnr(same, a):.2f}, "
                  f"max abs diff {(same - a).abs().max().item():.5f}")
                torch.cuda.synchronize()
                started = time.perf_counter()
                for i in range(len(source) - 1):
                    run(effect, source[i], source[i + 1])
                torch.cuda.synchronize()
                per = (time.perf_counter() - started) / (len(source) - 1)
                p(f"{mode}: {1000 * per:.2f} ms per generated frame at {width}x{height}")
                # A real cut: frame 0 against a frame far away, automatic detection on.
                far = to_cuda(next(decode(1, skip + 1500)))
                cut = run(effect, a, far)
                p(f"{mode}: real cut, auto detection -> PSNR vs current {psnr(cut, far):.2f}, "
                  f"vs previous {psnr(cut, a):.2f}, vs blend {psnr(cut, (a + far) / 2):.2f}")
                with contextlib_suppress(p, f"{mode}: shot_change=True"):
                    forced = run(effect, a, b, shot_change=True)
                    p(f"{mode}: shot_change=True -> max abs diff to current "
                      f"{(forced - b).abs().max().item():.5f}")
                with contextlib_suppress(p, f"{mode}: run_at_timestep"):
                    quarter = torch.from_dlpack(effect.run_at_timestep(a, b, 0.25).image).clone()
                    p(f"{mode}: run_at_timestep(0.25) PSNR vs a {psnr(quarter, a):.2f}, vs b "
                      f"{psnr(quarter, b):.2f}")
                effect.close()
            with contextlib_suppress(p, "2x size"):
                big = [torch.nn.functional.interpolate(f.unsqueeze(0), scale_factor=2,
                                                       mode="bicubic").squeeze(0).clamp(0, 1)
                       for f in source[:12]]
                for mode in MODES:
                    effect = make_vfg(mode, width * 2, height * 2)
                    run(effect, big[0], big[1])
                    torch.cuda.synchronize()
                    started = time.perf_counter()
                    for i in range(len(big) - 1):
                        run(effect, big[i], big[i + 1])
                    torch.cuda.synchronize()
                    per = (time.perf_counter() - started) / (len(big) - 1)
                    p(f"{mode}: {1000 * per:.2f} ms per generated frame at "
                      f"{width * 2}x{height * 2}")
                    effect.close()
            with contextlib_suppress(p, "RGB10A2"):
                words = [torch.from_numpy(f.copy()).cuda() for f in decode(2, skip, "x2bgr10le")]
                packed = [(w | (3 << 30)).view(torch.uint32).contiguous() for w in words]
                effect = make_vfg("MEDIUM",
                                  image_encoding=nvvfx.VideoFrameGeneration.ImageEncoding.RGB10A2)
                out = run(effect, packed[0], packed[1])
                alpha = (out.view(torch.int32) >> 30) & 3
                p(f"RGB10A2: out {tuple(out.shape)} {out.dtype}, alpha values "
                  f"{sorted(set(alpha.unique().tolist()))}")

                def unpack(word):
                    w = word.view(torch.int32)
                    return torch.stack([(w >> s) & 1023 for s in (0, 10, 20)]).float() / 1023

                eight = make_vfg("MEDIUM")
                p(f"RGB10A2: PSNR vs the 8-bit path {psnr(unpack(out), run(eight, a, b)):.2f}")

        elif name in ("quality", "shots"):
            effects = {mode: make_vfg(mode) for mode in MODES}
            scores: dict[str, list[float]] = {m: [] for m in (*MODES, "blend", "repeat")}
            motion: list[float] = []
            for a, b, c in triplets(frames, skip):
                for mode, effect in effects.items():
                    scores[mode].append(psnr(run(effect, a, c), b))
                scores["blend"].append(psnr((a + c) / 2, b))
                scores["repeat"].append(psnr(a, b))
                motion.append((a - c).abs().mean().item())
            for label, values in scores.items():
                p(f"{label:7s} {summary(values)}")
            # Where it matters: the quarter of triplets with the most change between a and c.
            order = np.argsort(motion)[::-1]
            fast = order[: max(1, len(order) // 4)]
            for label, values in scores.items():
                p(f"{label:7s} fastest quarter: {summary(np.asarray(values)[fast])}")
            wins = np.argmax(np.stack([scores[m] for m in MODES]), axis=0)
            p("best mode per triplet:", {m: int((wins == i).sum()) for i, m in enumerate(MODES)})
            if name == "shots":
                from PIL import Image

                Path(OUT).mkdir(parents=True, exist_ok=True)
                medium = np.asarray(scores["MEDIUM"])
                # Skip cuts (the repeat baseline collapses there) and take the worst rest.
                real = [i for i in np.argsort(medium) if scores["repeat"][i] > 14][:8]
                wanted = {int(i): rank for rank, i in enumerate(real)}
                for index, (a, b, c) in enumerate(triplets(frames, skip)):
                    if index not in wanted:
                        continue
                    row = [b] + [run(effects[m], a, c) for m in MODES]
                    strip = torch.cat(row, dim=2).clamp(0, 1).mul(255).round().byte()
                    path = f"{OUT}/worst{wanted[index]}_triplet{index}.png"
                    Image.fromarray(strip.permute(1, 2, 0).cpu().numpy()).save(path)
                    p(f"{path}: MEDIUM {medium[index]:.2f} dB, LOW {scores['LOW'][index]:.2f}, "
                      f"HIGH {scores['HIGH'][index]:.2f}, blend {scores['blend'][index]:.2f}")
                vol.commit()

        elif name == "cuts":
            from PIL import Image

            Path(OUT).mkdir(parents=True, exist_ok=True)
            effects = {mode: make_vfg(mode) for mode in ("MEDIUM", "HIGH")}
            rows = []
            previous = None
            for index, frame in enumerate(decode(frames, skip)):
                current = to_cuda(frame)
                if previous is not None:
                    change = (previous[:, ::8, ::8] - current[:, ::8, ::8]).abs().mean().item()
                    fired = {m: bool((run(e, previous, current) == previous).all().item())
                             for m, e in effects.items()}
                    rows.append((change, index, fired["MEDIUM"], fired["HIGH"]))
                previous = current
            changes = np.asarray([r[0] for r in rows])
            p("change percentiles 50/90/99/99.9/max:",
              [round(float(np.percentile(changes, q)), 4) for q in (50, 90, 99, 99.9, 100)])
            p(f"auto detection fired on {sum(r[2] for r in rows)} (MEDIUM) and "
              f"{sum(r[3] for r in rows)} (HIGH) of {len(rows)} pairs")
            top = sorted(rows, reverse=True)[:40]
            for change, index, medium, high in top:
                p(f"pair {index - 1}->{index}: change {change:.4f}, auto MEDIUM {medium}, HIGH {high}")
            for change, index, medium, high in sorted(r for r in rows if r[2] or r[3]):
                p(f"fired at pair {index - 1}->{index}: change {change:.4f} (MEDIUM {medium}, HIGH {high})")
            wanted = _largest_undetected(rows, 16)
            previous = None
            for index, frame in enumerate(decode(frames, skip)):
                current = to_cuda(frame)
                if index in wanted:
                    row = [previous, run(effects["HIGH"], previous, current), current]
                    strip = torch.cat(row, dim=2)[:, ::2, ::2].clamp(0, 1).mul(255).round().byte()
                    Image.fromarray(strip.permute(1, 2, 0).cpu().numpy()).save(
                        f"{OUT}/pair{index:05d}.jpg", quality=85)
                previous = current
            vol.commit()

        elif name == "order":
            out_w, out_h = width * 2, height * 2
            vsr = make_vsr(out_w, out_h)
            for mode in MODES:
                small, large = make_vfg(mode), make_vfg(mode, out_w, out_h)
                before: list[float] = []
                after: list[float] = []
                for a, b, c in triplets(frames, skip):
                    reference = run(vsr, b)
                    before.append(psnr(run(vsr, run(small, a, c)), reference))
                    after.append(psnr(run(large, run(vsr, a), run(vsr, c)), reference))
                p(f"{mode}: VFG then VSR  {summary(before)}")
                p(f"{mode}: VSR then VFG  {summary(after)}")
                small.close()
                large.close()

        elif name == "threads":
            pairs = [to_cuda(f) for f in decode(61, skip)]
            out_w, out_h = width * 2, height * 2

            def work(order, hashes: dict, mode: str = "MEDIUM") -> None:
                vfg, vsr = make_vfg(mode), make_vsr(out_w, out_h)
                for i in order:
                    generated = run(vfg, pairs[i], pairs[i + 1])
                    upscaled = run(vsr, generated)
                    torch.cuda.synchronize()
                    hashes[i] = (md5(generated), md5(upscaled))

            forward: dict = {}
            work(range(60), forward)
            again: dict = {}
            work(range(60), again)
            p("one thread, run twice: identical" if forward == again else
              f"one thread, run twice: {sum(forward[i] != again[i] for i in forward)} of 60 differ")
            backward: dict = {}
            work(range(59, -1, -1), backward)
            differ = sum(forward[i] != backward[i] for i in forward)
            p(f"reverse order: {differ} of 60 frames differ "
              f"({'stateless' if differ == 0 else 'the effect keeps temporal state'})")
            results = [dict() for _ in range(4)]
            errors: list = []

            def guarded(slot: int) -> None:
                try:
                    work(range(60), results[slot])
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"thread {slot}: {exc!r}")

            pool = [threading.Thread(target=guarded, args=(slot,)) for slot in range(4)]
            started = time.perf_counter()
            for thread in pool:
                thread.start()
            for thread in pool:
                thread.join()
            p(f"four threads: {240 / (time.perf_counter() - started):.1f} generated+upscaled "
              f"frames per second in total; errors: {errors or 'none'}")
            for slot, hashes in enumerate(results):
                bad_vfg = sum(hashes.get(i, ("", ""))[0] != forward[i][0] for i in forward)
                bad_vsr = sum(hashes.get(i, ("", ""))[1] != forward[i][1] for i in forward)
                p(f"thread {slot}: {bad_vfg} of 60 generated frames and {bad_vsr} of 60 "
                  "upscaled frames differ from the one-thread reference")
            if errors or any(r != forward for r in results):
                p("FAIL: threaded output differs from the reference")

        elif name in ("enc30", "enc60"):
            import PyNvVideoCodec as nvc

            kwargs = dict(ENCODER_KWARGS)
            if name == "enc60":
                kwargs["fps"] = "60"
            encoder = nvc.CreateEncoder(3840, 2160, "P010", False, **kwargs, level="5.1")
            rc = encoder.GetEncodeReconfigureParams()
            p("reconfigure fields:", {n: getattr(rc, n) for n in dir(rc) if not n.startswith("_")})
            rc.maxBitRate = rc.vbvBufferSize = 100_000_000
            p("Reconfigure:", encoder.Reconfigure(rc))
            params = bytes(encoder.GetSequenceParams())
            p(f"sequence params: {len(params)} bytes, md5 {hashlib.md5(params).hexdigest()}")
            p("hex:", params.hex())
        else:
            p(f"FAIL: unknown case {name}")
    except Exception:  # noqa: BLE001
        p("FAIL:", traceback.format_exc()[-3000:])
    return "\n".join(lines)


class contextlib_suppress:  # noqa: N801 - a tiny local `suppress` that reports what it hid
    def __init__(self, report=None, label: str = "") -> None:
        self.report, self.label = report, label

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc is not None and self.report is not None:
            self.report(f"{self.label}: unavailable ({exc!r})")
        return exc_type is not None and issubclass(exc_type, Exception)


@app.local_entrypoint()
def main(cases: str = "api,quality,order,threads", frames: int = 600, skip: int = 0) -> None:
    calls = [(c, case.spawn(c, frames, skip)) for c in cases.split(",")]
    failed = False
    for name, call in calls:
        text = call.get()
        print(f"\n===== {name} =====\n{text}")
        failed |= "FAIL" in text
    if failed:
        raise SystemExit(1)
