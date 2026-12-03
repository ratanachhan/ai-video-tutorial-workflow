"""Exact placement on the output grid, independent of the source frame rate."""

from fractions import Fraction
from math import ceil, floor

from pipeline.media_analysis import AnalysisError

US = 1_000_000


def frame_span(start, end, fps):
    return [ceil(start * fps), ceil(end * fps)]


def issue(code, segment, detail, resolution="unresolved"):
    return {"code": code, "segment_id": segment, "detail": detail, "resolution": resolution,
            "severity": "error" if resolution == "unresolved" else "warning"}


def propose(segment, start, boundary, extra, cfg, evidence):
    mode = cfg["adjustments"].get(segment)
    hold = mode in {"hold", "either"} and extra * cfg["fps"] <= cfg["max_hold_frames"]
    span = Fraction(1, 4)
    rate = span / (span + extra)
    slow = mode in {"slow", "either"} and boundary - span >= start and rate >= Fraction(cfg["min_rate"])
    proof = evidence(boundary) if hold or slow else None
    if not proof:
        return None
    return {"id": segment, "kind": "hold" if hold else "slow",
            "start": str(boundary if hold else boundary - span), "end": str(boundary),
            "extra": str(extra), "rate": "0" if hold else str(rate), "evidence": proof}


def video_track(duration, edits, fps):
    rows = []
    source = output = Fraction(0)

    def append(kind, end, elapsed, rate, evidence=None):
        nonlocal source, output
        stop = output + elapsed
        frames = frame_span(output, stop, fps)
        if end < source or (kind != "cut" and (elapsed <= 0 or frames[0] >= frames[1])):
            raise AnalysisError("Video mapping would overlap or collapse a source interval")
        rows.append({"id": f"video-{len(rows):03}", "kind": kind, "source_seconds": [str(source), str(end)],
                     "output_seconds": [str(output), str(stop)], "frames": frames,
                     "rate": str(rate), "evidence": evidence})
        source, output = end, stop

    for edit in edits:
        start, end, extra = (Fraction(edit[key]) for key in ("start", "end", "extra"))
        if not source <= start <= end <= duration:
            raise AnalysisError("Video adjustment extends outside its ordered source range")
        if start > source:
            append("source", start, start - source, 1)
        append(edit["kind"], end, end - start + extra, Fraction(edit["rate"]), edit["evidence"])
    if source < duration:
        append("source", duration, duration - source, 1)
    return rows, ceil(output * fps)


def trim_tracks(tracks, duration, fps, trims, protected):
    """Cut source-grid intervals outside narration and signed evidence."""
    if tracks["adjustments"] or any(row["resolution"] == "unresolved" for row in tracks["conflicts"]):
        raise AnalysisError("Resolve the base timeline and separate trims from hold or slowdown adjustments")
    end_frame = ceil(duration * fps)
    cuts = []
    edits = []
    previous = 0
    for trim in trims:
        a, b = trim["frames"]
        if not previous <= a < b <= end_frame:
            raise AnalysisError("Trims must be ordered, disjoint, nonempty and inside the source")
        start, end = Fraction(a, fps), min(duration, Fraction(b, fps))
        if any(a < row["frames"][1] and row["frames"][0] < b for row in tracks["narration"]):
            raise AnalysisError(f"Trim {a}–{b} overlaps approved narration audio")
        affected = {name: timestamp for name, timestamp in protected.items()
                    if a <= ceil(timestamp * fps) and floor(timestamp * fps) < b}
        replacements = trim.get("evidence_replacements", {})
        if replacements.keys() != affected.keys():
            raise AnalysisError(f"Trim {a}–{b} requires explicit replacements for all affected signed evidence")
        for name, frame in replacements.items():
            if (not 0 <= frame < end_frame or abs(Fraction(frame, fps) - affected[name]) > 2
                    or any(x <= frame < y for x, y in (item["frames"] for item in trims))):
                raise AnalysisError(f"Replacement for {name} must be a retained source frame within two seconds")
        cuts.append((a, b))
        edits.append({"kind": "cut", "start": str(start), "end": str(end),
                      "extra": str(start - end), "rate": "0", "evidence": None})
        previous = b
    video, total = video_track(duration, edits, fps)
    if total <= 0:
        raise AnalysisError("Trims must leave some demonstration footage")
    narration, silence, cursor = [], [], 0
    for row in tracks["narration"]:
        start, stop = row["frames"]
        offset = sum(b - a for a, b in cuts if b <= start)
        begin, end = start - offset, stop - offset
        if cursor < begin:
            silence.append([cursor, begin])
        narration.append({**row, "frames": [begin, end]})
        cursor = end
    if cursor < total:
        silence.append([cursor, total])
    return {**tracks, "video": video, "duration_frames": total, "narration": narration, "silence": silence,
            "conflicts": [*tracks["conflicts"], issue("material_trim", None,
                         "Review and sign the proposed demonstration trims.", "approval_required")]}


