"""Deterministic local QA for the P6 preview contract."""

import array
import json
import math
import os
import sys
import tempfile
from fractions import Fraction

from pipeline import editing_media
from pipeline import media_analysis as media
from pipeline.media_analysis import AnalysisError

POLICY = media.ROOT / "config/preview-quality.json"
LOCAL_MP4 = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mov", "-f", "mov"]
THUMB_WIDTH, THUMB_HEIGHT = 32, 18


def finding(key, category, status, expected, actual, correction, stage="P6", frames=None, evidence=(), severity="error"):
    return {"id": key, "category": category, "severity": severity, "status": status,
            "expected": expected, "actual": actual, "evidence": list(evidence), "frames": frames,
            "correction": correction, "return_stage": stage, "blocks_approval": severity == "error" and status == "FAIL"}


def check(rows, key, valid, expected, actual, correction, **options):
    rows.append(finding(key, options.pop("category", "technical"), "PASS" if valid else "FAIL",
                        expected, actual, correction, **options))


def bounded_output(command, timeout, log, target, byte_limit):
    """Use the existing bounded command utility with an explicit file-output ceiling."""
    class Sink:
        def __init__(self):
            self.remaining = byte_limit

        def write(self, data):
            self.remaining -= len(data)
            if self.remaining < 0:
                raise OSError("Decoded output exceeds its expected byte budget")
            target.write(data)

    media.command(command, timeout, log, stdout_file=Sink())
    target.seek(0)


def stream_output(command, timeout, log, target, byte_limit):
    """Bound disk writes for long whole-file decodes, including subprocess errors."""
    import signal
    import subprocess
    import threading

    log.write(("\n" + json.dumps(command) + "\n").encode())
    log.flush()
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log,
                          start_new_session=True) as task:
        def stop():
            try:
                os.killpg(task.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            left = byte_limit
            for block in iter(lambda: task.stdout.read(65536), b""):
                left -= len(block)
                if left < 0:
                    raise AnalysisError("Decoded data exceeds its expected output limit")
                target.write(block)
            if task.wait():
                raise AnalysisError("Decoder failed or timed out. See the local diagnostic log.")
        finally:
            timer.cancel()
            if task.poll() is None:
                stop()
    target.seek(0)


def probe(path, timeout, log):
    raw, errors = media.command(["ffprobe", "-v", "error", *LOCAL_MP4, "-show_entries",
                                "stream=index,codec_type,codec_name,width,height,avg_frame_rate,time_base,"
                                "start_pts,duration_ts,sample_rate,channels:format=format_name,duration",
                                "-of", "json", str(path)], timeout, log)
    if errors:
        raise AnalysisError("FFprobe reported an invalid preview container")
    return json.loads(raw)


def video_qa(rows, path, stream, plan, comp, timeline, policy, log):
    total, fps = plan["frames"], plan["fps"]
    timeout = plan["config"]["timeout_seconds"]
    expected = [plan["width"], plan["height"]]
    actual = [stream.get("width"), stream.get("height")]
    check(rows, "resolution", expected == actual, expected, actual, "Restore the planned preview dimensions.")
    rate = stream.get("avg_frame_rate", "0")
    check(rows, "frame_rate", rate != "0/0" and Fraction(rate) == fps, fps, rate, "Render at the validated timeline FPS.")
    with tempfile.TemporaryFile() as data:
        stream_output(["ffprobe", "-v", "error", *LOCAL_MP4, "-select_streams", "v:0",
                       "-show_entries", "frame=best_effort_timestamp", "-of", "csv=p=0", str(path)],
                      timeout, log, data, 48 * (total + 8))
        unit = Fraction(stream["time_base"])
        count = mismatches = 0
        for line in data:
            field = line.split(b",", 1)[0].strip()
            if not field:
                continue
            if field == b"N/A" or int(field) * unit != Fraction(count, fps):
                mismatches += 1
            count += 1
    check(rows, "frame_count", count == total, total, count, "Render the complete composition.")
    check(rows, "presentation_timestamps", mismatches == 0 and count == total, 0, mismatches,
          "Restore consecutive, zero-origin presentation timestamps.")
    duration = Fraction(stream.get("duration_ts", 0)) * unit
    check(rows, "video_duration", duration == Fraction(total, fps), str(Fraction(total, fps)),
          str(duration), "Restore the planned video duration.")
    holds = []
    for row in timeline["video"]:
        if row["kind"] == "hold":
            a, b = (frame + comp["content_start"] for frame in row["frames"])
            dynamic = any(effect["frames"][0] + comp["content_start"] < b
                          and a < effect["frames"][1] + comp["content_start"] for effect in comp["effects"])
            dynamic |= any(a < end < b for cue in comp["captions"]["segments"] for end in cue["frames"])
            holds.append((a, b, dynamic))
    dark_count = raw_count = 0
    dark_samples = []
    frozen_deltas = [0.0] * len(holds)
    active = 0
    previous = None
    image_size = THUMB_WIDTH * THUMB_HEIGHT
    with tempfile.TemporaryFile() as data:
        stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i", str(path),
                       "-map", "0:v:0", "-an", "-vf", f"scale={THUMB_WIDTH}:{THUMB_HEIGHT},format=gray",
                       "-fps_mode", "passthrough", "-threads", "1", "-f", "rawvideo", "-"],
                      timeout, log, data, image_size * (total + 8))
        while pixels := data.read(image_size):
            if len(pixels) != image_size:
                raise AnalysisError("Incomplete decoded video frame")
            if sum(value <= policy["black_luma"] for value in pixels) / image_size >= policy["black_fraction"]:
                dark_count += 1
                if len(dark_samples) < 16:
                    dark_samples.append([raw_count, raw_count + 1])
            while active < len(holds) and raw_count >= holds[active][1]:
                active += 1
            if active < len(holds):
                start, end, dynamic = holds[active]
                if not dynamic and start < raw_count < end:
                    delta = sum(abs(a - b) for a, b in zip(previous, pixels)) / image_size
                    frozen_deltas[active] = max(frozen_deltas[active], delta)
            previous = pixels
            raw_count += 1
    check(rows, "video_decode", raw_count == total, total, raw_count, "Investigate the video decoder diagnostics.")
    rows.append(finding("black_frames", "indicator", "REVIEW" if dark_count else "PASS", "review intentionally dark frames",
                        {"count": dark_count, "sample_ranges": dark_samples},
                        "Review darkness against branding, source content and planned transitions.",
                        severity="warning", frames=dark_samples[0] if dark_samples else None))
    for i, (start, end, dynamic) in enumerate(holds):
        if dynamic or end - start < 2:
            rows.append(finding(f"hold_{i}", "indicator", "NOT RUN", "static overlay and at least two hold frames", None,
                                "Review the hold visually. The source frame selection is checked separately.",
                                stage="P4", frames=[start, end], severity="info"))
        else:
            check(rows, f"hold_{i}", frozen_deltas[i] <= policy["hold_mean_luma_delta"],
                  policy["hold_mean_luma_delta"], round(frozen_deltas[i], 3), "Restore the approved frame hold.",
                  stage="P4", frames=[start, end])
    return duration


