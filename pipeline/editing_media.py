"""Materialize the validated output grid as deterministic, local render assets."""

import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
from bisect import bisect_left, bisect_right
from fractions import Fraction
from pathlib import Path

from pipeline import media_analysis as media
from pipeline.media_analysis import AnalysisError
from pipeline.timeline_engine import US
from pipeline.voice_production import MAX_AUDIO_BYTES

MAX_FRAMES = 1_800_000
MAX_PNG_BYTES = 128 * 1024**2
MAX_FRAME_BYTES = 32 * 1024**3
MAX_INDEX_BYTES = 256 * 1024**2
BOOKENDS = {"intro": "intro.mp4", "outro": "outro.mp4"}
TOP_FILE_LIMITS = {**dict.fromkeys(BOOKENDS.values(), media.MAX_SOURCE_BYTES), "logo.png": MAX_PNG_BYTES}
LOCAL_MP4 = ["-protocol_whitelist", "file", "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2"]
ENTRY = re.compile(r"(frames/[0-9]+\.png|audio/[0-9]+\.wav|logo\.png|intro\.mp4|outro\.mp4)\t([a-f0-9]{64})\t([^\t\n]+)\n")


def source_times(timeline, *, keyframes=False):
    """Sample the P4 mapping on its output grid without rounding the source clock."""
    fps = timeline["config"]["fps"]
    for row in timeline["video"]:
        if row["kind"] == "hold":
            point = Fraction(row["evidence"]["hold_frame_seconds"])
            for _ in range(*row["frames"]):
                yield (point, True) if keyframes else point
        else:
            source = Fraction(row["source_seconds"][0])
            output = Fraction(row["output_seconds"][0])
            rate = Fraction(row["rate"])
            for frame in range(*row["frames"]):
                point = source + (Fraction(frame, fps) - output) * rate
                yield (point, False) if keyframes else point


def presentation_frames(timeline, log):
    source = timeline["source"]
    cmd = ["ffprobe", "-v", "error", *media.LOCAL_INPUT, "-select_streams", str(source["stream_index"]),
           "-show_entries", "frame=best_effort_timestamp", "-of", "csv=p=0", source["path"]]
    # Spool the clock to disk so normal long recordings need no large subprocess buffers.
    with tempfile.TemporaryFile() as clock:
        subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=clock, stderr=log, check=True,
                       timeout=timeline["config"]["timeout_seconds"])
        clock.seek(0)
        ticks = []
        for line in clock:
            first = line.split(b",", 1)[0].strip()
            if not first:
                continue
            try:
                ticks.append(int(first))
            except ValueError as exc:
                raise AnalysisError("Source contains a frame without an exact presentation timestamp") from exc
            if len(ticks) > MAX_FRAMES:
                raise AnalysisError("Source frame count exceeds the P5 safety limit")
    if not ticks or ticks[0] != source["start_pts"] or any(a >= b for a, b in zip(ticks, ticks[1:])):
        raise AnalysisError("Source presentation timestamps must begin at the validated origin and strictly increase")
    unit = Fraction(source["time_base"])
    if (ticks[-1] - ticks[0]) * unit > Fraction(source["duration_seconds"]):
        raise AnalysisError("A source frame falls outside the validated video duration")
    return ticks, unit


def frame_selection(timeline, ticks, unit):
    start = ticks[0]
    # MP4 can expose a frame exactly at the exclusive end. Count it in decoding but never select it.
    end = bisect_left(ticks, start + Fraction(timeline["source"]["duration_seconds"]) / unit)
    for time, hold in source_times(timeline, keyframes=True):
        index = bisect_right(ticks, time / unit + start, hi=end) - 1
        if hold:
            candidates = [n for n in (index, index + 1) if 0 <= n < end]
            index = min(candidates, key=lambda n: abs((ticks[n] - start) * unit - time))
            if abs((ticks[index] - start) * unit - time) > Fraction(1, US):
                raise AnalysisError("Approved hold does not match a decoded source frame")
        if index < 0:
            raise AnalysisError("Mapped source time precedes the first frame")
        yield index, (ticks[index] - start) * unit


def local_file(path, parent):
    if path.is_symlink() or not path.is_file() or path.resolve().parent != parent:
        raise AnalysisError(f"Asset must be a regular file within its authorized directory: {path.name}")
    return path