def synchronize(duration, segments, scenes, audio, cfg, evidence):
    fps = cfg["fps"]
    issues, edits, narration, silence = [], [], [], []
    offset = previous_end = Fraction(0)
    cursor = 0
    ordered = sorted(segments, key=lambda row: (row["start_us"], row["id"]))
    if set(cfg["adjustments"]) - {row["id"] for row in ordered}:
        raise AnalysisError("Adjustment configuration names an unknown narration segment")

    def clock(value):
        return duration if value == round(duration * US) else Fraction(value, US)

    for index, segment in enumerate(ordered):
        name = segment["id"]
        scene = scenes[segment["scene_id"]]
        start, end = (clock(segment[key]) for key in ("start_us", "end_us"))
        if not 0 <= start < end <= duration:
            issues.append(issue("invalid_source_range", name, "Correct the narration window in P2."))
            continue
        if start < previous_end:
            issues.append(issue("overlapping_windows", name, "Separate overlapping narration windows in P2."))
        previous_end = max(end, previous_end)
        if name not in audio:
            issues.append(issue("missing_audio", name, "Restore the matching P3 audio."))
            continue
        clip = audio[name]
        begin = ceil((start + offset) * fps)
        exact_end = Fraction(begin, fps) + Fraction(clip["samples"], clip["sample_rate"])
        stop = ceil(exact_end * fps)
        boundary = end
        if exact_end > boundary + offset:
            following = clock(ordered[index + 1]["start_us"]) if index + 1 < len(ordered) else duration
            other_scenes = [max(end, clock(other["start_us"])) for scene_id, other in scenes.items()
                            if scene_id != segment["scene_id"] and clock(other["end_us"]) > end]
            limit = min(following, clock(scene["end_us"]), duration, *other_scenes)
            verified_scene = clock(scene["start_us"]) <= start and not any(
                row["question"] for row in scene["observations"])
            if cfg["use_scene_gap"] and verified_scene and limit > end:
                boundary = min(limit, exact_end - offset)
                issues.append(issue("narration_gap", name, "Used space inside the approved scene.", "resolved"))
            extra = exact_end - boundary - offset
            if extra > 0:
                edit = propose(name, start, boundary, extra, cfg, evidence) if verified_scene and boundary <= limit else None
                if edit:
                    edits.append(edit)
                    offset += extra
                    issues.append(issue("material_edit", name, "Review and sign the proposed video adjustment.", "approval_required"))
                else:
                    detail = "No verified adjustment fits. Revise narration in P2 and rebuild the affected P3 audio."
                    issues.append(issue("unsafe_adjustment" if name in cfg["adjustments"] else "overlong_audio", name, detail))
        if begin < cursor:
            issues.append(issue("audio_overlap", name, "Audio overlaps the preceding clip. Revise timing in P2."))
        if cursor < begin:
            silence.append([cursor, begin])
        cursor = max(cursor, stop)
        narration.append({"id": name, "scene_id": segment["scene_id"], "frames": [begin, stop],
                          "approved_source_seconds": [str(start), str(end)], "placement_boundary_seconds": str(boundary),
                          "evidence_ids": segment["frame_ids"], "observation_ids": segment["observation_ids"], **clip})
    try:
        video, total = video_track(duration, edits, fps)
    except AnalysisError as exc:
        issues.append(issue("invalid_video_mapping", None, str(exc)))
        video, total = video_track(duration, [], fps)
    if cursor > total:
        issues.append(issue("audio_outside_video", None, "Narration exceeds the mapped video duration."))
    elif cursor < total:
        silence.append([cursor, total])
    return {"video": video, "narration": narration, "silence": silence,
            "adjustments": edits, "conflicts": issues, "duration_frames": total}


def verify_tracks(tracks, duration, fps):
    """Validate both complete video clocks and the audio/silence partition."""
    source_cursor = output_cursor = Fraction(0)
    for clip in tracks["video"]:
        start, end = map(Fraction, clip["source_seconds"])
        begin, stop = map(Fraction, clip["output_seconds"])
        rate = Fraction(clip["rate"])
        cut = clip["kind"] == "cut"
        if (start != source_cursor or begin != output_cursor or
                clip["frames"] != frame_span(begin, stop, fps) or
                (stop != begin if cut else stop <= begin or clip["frames"][1] <= clip["frames"][0])):
            raise AnalysisError("Invalid or discontinuous video mapping")
        if cut:
            valid = end > start and rate == 0 and clip["evidence"] is None
        elif clip["kind"] == "hold":
            valid = end == start and rate == 0 and clip["evidence"]
        else:
            valid = end > start and end - start == (stop - begin) * rate and (
                rate == 1 if clip["kind"] == "source" else Fraction(4, 5) <= rate < 1 and clip["evidence"])
        if not valid:
            raise AnalysisError("Video mapping has an unsupported playback rate or hold")
        source_cursor, output_cursor = end, stop
    total = tracks["duration_frames"]
    if source_cursor != duration or ceil(output_cursor * fps) != total:
        raise AnalysisError("Timeline does not preserve total source coverage")
    for row in tracks["narration"]:
        begin, stop = row["frames"]
        length = Fraction(row["samples"], row["sample_rate"])
        if stop - begin != ceil(length * fps):
            raise AnalysisError("Narration frame length differs from its exact sample count")
    cursor = 0
    ranges = [row["frames"] for row in tracks["narration"]] + tracks["silence"]
    for begin, stop in sorted(ranges):
        if begin != cursor or not begin < stop <= total:
            raise AnalysisError("Narration and silence do not partition the timeline")
        cursor = stop
    if cursor != total:
        raise AnalysisError("Missing intentional silence at the end of the timeline")