def audio_stats(stream, begin, end):
    stream.seek(begin * 4)
    peak = squared = count = 0
    while begin < end:
        block = stream.read(min(end - begin, 16384) * 4)
        if not block:
            break
        values = array.array("h", block)
        if sys.byteorder != "little":
            values.byteswap()
        for value in values:
            peak = max(peak, abs(value))
            squared += value * value
            count += 1
        begin += len(block) // 4
    return peak, round(math.sqrt(squared / count), 2) if count else 0


def audio_qa(rows, path, stream, plan, comp, policy, video_duration, log, generation=None):
    fps, rate, channels = plan["fps"], policy["sample_rate"], policy["channels"]
    length = round(Fraction(plan["frames"] * rate, fps))
    timeout = plan["config"]["timeout_seconds"]
    if stream is None:
        expected_audio = bool(comp["narration"] or comp.get("branding", {}).get("bookends"))
        check(rows, "audio_stream", not expected_audio, expected_audio, False,
              "Render the approved narration audio.")
        return
    actual_format = [stream.get("codec_name"), stream.get("sample_rate"), stream.get("channels")]
    check(rows, "audio_format", actual_format == ["aac", str(rate), channels], ["aac", str(rate), channels],
          actual_format, "Encode the preview with AAC at the documented sample rate and channel count.")
    duration = Fraction(stream.get("duration_ts", 0)) * Fraction(stream["time_base"])
    tolerance = policy["audio_tail_tolerance_samples"]
    check(rows, "av_duration", abs(duration - video_duration) <= Fraction(tolerance, rate), str(video_duration),
          str(duration), "Align the audio stream length with the video presentation clock.")
    with tempfile.TemporaryFile() as data:
        stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i", str(path), "-map", "0:a:0",
                       "-vn", "-f", "s16le", "-ac", str(channels), "-ar", str(rate), "-"],
                      timeout, log, data, (length + tolerance * 4) * 4)
        samples = os.fstat(data.fileno()).st_size // 4
        check(rows, "audio_decode", abs(samples - length) <= tolerance, length, samples,
              "Render complete, decodable audio including intentional silence.")
        start_pts = stream.get("start_pts")
        check(rows, "audio_origin", start_pts == 0, 0, start_pts, "Align the audio origin with video frame zero.")
        guard = rate * policy["audio_boundary_guard_ms"] // 1000
        silence_windows = [[round(Fraction(a * rate, fps)), round(Fraction(b * rate, fps)), [a, b]]
                           for a, b in comp["silence"]]
        for i, clip in enumerate(comp["narration"]):
            a, b = clip["frames"]
            start = round(Fraction(a * rate, fps))
            end = start + round(Fraction(clip["samples"] * rate, clip["sample_rate"]))
            edge = min(guard, max(0, (end - start - 1) // 4))
            _, rms = audio_stats(data, start + edge, end - edge)
            check(rows, f"narration_{i}", rms >= policy["speech_rms_floor"],
                  {"rms_min": policy["speech_rms_floor"], "sample_window": [start, end]}, {"rms": rms},
                  "Check the approved clip and its P4 placement.", stage="P3", frames=[a, b])
            if end < round(Fraction(b * rate, fps)):
                silence_windows.append([end, round(Fraction(b * rate, fps)), [a, b]])
        for i, (a, b, frame_range) in enumerate(silence_windows):
            if b - a <= 2 * guard:
                rows.append(finding(f"silence_{i}", "technical", "NOT RUN", "larger than codec guard margins",
                                    b - a, "Review adjacent audio windows if necessary.", frames=frame_range,
                                    severity="info"))
                continue
            peak, _ = audio_stats(data, a + guard, b - guard)
            check(rows, f"silence_{i}", peak <= policy["silence_peak"], policy["silence_peak"], peak,
                  "Remove unexpected audio from the intentional silence interval.", stage="P4", frames=frame_range)
        for role, clip in comp.get("branding", {}).get("bookends", {}).items():
            offset = 0 if role == "intro" else comp["content_start"] + comp["content_frames"]
            first = round(Fraction(offset * rate, fps))
            length_clip = round(Fraction(clip["frames"] * rate, fps))
            # Compare the original decoded waveform, not just the presence of audio.
            with tempfile.TemporaryFile() as reference:
                stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i",
                               str(generation / "assets" / clip["asset"]), "-map", "0:a:0", "-vn",
                               "-f", "s16le", "-ac", str(channels), "-ar", str(rate), "-"],
                              timeout, log, reference, (length_clip + rate) * 4)
                available = os.fstat(reference.fileno()).st_size // 4
                end = min(length_clip, available) - guard
                # AAC may have a short tail. Check the interior in one-second windows,
                # and never accept missing or substituted non-silent audio.
                checked = failed = 0
                for start in range(guard, end, rate):
                    count = min(rate, end - start)
                    if count <= 0:
                        break
                    reference.seek(start * 4)
                    data.seek((first + start) * 4)
                    expected = array.array("h", reference.read(count * 4))
                    actual = array.array("h", data.read(count * 4))
                    if sys.byteorder != "little":
                        expected.byteswap()
                        actual.byteswap()
                    if len(expected) != len(actual):
                        failed += 1
                        continue
                    energy = sum(x*x for x in expected)
                    observed = sum(x*x for x in actual)
                    if energy <= len(expected) * policy["speech_rms_floor"]**2:
                        ok = observed <= len(actual) * max(policy["speech_rms_floor"], policy["silence_peak"])**2
                    else:
                        similarity = sum(x*y for x, y in zip(expected, actual)) / math.sqrt(energy * observed) if observed else 0
                        ok = similarity >= .85 and .64 <= observed / energy <= 1.44
                    checked += 1
                    failed += not ok
                check(rows, f"bookend_audio_{role}", checked > 0 and failed == 0,
                      "Original decoded audio similarity >= 0.85 and bounded RMS change",
                      {"windows": checked, "failed": failed}, "Restore the original unmixed clip audio.",
                      stage="P5", frames=[offset, offset + clip["frames"]])
        clipped = 0
        data.seek(0)
        for block in iter(lambda: data.read(65536), b""):
            values = array.array("h", block)
            if sys.byteorder != "little":
                values.byteswap()
            clipped += sum(abs(value) >= policy["clipping_sample"] for value in values)
        rows.append(finding("clipping", "indicator", "REVIEW" if clipped else "PASS", "no near-full-scale samples",
                            clipped, "Check intended peaks and waveform before approving.", stage="P3", severity="warning"))


