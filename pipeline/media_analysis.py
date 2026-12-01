"""Local P1 inspection and bounded visual evidence for an existing recording."""

import argparse
import hashlib
import json
import os
import struct
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from fractions import Fraction
from pathlib import Path

from pipeline.contracts import digest

ROOT = Path(__file__).resolve().parents[1]
ALGORITHM = "media-analysis-v1"
FORMATS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts"
MAX_SOURCE_BYTES = 16 * 1024**3
MAX_DURATION_SECONDS = 4 * 60 * 60
MAX_ARTIFACT_BYTES = 128 * 1024**2
MAX_COMMAND_BYTES = 2 * 1024**2
MAX_JSON_BYTES = 64 * 1024
MAX_CHANGES = 1024
MICROSECONDS = 1_000_000
SHOWINFO_PTS = re.compile(rb"Parsed_showinfo_[^\n]+?\bn:\s*\d+\s+pts:\s*(-?\d+)")
LOCAL_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", FORMATS]


class AnalysisError(Exception):
    """Media or analysis failure safe to report at the CLI."""


def read_json(path):
    if path.is_symlink() or not path.is_file():
        raise AnalysisError(f"Expected a regular JSON file: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(MAX_JSON_BYTES + 1)
    if len(data) > MAX_JSON_BYTES:
        raise AnalysisError(f"JSON size limit exceeded: {path.name}")
    return json.loads(data)


def write_json(path, value):
    data = (json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    if len(data) > MAX_JSON_BYTES:
        raise AnalysisError(f"JSON size limit exceeded: {path.name}")
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def file_hash(path, max_bytes):
    checksum = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(block)
            if size > max_bytes:
                raise AnalysisError(f"File size limit exceeded: {path.name}")
            checksum.update(block)
    return checksum.hexdigest(), size


def command(args, timeout, log, stdout_file=None):
    """Drain both pipes, with limits on elapsed time and captured bytes."""
    env = {**os.environ, "LC_ALL": "C", "AV_LOG_FORCE_NOCOLOR": "1"}
    env.pop("FFREPORT", None)
    log.write(("\n" + json.dumps(args) + "\n").encode())
    overflow = threading.Event()

    write_errors = []

    def drain(pipe, output, destination=None):
        limit = MAX_ARTIFACT_BYTES if destination else MAX_COMMAND_BYTES
        try:
            with pipe:
                for block in iter(lambda: pipe.read1(8192), b""):
                    if len(block) > limit:
                        overflow.set()
                        process.kill()
                        return
                    limit -= len(block)
                    if destination:
                        destination.write(block)
                    else:
                        output.extend(block)
        except OSError as exc:
            write_errors.append(exc)
            process.kill()

    outputs = (bytearray(), bytearray())
    try:
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env) as process:
            readers = [
                threading.Thread(target=drain, args=(process.stdout, outputs[0], stdout_file)),
                threading.Thread(target=drain, args=(process.stderr, outputs[1])),
            ]
            for reader in readers:
                reader.start()
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                raise AnalysisError(f"{Path(args[0]).name} timed out after {timeout} seconds") from exc
            finally:
                for reader in readers:
                    reader.join()
                for output in outputs:
                    log.write(output)
                log.flush()
    except OSError as exc:
        raise AnalysisError(f"Cannot run {Path(args[0]).name}: {exc.strerror}") from exc
    if write_errors:
        raise AnalysisError(f"Unable to capture tool output: {write_errors[0].strerror}")
    if overflow.is_set():
        raise AnalysisError(f"{Path(args[0]).name} command output exceeded its size limit")
    error = bytes(outputs[1])
    decode_error = "-i" in args and re.search(rb"\[(?:error|fatal|panic)\]", error)
    if process.returncode or decode_error:
        executable = Path(args[0]).name
        if b"not on whitelist" in error or b"not on the whitelist" in error:
            raise AnalysisError("Unsupported recording container or local file protocol")
        if "-i" in args:
            raise AnalysisError(f"{executable} reported a recording decode or processing error")
        if executable == "ffprobe" and "-show_format" in args:
            raise AnalysisError("Invalid or corrupted recording header")
        raise AnalysisError(f"{executable} failed (exit {process.returncode})")
    return tuple(bytes(output) for output in outputs)


def load_config(path):
    production = read_json(ROOT / "config" / "production.json")
    config = {
        "max_frames": production["max_analysis_frames"],
        "scene_threshold": 0.25,
        "min_gap_seconds": 0.75,
        "temporal_interval_seconds": 15,
        "timeout_seconds": 180,
    }
    overrides = read_json(path) if path else {}
    if not isinstance(overrides, dict) or overrides.keys() - config.keys():
        raise AnalysisError("Analysis config must be an object with only documented settings")
    config.update(overrides)
    bounds = {
        "max_frames": (1, 24, (int,)),
        "scene_threshold": (0, 1, (int, float)),
        "min_gap_seconds": (0.001, 60, (int, float)),
        "temporal_interval_seconds": (0.25, 3600, (int, float)),
        "timeout_seconds": (1, 1800, (int,)),
    }
    for field, (minimum, maximum, types) in bounds.items():
        value = config[field]
        if type(value) not in types or not minimum <= value <= maximum:
            raise AnalysisError(f"Invalid {field}; expected {minimum}–{maximum}")
        if float in types:
            config[field] = float(value)
    return config


def inspect(source, fingerprint, timeout, log):
    stdout, stderr = command([
        "ffprobe", "-v", "error", *LOCAL_INPUT, "-show_format", "-show_streams",
        "-show_entries", "format=format_name,duration:stream=index,codec_type,codec_name,"
        "width,height,avg_frame_rate,r_frame_rate,sample_rate,duration:stream_disposition=attached_pic",
        "-of", "json", str(source),
    ], timeout, log)
    if stderr:
        raise AnalysisError("FFprobe detected invalid or corrupted recording metadata")
    try:
        result = json.loads(stdout)
        streams = result["streams"]
        video = next(s for s in streams if s["codec_type"] == "video"
                     and not s.get("disposition", {}).get("attached_pic"))
        audio = next((s for s in streams if s["codec_type"] == "audio"), None)
        container = result["format"]
        video_duration = video.get("duration")
        duration = float(container["duration"] if video_duration in (None, "N/A", "") else video_duration)
        try:
            rate = Fraction(video.get("avg_frame_rate") or "0")
        except (ValueError, ZeroDivisionError):
            rate = Fraction(0)
        rate = rate if rate > 0 else Fraction(video["r_frame_rate"])
        width, height = video["width"], video["height"]
        if not (0 < duration <= MAX_DURATION_SECONDS and rate > 0 and
                0 < width <= 8192 and 0 < height <= 8192 and
                video["codec_name"] not in ("", "unknown")):
            raise ValueError("invalid or unsupported video dimensions, frame rate, codec or duration")
        audio_info = None
        if audio is not None:
            sample_rate = int(audio["sample_rate"])
            if sample_rate <= 0 or audio["codec_name"] in ("", "unknown"):
                raise ValueError("invalid audio codec or sample rate")
            audio_info = {"codec": audio["codec_name"], "sample_rate_hz": sample_rate}
        media = {
            "version": 1,
            "source_sha256": fingerprint[0],
            "size_bytes": fingerprint[1],
            "duration_seconds": duration,
            "container_format": container["format_name"],
            "video": {"codec": video["codec_name"], "width": width, "height": height,
                      "frame_rate": f"{rate.numerator}/{rate.denominator}"},
            "has_audio": audio is not None,
            "audio": audio_info,
        }
        return media, int(video["index"])
    except (KeyError, StopIteration, TypeError, ValueError, ZeroDivisionError) as exc:
        raise AnalysisError("Invalid or unsupported recording metadata (requires a timed video stream)") from exc


def ffmpeg(source, stream_index):
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "repeat+level+info",
        "-xerror", "-err_detect", "explode", "-threads", "1", "-filter_threads", "1",
        "-copyts", "-start_at_zero", *LOCAL_INPUT, "-i", str(source),
        "-map", f"0:{stream_index}", "-an", "-sn", "-dn",
    ]