def inspect_bookend(path, fps, timeout, log):
    checksum, _ = media.file_hash(path, media.MAX_SOURCE_BYTES)
    raw, _ = media.command(["ffprobe", "-v", "error", *LOCAL_MP4, "-show_entries",
                            "stream=codec_type,codec_name,start_pts,duration_ts,time_base",
                            "-of", "json", str(path)], timeout, log)
    streams = json.loads(raw)["streams"]
    by_type = {stream["codec_type"]: stream for stream in streams}
    if (len(streams) != 2 or set(by_type) != {"video", "audio"}
            or by_type["video"]["codec_name"] != "h264" or by_type["audio"]["codec_name"] != "aac"):
        raise AnalysisError(f"{path.name} must contain one H.264 video and one AAC audio track")

    def duration(kind):
        track = by_type[kind]
        if track.get("start_pts") != 0 or track.get("duration_ts", 0) <= 0:
            raise AnalysisError(f"{path.name} needs a zero-based {kind} track with a positive duration")
        return track["duration_ts"] * Fraction(track["time_base"])

    video, audio = duration("video"), duration("audio")
    frames = math.ceil(video * fps)
    if audio > Fraction(frames, fps):
        raise AnalysisError(f"{path.name} audio extends beyond its video frame window")
    return {"asset": path.name, "sha256": checksum, "duration_frames": frames,
            "video_seconds": str(video), "audio_seconds": str(audio)}


def copy_asset(source, target, checksum, limit):
    with source.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)
        dst.flush()
        os.fsync(dst.fileno())
    if media.file_hash(target, limit)[0] != checksum:
        raise AnalysisError("Asset changed during staging")


class BoundedImage(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_PNG_BYTES:
            raise AnalysisError("A decoded frame exceeds the P5 image size limit")
        return super().write(data)


def dimensions(data):
    if data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"IHDR":
        raise AnalysisError("Expected a PNG image")
    size = [int.from_bytes(data[offset:offset + 4], "big") for offset in (16, 20)]
    if any(not 1 <= side <= 8192 for side in size):
        raise AnalysisError("PNG dimensions exceed the supported range")
    return size


def stage_frames(folder, index, timeline, log):
    ticks, unit = presentation_frames(timeline, log)
    selections = iter(enumerate(frame_selection(timeline, ticks, unit)))
    pending = next(selections, None)
    ffmpeg = media.ffmpeg(timeline["source"]["path"], timeline["source"]["stream_index"])
    cmd = [*ffmpeg, "-loglevel", "error", "-vf", "scale=w='round(iw*sar)':h=ih,setsar=1,format=rgb24",
           "-fps_mode", "passthrough", "-threads:v", "1", "-c:v", "png", "-f", "image2pipe", "-"]
    source_size = None
    total_bytes = 0
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log) as process:
        # Full-frame PNG staging scales with the decoded recording, independently of P4 probe timeouts.
        timeout = max(timeline["config"]["timeout_seconds"], min(7200, math.ceil(len(ticks) / 10)))
        timer = threading.Timer(timeout, process.kill)
        timer.start()
        try:
            for number in range(len(ticks)):
                data = BoundedImage()
                media.write_png(process.stdout, data)
                if pending is None or pending[1][0] != number:
                    continue
                png = data.getvalue()
                size = dimensions(png)
                if source_size is not None and size != source_size:
                    raise AnalysisError("Variable source dimensions cannot share a single evidence coordinate space")
                source_size = size
                total_bytes += len(png)
                if total_bytes > MAX_FRAME_BYTES:
                    raise AnalysisError("P5 staged frames exceed the disk budget")
                checksum = hashlib.sha256(png).hexdigest()
                first_file = None
                while pending is not None and pending[1][0] == number:
                    frame, (_, pts) = pending
                    path = folder / f"{frame}.png"
                    if first_file is None:
                        with path.open("xb") as stream:
                            stream.write(png)
                            stream.flush()
                            os.fsync(stream.fileno())
                        first_file = path
                    else:
                        os.link(first_file, path)
                    index.write(f"frames/{frame}.png\t{checksum}\t{pts}\n")
                    pending = next(selections, None)
            if process.stdout.read(1) or process.wait() or pending is not None or source_size is None:
                raise AnalysisError("Decoded frames do not match the verified presentation clock")
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
    return source_size