def mapping_qa(rows, generation, timeline, plan, log):
    ticks, unit = editing_media.presentation_frames(timeline, log)
    mapped = editing_media.frame_selection(timeline, ticks, unit)
    failures = 0
    with (generation / "assets.tsv").open(encoding="ascii") as index:
        for i, (_, expected) in enumerate(mapped):
            name, _, timestamp = index.readline().strip().split("\t")
            if name != f"frames/{i}.png" or Fraction(timestamp) != expected:
                failures += 1
    check(rows, "source_frame_mapping", failures == 0, 0, failures, "Regenerate the P5 assets from approved P4 timing.",
          stage="P5")


def decoded_mapping(rows, path, generation, plan, comp, timeline, policy, log):
    """Compare unobstructed preview samples against the exact staged source bitmaps."""
    intro = comp["content_start"]
    excluded = [effect["frames"] for effect in comp["effects"]]
    probes = set()
    for row in timeline["video"]:
        a, b = row["frames"]
        for frame in (a, (a + b - 1) // 2, b - 1):
            if not any(start <= frame < stop for start, stop in excluded):
                probes.add(frame)
    probes = sorted(probes)
    limit = policy["max_mapping_probes"]
    if len(probes) > limit:
        probes = [probes[i * (len(probes) - 1) // (limit - 1)] for i in range(limit)]
    if not probes:
        rows.append(finding("decoded_source_samples", "indicator", "NOT RUN", "unobstructed source frames", 0,
                            "Review edited frames visually. Exact staged frame mapping is checked separately.",
                            stage="P5", severity="info"))
        return
    band_fraction = (comp["captions"]["band"] if comp["captions"]["segments"] else .10 if comp["fixture"] else 0)
    band = math.floor(plan["height"] * band_fraction + .5)
    available = plan["height"] - band
    width, height = comp["source_size"]
    scale = min(Fraction(plan["width"], width), Fraction(available, height))
    w, h = (int(side * scale) for side in (width, height))
    x = (plan["width"] - w) // 2
    y = (available - h) // 2 + (band if comp["captions"]["position"] == "top" else 0)
    if min(w, h) < 2:
        raise AnalysisError("Source image is too small for a geometric preview mapping check.")
    filter_tail = f"scale={THUMB_WIDTH}:{THUMB_HEIGHT},format=gray"
    expression = "+".join(f"eq(n,{frame + intro})" for frame in probes)
    raw, errors = media.command(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i", str(path),
                                 "-an", "-vf", f"select='{expression}',crop={w}:{h}:{x}:{y}:exact=1,{filter_tail}",
                                 "-fps_mode", "passthrough", "-threads", "1", "-f", "rawvideo", "-"],
                                plan["config"]["timeout_seconds"], log)
    stride = THUMB_WIDTH * THUMB_HEIGHT
    if errors or len(raw) != stride * len(probes):
        raise AnalysisError("Cannot decode each planned source-mapping probe.")
    deltas = []
    for i, frame in enumerate(probes):
        expected, errors = media.command(["ffmpeg", "-nostdin", "-v", "error", "-xerror",
                                          "-protocol_whitelist", "file,pipe", "-f", "png_pipe", "-i",
                                          str(generation / "assets" / "frames" / f"{frame}.png"),
                                          "-an", "-vf", filter_tail, "-threads", "1", "-f", "rawvideo", "-"],
                                         plan["config"]["timeout_seconds"], log)
        if errors or len(expected) != stride:
            raise AnalysisError("Cannot decode the staged PNG for a source-mapping probe.")
        delta = sum(abs(a - b) for a, b in zip(expected, raw[i * stride:(i + 1) * stride])) / stride
        deltas.append({"frame": frame + intro, "mean_luma_delta": round(delta, 3)})
    failed = next((row["frame"] for row in deltas if row["mean_luma_delta"] > policy["source_mean_luma_delta"]), None)
    check(rows, "decoded_source_samples", failed is None, {"maximum_mean_luma_delta": policy["source_mean_luma_delta"]},
          deltas, "Inspect the sampled decoded preview frame and its staged source image.", stage="P6",
          frames=[failed, failed + 1] if failed is not None else None)


def bookend_video_qa(rows, path, generation, plan, comp, policy, log):
    """Compare every small decoded original-clip frame to the corresponding output frame."""
    timeout = plan["config"]["timeout_seconds"]
    stride = THUMB_WIDTH * THUMB_HEIGHT
    for role, clip in comp.get("branding", {}).get("bookends", {}).items():
        start = 0 if role == "intro" else comp["content_start"] + comp["content_frames"]
        stop = start + clip["frames"]
        size = clip["source_size"]
        scale = min(Fraction(plan["width"], size[0]), Fraction(plan["height"], size[1]))
        w, h = (max(2, round(side * scale)) for side in size)
        x, y = (plan["width"] - w) // 2, (plan["height"] - h) // 2
        thumb = f"scale={THUMB_WIDTH}:{THUMB_HEIGHT},format=gray"
        fit = f"scale={w}:{h},pad={plan['width']}:{plan['height']}:{x}:{y}:black,{thumb}"
        with tempfile.TemporaryFile() as expected, tempfile.TemporaryFile() as actual:
            for source, filters, target in (
                    (generation / "assets" / clip["asset"], fit, expected),
                    (path, f"select='between(n,{start},{stop - 1})',{thumb}", actual)):
                stream_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *LOCAL_MP4, "-i", str(source),
                               "-an", "-vf", filters, "-fps_mode", "passthrough", "-threads", "1",
                               "-f", "rawvideo", "-"], timeout, log, target, stride * clip["frames"])
            count = failed = 0
            worst = 0.0
            for index in range(clip["frames"]):
                a, b = expected.read(stride), actual.read(stride)
                if len(a) != stride or len(b) != stride:
                    break
                count += 1
                delta = sum(abs(x-y) for x, y in zip(a, b)) / stride
                worst = max(worst, delta)
                failed += delta > policy["source_mean_luma_delta"]
            check(rows, f"bookend_video_{role}", count == clip["frames"] and not failed,
                  {"frames": clip["frames"], "max_mean_luma_delta": policy["source_mean_luma_delta"]},
                  {"frames": count, "failed": failed, "worst_delta": round(worst, 3)},
                  "Restore the original clip frames, aspect ratio and ordering.",
                  stage="P5", frames=[start, stop])


