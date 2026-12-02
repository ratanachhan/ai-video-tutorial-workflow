"""Materialize the validated output grid as deterministic, local render assets."""

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from bisect import bisect_right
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
ENTRY = re.compile(r"(frames/[0-9]+\.png|audio/[0-9]+\.wav|logo\.png|intro\.mp4|outro\.mp4)\t([a-f0-9]{64})\t([^\t\n]+)\n")
MAX_BOOKEND_BYTES = 1024**3
MAX_BOOKEND_SECONDS = 600
BOOKEND_INPUT = ["-protocol_whitelist", "file", "-format_whitelist", "mov", "-f", "mov"]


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
    if (ticks[-1] - ticks[0]) * unit >= Fraction(source["duration_seconds"]):
        raise AnalysisError("A source frame falls outside the validated video duration")
    return ticks, unit


def frame_selection(timeline, ticks, unit):
    start = ticks[0]
    for time, hold in source_times(timeline, keyframes=True):
        index = bisect_right(ticks, time / unit + start) - 1
        if hold:
            candidates = [n for n in (index, index + 1) if 0 <= n < len(ticks)]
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


def inspect_bookend(path, fps):
    """Conservative original-media contract: local, zero-origin, CFR H.264/AAC MP4.

    No implicit trimming, resampling of frame rate, or replacement of audio is allowed.
    """
    checksum, size = media.file_hash(path, MAX_BOOKEND_BYTES)
    with tempfile.TemporaryFile() as log:
        raw, errors = media.command(["ffprobe", "-v", "error", *BOOKEND_INPUT,
                                     "-show_streams", "-show_format", "-of", "json", str(path)], 120, log)
        if errors:
            raise AnalysisError("Cannot inspect the original bookend")
        streams = json.loads(raw)["streams"]
        videos = [row for row in streams if row["codec_type"] == "video"]
        audios = [row for row in streams if row["codec_type"] == "audio"]
        if len(streams) != 2 or len(videos) != 1 or len(audios) != 1:
            raise AnalysisError("Bookends require exactly one video and one original audio stream")
        video, audio = videos[0], audios[0]
        if (video["codec_name"] != "h264" or audio["codec_name"] != "aac"
                or Fraction(video["avg_frame_rate"]) != fps or Fraction(video["r_frame_rate"]) != fps
                or video.get("start_pts") != 0 or audio.get("start_pts") != 0
                or video.get("sample_aspect_ratio") not in ("1:1", None, "N/A")
                or video.get("disposition", {}).get("attached_pic")
                or any(row.get("rotation", 0) for row in video.get("side_data_list", []))
                or "rotate" in video.get("tags", {})):
            raise AnalysisError("Bookend requires zero-origin, unrotated square-pixel H.264/AAC at the project FPS")
        width, height = video["width"], video["height"]
        if not all(type(v) is int and 2 <= v <= 8192 for v in (width, height)):
            raise AnalysisError("Bookend dimensions exceed supported limits")
        duration = Fraction(video["duration_ts"]) * Fraction(video["time_base"])
        count = duration * fps
        if duration <= 0 or duration > MAX_BOOKEND_SECONDS or count.denominator != 1:
            raise AnalysisError("Bookend duration must be an exact positive frame count within 600 seconds")
        audio_duration = Fraction(audio["duration_ts"]) * Fraction(audio["time_base"])
        if audio_duration <= 0 or abs(audio_duration - duration) > Fraction(1, fps):
            raise AnalysisError("Bookend audio/video duration mismatch exceeds one frame; review the source")
        raw, errors = media.command(["ffprobe", "-v", "error", *BOOKEND_INPUT, "-select_streams", "v:0",
                                     "-show_entries", "frame=best_effort_timestamp", "-of", "csv=p=0", str(path)], 120, log)
        ticks = [int(line.split(b",", 1)[0]) for line in raw.splitlines() if line.split(b",", 1)[0].strip()]
        if errors or len(ticks) != int(count) or any(
                Fraction(tick) * Fraction(video["time_base"]) != Fraction(i, fps) for i, tick in enumerate(ticks)):
            raise AnalysisError("Bookend decoded presentation clock is not exact CFR")
        _, errors = media.command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *BOOKEND_INPUT, "-i", str(path),
                                   "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"], 120, log)
        if errors:
            raise AnalysisError("Bookend contains undecodable media")
    if media.file_hash(path, MAX_BOOKEND_BYTES) != (checksum, size):
        raise AnalysisError("Bookend changed during validation")
    return {"asset": path.name, "sha256": checksum, "bytes": size, "frames": int(count),
            "source_size": [width, height], "audio_duration": str(audio_duration),
            "audio_policy": "original_unmixed", "video_policy": "contain_no_overlays"}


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
        timer = threading.Timer(timeline["config"]["timeout_seconds"], process.kill)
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


def stage_assets(directory, timeline, logo, log, *, bookends=None, config_dir=None):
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
        for clip in (bookends or {}).values():
            name = clip["asset"]
            original = local_file(config_dir / name, config_dir)
            copy_asset(original, assets / name, clip["sha256"], MAX_BOOKEND_BYTES)
            index.write(f"{name}\t{clip['sha256']}\t-\n")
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
    if composition["branding"]["logo_sha256"]:
        fixed["logo.png"] = composition["branding"]["logo_sha256"]
    for role, clip in composition["branding"].get("bookends", {}).items():
        if role not in {"intro", "outro"} or clip["asset"] != f"{role}.mp4":
            raise AnalysisError("Invalid original clip asset name")
        fixed[clip["asset"]] = clip["sha256"]
    if {p.name for p in assets.iterdir()} != {"frames", "audio"} | {name for name in fixed if "/" not in name}:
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
                limit = (MAX_AUDIO_BYTES if name.startswith("audio/") else
                         MAX_BOOKEND_BYTES if name.endswith(".mp4") else MAX_PNG_BYTES)
                checked[inode] = media.file_hash(path, limit)[0]
            if checked[inode] != checksum:
                raise AnalysisError(f"Render asset checksum differs: {name}")
    if (fixed or next_frame != composition["content_frames"]
            or sum(1 for _ in (assets / "frames").iterdir()) != next_frame):
        raise AnalysisError("Render assets are incomplete or contain unlisted files")