def timestamps(stderr):
    return [int(match) for match in SHOWINFO_PTS.findall(stderr)]


def detect_changes(source, stream_index, config, log):
    # Limit showinfo output while decoding the complete video stream for errors.
    select = f"select='gt(scene,{config['scene_threshold']})*lt(selected_n,{MAX_CHANGES})'"
    _, stderr = command([
        *ffmpeg(source, stream_index), "-vf",
        f"scale=160:90,format=yuv420p,settb=1/{MICROSECONDS},{select},showinfo=checksum=0",
        "-fps_mode", "passthrough", "-f", "null", "-",
    ], config["timeout_seconds"], log)
    return sorted({timestamp for timestamp in timestamps(stderr) if timestamp >= 0})


def sample_targets(media, changes, config):
    duration = round(media["duration_seconds"] * MICROSECONDS)
    period = round(MICROSECONDS / Fraction(media["video"]["frame_rate"]))
    end = max(0, duration - max(period, duration // 20))
    limit = config["max_frames"]
    gap = round(config["min_gap_seconds"] * MICROSECONDS)
    anchors = [(0, "beginning"), (end, "ending"), (min(duration // 2, end), "middle")]
    if limit == 2:
        anchors = anchors[:2]
    elif limit == 1:
        anchors = anchors[:1]
    targets = {}
    for timestamp, reason in anchors:
        targets.setdefault(timestamp, reason)

    filtered = []
    for timestamp in changes:
        if 0 <= timestamp <= end and (not filtered or timestamp - filtered[-1] >= gap):
            filtered.append(timestamp)
    visual = [t for t in filtered if all(abs(t - anchor) >= gap for anchor in targets)]
    slots = limit - len(targets)
    if slots and len(visual) > slots:
        # Spread selected visual changes across the recording when over budget.
        picked = [visual[(2 * i + 1) * len(visual) // (2 * slots)] for i in range(slots)]
    else:
        picked = visual[:slots]
    targets.update((t, "visual_change") for t in picked)

    interval = round(config["temporal_interval_seconds"] * MICROSECONDS)
    temporal = []
    for timestamp in range(interval, end, interval):
        if (not temporal or timestamp - temporal[-1] >= gap) and all(
                abs(timestamp - existing) >= gap for existing in targets):
            temporal.append(timestamp)
    slots = min(len(temporal), limit - len(targets))
    for i in range(slots):
        timestamp = temporal[(2 * i + 1) * len(temporal) // (2 * slots)]
        targets[timestamp] = "temporal"
    limitations = ["sampled_visual_evidence_only"]
    if len({timestamp for timestamp, _ in anchors}) < len(anchors):
        limitations.append("representative_targets_coincide")
    if len(changes) >= MAX_CHANGES:
        limitations.append("visual_candidate_limit_reached")
    if len(targets) == limit:
        limitations.append("frame_budget_reached")
    if len(visual) > len(picked):
        limitations.append("visual_candidates_omitted_for_budget")
    return sorted(targets.items()), limitations


def write_png(capture, output):
    """Copy one image from FFmpeg's bounded PNG stream."""
    signature = b"\x89PNG\r\n\x1a\n"
    if capture.read(len(signature)) != signature:
        raise AnalysisError("Missing or malformed PNG in extracted evidence")
    output.write(signature)
    while True:
        header = capture.read(8)
        if len(header) != 8:
            raise AnalysisError("Truncated PNG in extracted evidence")
        length, chunk_type = struct.unpack(">I4s", header)
        if length > MAX_ARTIFACT_BYTES or (chunk_type == b"IEND" and length):
            raise AnalysisError("Invalid PNG chunk length")
        output.write(header)
        remaining = length + 4  # Chunk data and CRC.
        while remaining:
            block = capture.read(min(remaining, 64 * 1024))
            if not block:
                raise AnalysisError("Truncated PNG in extracted evidence")
            output.write(block)
            remaining -= len(block)
        if chunk_type == b"IEND":
            return


def extract(source, stream_index, targets, directory, config, log):
    checks = [f"gte(pts,{t})*(isnan(prev_selected_pts)+lt(prev_selected_pts,{t}))"
              for t, _ in targets]
    select = "+".join(checks)
    with tempfile.TemporaryFile(dir=directory) as capture:
        _, stderr = command([
            *ffmpeg(source, stream_index), "-vf",
            f"settb=1/{MICROSECONDS},select='{select}',"
            "scale='min(iw,3840)':'min(ih,2160)':force_original_aspect_ratio=decrease,"
            "format=rgb24,showinfo=checksum=0",
            "-fps_mode", "passthrough", "-frames:v", str(len(targets)), "-c:v", "png",
            "-threads", "1", "-f", "image2pipe", "-",
        ], config["timeout_seconds"], log, stdout_file=capture)
        pts = timestamps(stderr)
        if not 1 <= len(pts) <= len(targets) or pts != sorted(set(pts)):
            raise AnalysisError("Could not identify unique decoded frame timestamps")
        capture.seek(0)
        frames = []
        target_index = 0
        for timestamp in pts:
            reasons = []
            while target_index < len(targets) and targets[target_index][0] <= timestamp:
                reasons.append(targets[target_index][1])
                target_index += 1
            if not reasons:
                raise AnalysisError("Extracted a frame outside the requested targets")
            frame_id = f"frame-{timestamp:012d}"
            filename = frame_id + ".png"
            path = directory / filename
            with path.open("xb") as output:
                write_png(capture, output)
            checksum, size = file_hash(path, MAX_ARTIFACT_BYTES)
            frames.append({"id": frame_id, "file": filename, "timestamp_us": timestamp,
                           "reasons": list(dict.fromkeys(reasons)), "sha256": checksum, "size_bytes": size})
        if capture.read(1):
            raise AnalysisError("More PNGs were extracted than timestamped")
    return frames


def cache_lookup(project, pointer, binding, key):
    """Treat invalid or incomplete cache entries as misses."""
    try:
        index = read_json(pointer)
        name = index["generation"]
        if not re.fullmatch(r"evidence-[a-f0-9]{32}", name):
            return None
        generation = project / name
        if generation.is_symlink() or not generation.is_dir():
            return None
        for filename in ("media.json", "frame-manifest.json"):
            artifact = generation / filename
            if artifact.is_symlink() or not artifact.is_file():
                return None
            if file_hash(artifact, MAX_JSON_BYTES)[0] != index[filename]:
                return None
        media = read_json(generation / "media.json")
        manifest = read_json(generation / "frame-manifest.json")
        if (manifest["cache_key"] != key or manifest["binding"] != binding or
                media["source_sha256"] != binding["source_sha256"] or
                media["size_bytes"] != binding["source_size_bytes"]):
            return None
        frames = manifest["frames"]
        if not 1 <= len(frames) <= binding["config"]["max_frames"]:
            return None
        remaining = MAX_ARTIFACT_BYTES
        last_timestamp = -1
        for frame in frames:
            stamp = frame["timestamp_us"]
            filename = f"frame-{stamp:012d}.png"
            if stamp <= last_timestamp or frame["file"] != filename or frame["id"] != filename[:-4]:
                return None
            path = generation / filename
            if path.is_symlink() or not path.is_file():
                return None
            checksum, size = file_hash(path, remaining)
            if checksum != frame["sha256"] or size != frame["size_bytes"]:
                return None
            remaining -= size
            last_timestamp = stamp
        return generation, manifest
    except (AnalysisError, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def publish(staged, generation, pointer):
    index_path = staged.parent / "index.json"
    write_json(index_path, {
        "generation": generation.name,
        **{name: file_hash(staged / name, MAX_JSON_BYTES)[0]
           for name in ("media.json", "frame-manifest.json")},
    })
    for image in staged.glob("*.png"):
        with image.open("rb") as stream:
            os.fsync(stream.fileno())
    sync_directory(staged)
    staged.rename(generation)
    sync_directory(generation.parent)
    index_path.replace(pointer)
    sync_directory(generation.parent)


def summarize(generation, manifest, cache_hit):
    return {
        "status": "PASS",
        "cache_hit": cache_hit,
        "cache_key": manifest["cache_key"],
        "media_json": str(generation / "media.json"),
        "frame_manifest_json": str(generation / "frame-manifest.json"),
        "frames_selected": len(manifest["frames"]),
        "frame_limit": manifest["binding"]["config"]["max_frames"],
        "limitations": manifest["limitations"],
    }


def analyze(project_id, source_path, output_dir, config_path=None, force=False):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", project_id):
        raise AnalysisError("Project ID must contain 1–64 letters, digits, underscores or hyphens")
    try:
        source = Path(source_path).resolve(strict=True)
    except FileNotFoundError as exc:
        raise AnalysisError("Source recording does not exist") from exc
    if not source.is_file():
        raise AnalysisError("Source recording must be a regular file")
    initial = source.stat()
    if not 0 < initial.st_size <= MAX_SOURCE_BYTES:
        raise AnalysisError("Source recording is empty or exceeds 16 GiB")
    config = load_config(Path(config_path) if config_path else None)
    root = Path(output_dir).resolve()
    project = root / project_id
    if project.is_symlink() or source.is_relative_to(project):
        raise AnalysisError("Source must be outside the managed output project, which cannot be a symbolic link")
    project.mkdir(mode=0o700, parents=True, exist_ok=True)
    fingerprint = file_hash(source, MAX_SOURCE_BYTES)
    run_id = uuid.uuid4().hex
    log_path = project / f"analysis-{run_id}.log"
    with log_path.open("xb") as log:
        try:
            return analyze_recording(source, initial, fingerprint, config, project, force, run_id, log)
        except AnalysisError as exc:
            raise AnalysisError(f"{exc} (log: {log_path})") from exc


def ensure_source_unchanged(source, initial):
    current = source.stat()
    attributes = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(initial, item) != getattr(current, item) for item in attributes):
        raise AnalysisError("Source changed during analysis; retry after the recording is stable")


def analyze_recording(source, initial, fingerprint, config, project, force, run_id, log):
    tools = {}
    for tool in ("ffmpeg", "ffprobe"):
        output, _ = command([tool, "-version"], config["timeout_seconds"], log)
        tools[tool] = {
            "version": output.split(b"\n", 1)[0].decode("utf-8", errors="replace"),
            "version_output_sha256": hashlib.sha256(output).hexdigest(),
        }

    binding = {"source_sha256": fingerprint[0], "source_size_bytes": fingerprint[1],
               "algorithm": ALGORITHM, "config": config, "tools": tools}
    key = digest(binding)
    pointer = project / f"{key}.json"
    if not force:
        cached = cache_lookup(project, pointer, binding, key)
        if cached:
            ensure_source_unchanged(source, initial)
            return summarize(*cached, cache_hit=True)

    with tempfile.TemporaryDirectory(prefix=".work-", dir=project) as work:
        staged = Path(work) / "evidence"
        staged.mkdir(mode=0o700)
        media, stream_index = inspect(source, fingerprint, config["timeout_seconds"], log)
        changes = detect_changes(source, stream_index, config, log)
        targets, limitations = sample_targets(media, changes, config)
        frames = extract(source, stream_index, targets, staged, config, log)
        if len(frames) < len(targets):
            limitations.append("targets_merged_or_unavailable")
        manifest = {
            "version": 1, "cache_key": key, "binding": binding, "frames": frames,
            "coverage": "sampled", "timestamp_unit": "microseconds",
            "timestamp_origin": "recording_start",
            "visual_candidate_timestamps_us": changes, "targets_selected": len(targets),
            "limitations": limitations,
        }
        write_json(staged / "media.json", media)
        write_json(staged / "frame-manifest.json", manifest)
        ensure_source_unchanged(source, initial)
        generation = project / f"evidence-{run_id}"
        publish(staged, generation, pointer)
    return summarize(generation, manifest, cache_hit=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Project identifier")
    parser.add_argument("--source", required=True, type=Path, help="Local source recording")
    parser.add_argument("--config", type=Path, help="Optional JSON configuration overrides")
    parser.add_argument("--output-dir", type=Path, default=Path("projects"), help="Evidence root")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--reuse-cache", action="store_true", help="Reuse valid evidence (default)")
    cache.add_argument("--force", action="store_true", help="Reanalyze even if cached evidence is valid")
    args = parser.parse_args()
    try:
        result = analyze(args.project, args.source, args.output_dir, args.config, args.force)
    except (AnalysisError, OSError, ValueError, RuntimeError) as exc:
        print(f"Media analysis failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