def analyze(path, plan, comp, timeline, generation, source, policy, log):
    rows = []
    timeout = plan["config"]["timeout_seconds"]
    checksum, size = media.file_hash(path, plan["config"]["max_output_bytes"])
    try:
        metadata = probe(path, timeout, log)
        streams = metadata["streams"]
        video = [stream for stream in streams if stream["codec_type"] == "video"]
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        valid = len(video) == 1 and video[0]["codec_name"] == "h264" and len(audio) <= 1 and len(streams) == len(video) + len(audio)
        check(rows, "container_codecs", valid, "MP4 with one H.264 video and optional AAC audio",
              [stream["codec_name"] for stream in streams], "Render an MP4 using the approved preview codec.")
        container_duration = Fraction(metadata["format"]["duration"])
        max_padding = max(Fraction(1, plan["fps"]), Fraction(policy["audio_tail_tolerance_samples"], policy["sample_rate"]))
        check(rows, "container_duration", abs(container_duration - Fraction(plan["frames"], plan["fps"])) <= max_padding,
              str(Fraction(plan["frames"], plan["fps"])), str(container_duration), "Render the complete planned duration.")
        if valid:
            duration = video_qa(rows, path, video[0], plan, comp, timeline, policy, log)
            audio_qa(rows, path, audio[0] if audio else None, plan, comp, policy, duration, log, generation)
            if not any(row["blocks_approval"] for row in rows):
                decoded_mapping(rows, path, generation, plan, comp, timeline, policy, log)
                bookend_video_qa(rows, path, generation, plan, comp, policy, log)
    except (AnalysisError, KeyError, ValueError, ZeroDivisionError, OSError) as exc:
        log.write((str(exc) + "\n").encode())
        check(rows, "complete_decode", False, "decodable MP4, video and audio", "see local diagnostic log",
              "Repair or rerender the preview.")
    mapping_qa(rows, generation, timeline, plan, log)
    actual_source, _ = media.file_hash(source, media.MAX_SOURCE_BYTES)
    check(rows, "source_sha256", actual_source == plan["bindings"]["source_sha256"],
          plan["bindings"]["source_sha256"], actual_source, "Restore the original source from P1.", stage="P1")
    return {"version": 1, "preview_sha256": checksum, "bytes": size, "fixture": comp["fixture"],
            "status": "FAIL" if any(row["blocks_approval"] for row in rows) else "PASS", "findings": rows}
