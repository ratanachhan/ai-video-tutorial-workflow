"""Local Remotion rendering and bounded review frame selection."""

import io
import math
import os
import resource
import shutil
import signal
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path

from pipeline import media_analysis as media
from pipeline.media_analysis import AnalysisError
from pipeline.preview_quality import LOCAL_MP4, bounded_output
from pipeline.timeline_sync import json_bytes

ROOT = media.ROOT
CLI = ROOT / "node_modules/.bin/remotion"
MAX_BOOKEND_CHUNK_FRAMES = 900
MAX_DEMO_CHUNK_FRAMES = 150


def command_version(command):
    output = subprocess.check_output(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    return output.decode("utf-8").splitlines()[0]


def renderer(browser):
    path = browser or shutil.which("chromium") or shutil.which("google-chrome")
    if not path or not CLI.is_file():
        raise AnalysisError("Install the pinned npm dependencies and provide a local Chromium executable.")
    binary = Path(path).resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise AnalysisError("Chromium must be a local executable.")
    provenance = {"chromium": command_version([str(binary), "--version"]),
                  "chromium_sha256": media.file_hash(binary, 1024**3)[0],
                  "node": command_version(["node", "--version"]),
                  "ffmpeg": command_version(["ffmpeg", "-version"]),
                  "ffprobe": command_version(["ffprobe", "-version"]),
                  "remotion_lock_sha256": media.file_hash(ROOT / "package-lock.json", media.MAX_ARTIFACT_BYTES)[0]}
    return binary, provenance


def dimensions(width, height, max_height):
    common = math.gcd(width, height)
    a, b = width // common, height // common
    multiplier = min(common, max_height // b)
    if multiplier % 2:
        multiplier -= 1
    if multiplier < 2 or min(a, b) * multiplier < 144:
        raise AnalysisError("Preview height cannot preserve the source aspect ratio with supported even dimensions.")
    return a * multiplier, b * multiplier


def render(directory, plan, comp, assets, browser, log):
    props = directory / "preview-props.json"
    props.write_bytes(json_bytes({**comp, "width": plan["width"], "height": plan["height"]}))
    output = directory / "preview.mp4"
    config = plan["config"]
    options = ["--codec=h264", "--sample-rate=48000", "--pixel-format=yuv420p",
               f"--crf={config['crf']}", f"--concurrency={config['concurrency']}", "--log=warn",
               "--is-production=false", "--browser-executable", str(browser)]
    if comp.get("bookends"):
        # The compositor's host-memory default can exceed a worker's available memory.
        options += ["--offthreadvideo-cache-size-in-bytes=100663296", "--offthreadvideo-video-threads=1",
                    "--disallow-parallel-encoding"]
    deadline = time.monotonic() + config["timeout_seconds"]

    def limit_file_size():
        capacity = config["max_output_bytes"]
        _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        capacity = min(capacity, hard) if hard != resource.RLIM_INFINITY else capacity
        resource.setrlimit(resource.RLIMIT_FSIZE, (capacity, capacity))

    environment = {**os.environ, "TMPDIR": str(directory)}

    def run(cmd, target):
        log.write(("\n" + repr(cmd) + "\n").encode())
        log.flush()
        with subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                              env=environment, start_new_session=True, preexec_fn=limit_file_size) as process:
            try:
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise AnalysisError("Preview rendering timed out. See the local render log.") from exc
        if code or target.is_symlink() or not target.is_file() or not target.stat().st_size:
            raise AnalysisError(f"Local rendering failed or produced no output (exit {code}). See the render log.")

    def remotion(target, *extra):
        run([str(CLI), "render", "src/index.ts", "TutorialP5", str(target), "--props", str(props),
             "--public-dir", str(assets), *options, *extra], target)

    # Fresh browser processes bound memory. Whole seconds keep both clocks exact at joins.
    fps = comp.get("fps", 1)
    chunk_frames = max(1, MAX_BOOKEND_CHUNK_FRAMES // fps) * fps
    total = comp.get("duration_frames", 0)
    if comp.get("bookends") and total > chunk_frames:
        listing = directory / "chunks.ffconcat"
        chunks = []
        lines = ["ffconcat version 1.0"]
        content_start = comp["content_start"]
        content_end = content_start + comp["content_frames"]
        demo_chunk_frames = max(1, MAX_DEMO_CHUNK_FRAMES // fps) * fps
        start = 0
        while start < total:
            # Browser pages retain decoded slide images longer than the video cache retains its frames.
            inside_demo = start < content_end and start + chunk_frames > content_start
            stop = min(start + (demo_chunk_frames if inside_demo else chunk_frames), total)
            part = directory / f"chunk-{start:08d}.mov"
            remotion(part, f"--frames={start}-{stop - 1}", "--audio-codec=pcm-16", "--enforce-audio-track")
            chunks.append(part)
            lines.append(f"file {part.name}")
            if stop < total:
                lines.append(f"duration {(stop - start) // fps}")
            start = stop
        listing.write_text("\n".join(lines) + "\n", encoding="ascii")
        run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
             "-f", "concat", "-safe", "1", "-i", str(listing), "-map", "0:v:0", "-map", "0:a:0",
             "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-movflags", "+faststart", str(output)], output)
        for part in chunks:
            part.unlink()
        listing.unlink()
    else:
        remotion(output, "--audio-codec=aac")
    props.unlink()
    return output


def candidates(comp, timeline, scenes, report):
    total, intro = comp["duration_frames"], comp["content_start"]
    targets = {}

    def add(frame, priority, reason):
        frame = max(0, min(total - 1, frame))
        entry = targets.setdefault(frame, [priority, set()])
        entry[0] = min(priority, entry[0])
        entry[1].add(reason)

    def span(pair, offset, priority, name):
        a, b = pair
        for index, phase in ((a, "entry"), ((a + b - 1) // 2, "midpoint"), (b - 1, "exit")):
            add(index + offset, priority, f"{name}:{phase}")

    add(0, 0, "beginning")
    add(total - 1, 0, "ending")
    end = intro + comp["content_frames"]
    for slot, pair in (("intro", [0, intro]), ("outro", [end, total])):
        if slot in comp.get("bookends", {}):
            span(pair, 0, 1, f"bookend:{slot}")
    for row in timeline["video"]:
        if row["kind"] == "cut":
            cut = row["frames"][0] + intro
            if cut > intro:
                add(cut - 1, 1, "cut:before")
            if cut < end:
                add(cut, 1, "cut:after")
        elif row["kind"] != "source":
            span(row["frames"], intro, 1, row["kind"])
    for effect in comp["effects"]:
        span(effect["frames"], intro, 2, f"{effect['type']}:{effect['id']}")
    for cue in comp["captions"]["segments"]:
        span(cue["frames"], 0, 4, f"caption:{cue['id']}")
    for note in report["findings"]:
        ranges = []
        if note["status"] in ("FAIL", "REVIEW") and note["frames"]:
            ranges.append(note["frames"])
        if note["id"] == "black_frames":
            ranges.extend(note["actual"]["sample_ranges"])
        for pair in ranges:
            span(pair, 0, 0, f"qa:{note['id']}")
    boundaries = sorted({Fraction(scene[key], 1_000_000) for scene in scenes for key in ("start_us", "end_us")})
    # Invert the already validated P4 interval clocks, preserving exact rational boundaries.
    for edge in boundaries:
        for row in timeline["video"]:
            start, end = map(Fraction, row["source_seconds"])
            if start <= edge <= end and row["kind"] not in {"hold", "cut"}:
                time = Fraction(row["output_seconds"][0]) + (edge - start) / Fraction(row["rate"])
                add(math.ceil(time * comp["fps"]) + intro, 3, "scene_boundary")
                break
    add(intro, 3, "content_beginning")
    add(intro + comp["content_frames"] - 1, 3, "content_ending")
    return sorted(((index, sorted(reasons), priority) for index, (priority, reasons) in targets.items()),
                  key=lambda row: (row[2], row[0]))


def evidence(output, directory, plan, comp, timeline, scenes, report, policy, log):
    choices = candidates(comp, timeline, scenes, report)
    maximum = min(plan["config"]["max_review_frames"], policy["max_review_frames"])
    selected = sorted(choices[:maximum])
    reasons = {frame: labels for frame, labels, _ in choices}
    omitted = [{"frame": frame, "reason": "frame_budget"} for frame, _, _ in choices[maximum:]]
    images = []
    total_bytes = 0
    expression = "+".join(f"eq(n,{frame})" for frame, _, _ in selected)
    scale = min(1, math.sqrt(policy["max_review_pixels"] / (plan["width"] * plan["height"])))
    width = max(1, math.floor(plan["width"] * scale))
    height = max(1, math.floor(plan["height"] * scale))
    before = directory / "review-frames"
    before.mkdir()
    with tempfile.TemporaryFile() as data:
        bounded_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i", str(output),
                        "-an", "-vf", f"select='{expression}',scale={width}:{height}",
                        "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-c:v", "png", "-threads", "1",
                        "-f", "image2pipe", "-"], plan["config"]["timeout_seconds"], log, data,
                       maximum * (3 * width * height + 65536))
        offsets = {}
        for frame, _, _ in selected:
            offset = data.tell()
            image = io.BytesIO()
            media.write_png(data, image)
            offsets[frame] = (offset, data.tell() - offset)
        if data.read(1):
            raise AnalysisError("Evidence extraction returned unexpected frames.")
        for frame, _, _ in choices[:maximum]:
            offset, size = offsets[frame]
            if total_bytes + size > policy["max_review_bytes"]:
                omitted.append({"frame": frame, "reason": "byte_budget"})
                continue
            data.seek(offset)
            content = data.read(size)
            if len(content) != size:
                raise AnalysisError("Evidence image changed during extraction.")
            name = f"frame-{frame:08d}"
            path = before / f"{name}.png"
            with path.open("xb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            sha, size = media.file_hash(path, policy["max_review_bytes"])
            total_bytes += size
            images.append({"id": name, "frame": frame, "seconds": str(Fraction(frame, plan["fps"])),
                           "bytes": size, "sha256": sha, "reasons": reasons[frame]})
    media.sync_directory(before)
    return {"version": 1, "preview_sha256": report["preview_sha256"], "images": sorted(images, key=lambda row: row["frame"]), "image_bytes": total_bytes,
            "candidate_count": len(choices), "omitted": sorted(omitted, key=lambda row: row["frame"])}