def stage_assets(directory, timeline, logo, log, bookends=None):
    assets = directory / "assets"
    frames, audio = (assets / name for name in ("frames", "audio"))
    frames.mkdir(parents=True)
    audio.mkdir()
    with (directory / "assets.tsv").open("x", encoding="ascii") as index:
        source_size = stage_frames(frames, index, timeline, log)
        for number, row in enumerate(timeline["narration"]):
            name = f"audio/{number}.wav"
            copy_asset(Path(row["path"]), assets / name, row["sha256"], MAX_AUDIO_BYTES)
            index.write(f"{name}\t{row['sha256']}\t-\n")
        if logo:
            logo_path = assets / "logo.png"
            copy_asset(logo[0], logo_path, logo[1], MAX_PNG_BYTES)
            _, errors = media.command(["ffmpeg", "-nostdin", "-v", "error", "-xerror",
                                       "-protocol_whitelist", "file,pipe", "-format_whitelist", "png_pipe", "-f", "png_pipe", "-i", str(logo_path), "-frames:v", "1", "-f", "null", "-"],
                                      timeline["config"]["timeout_seconds"], log)
            if errors:
                raise AnalysisError("Brand logo is not a valid PNG")
            index.write(f"logo.png\t{logo[1]}\t-\n")
        for path, clip in (bookends or {}).values():
            copy_asset(path, assets / clip["asset"], clip["sha256"], media.MAX_SOURCE_BYTES)
            index.write(f"{clip['asset']}\t{clip['sha256']}\t-\n")
        index.flush()
        os.fsync(index.fileno())
    for path in (frames, audio, assets, directory):
        media.sync_directory(path)
    return source_size, media.file_hash(directory / "assets.tsv", MAX_INDEX_BYTES)[0]


def verify_assets(directory, composition):
    assets = directory / "assets"
    for path in (assets, assets / "frames", assets / "audio"):
        if path.is_symlink() or not path.is_dir():
            raise AnalysisError("Missing or unsafe render asset directory")
    index = local_file(directory / "assets.tsv", directory)
    if media.file_hash(index, MAX_INDEX_BYTES)[0] != composition["assets_sha256"]:
        raise AnalysisError("Render asset manifest checksum differs")
    fixed = {row["asset"]: row["sha256"] for row in composition["narration"]}
    for slot, clip in composition.get("bookends", {}).items():
        if BOOKENDS.get(slot) != clip["asset"]:
            raise AnalysisError("Unexpected bookend asset name")
        fixed[clip["asset"]] = clip["sha256"]
    if composition["branding"]["logo_sha256"]:
        fixed["logo.png"] = composition["branding"]["logo_sha256"]
    top_files = {name for name in fixed if "/" not in name}
    if {p.name for p in assets.iterdir()} != {"frames", "audio"} | top_files:
        raise AnalysisError("Unexpected files in render asset root")
    if {p.name for p in (assets / "audio").iterdir()} != {Path(name).name for name in fixed if name.startswith("audio/")}:
        raise AnalysisError("Unexpected render audio files")
    checked = {}
    last_pts = None
    next_frame = 0
    with index.open(encoding="ascii") as stream:
        for line in stream:
            match = ENTRY.fullmatch(line)
            if not match:
                raise AnalysisError("Malformed or unsafe render asset manifest")
            name, checksum, stamp = match.groups()
            path = assets / name
            local_file(path, path.parent)
            if name.startswith("frames/"):
                if name != f"frames/{next_frame}.png":
                    raise AnalysisError("Render frame assets do not cover the validated grid")
                pts = Fraction(stamp)
                if pts < 0 or pts >= Fraction(composition["source_duration"]) or (last_pts is not None and pts < last_pts):
                    raise AnalysisError("Mapped frame timestamps are invalid or out of order")
                last_pts = pts
                next_frame += 1
            elif stamp != "-" or fixed.pop(name, None) != checksum:
                raise AnalysisError("Render audio or branding no longer matches approved inputs")
            stat = path.stat()
            inode = (stat.st_dev, stat.st_ino)
            if inode not in checked:
                limit = MAX_AUDIO_BYTES if name.startswith("audio/") else TOP_FILE_LIMITS.get(name, MAX_PNG_BYTES)
                checked[inode] = media.file_hash(path, limit)[0]
            if checked[inode] != checksum:
                raise AnalysisError(f"Render asset checksum differs: {name}")
    if (fixed or next_frame != composition["content_frames"]
            or sum(1 for _ in (assets / "frames").iterdir()) != next_frame):
        raise AnalysisError("Render assets are incomplete or contain unlisted files")
