"""Validate signed P1–P3 dependencies and inspect local presentation clocks."""

import hashlib
import json
import wave
from fractions import Fraction

from pipeline import media_analysis as media
from pipeline import semantic_analysis as p2
from pipeline import voice_production as p3
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, command, read_json
from pipeline.semantic_contracts import build_script, validate_scenes
from pipeline.voice_audio import inspect_audio
from pipeline.timeline_engine import US


def narration_inputs(args, root):
    current, context = p2.current_context(root, args.source, args.manifest)
    review, script = p2.active_review(root, current)
    script_sha = current["review_files"]["script.json"]
    fixture = args.fixture_approval is not None
    if fixture:
        _, verified_sha, approval, _ = p3.fixture_script(review / "script.json", args.fixture_approval)
        if verified_sha != script_sha:
            raise AnalysisError("Fixture approval refers to a different script")
    else:
        artifact = p2.approval_artifact(root, current, context)
        approval = p2.check_approval(root, current, artifact, args.signers)["artifact_sha256"]
    scenes_json = read_json(review / "scenes.json")
    scenes = validate_scenes(scenes_json, context)
    draft = {key: script[key] for key in ("version", "context_sha256", "scenes_sha256", "language", "segments")}
    if script != build_script(draft, scenes_json, context, script["provenance"], script["usage"]):
        raise AnalysisError("Narration does not match the active semantic review")
    bindings = {"source_sha256": context["source_sha256"], "media_sha256": context["media_sha256"],
                "evidence_sha256": context["evidence_manifest_sha256"], "context_sha256": digest(context),
                "scenes_sha256": current["review_files"]["scenes.json"],
                "script_sha256": script_sha, "narration_approval_sha256": approval}
    return script, scenes, bindings, fixture, context["duration_us"]


def verified_audio(root, voice_plan, script, bindings, fixture, timeout, log):
    state = p2.state(root)
    manifest = p2.active_path(root, state.get("audio"), "audio") / "audio.json"
    audio_sha, voice_sha = p2.file_sha(manifest), p2.file_sha(voice_plan)
    if audio_sha != state.get("audio_sha256"):
        raise AnalysisError("Stale or corrupted active audio manifest")
    audio = p3.validate(read_json(manifest), "audio")
    plan = p3.validate(read_json(voice_plan), "plan")
    config = p3.configuration(plan["config"], script["language"])
    script_sha = bindings["script_sha256"]
    approval = bindings["narration_approval_sha256"]
    provider = config["provider"]
    for document in (audio, plan):
        if (document["fixture"], document["script_sha256"], document["approval_sha256"]) != (
                fixture, script_sha, approval):
            raise AnalysisError("P3 manifest or voice plan is stale for this narration approval")
    if ((provider == "synthetic") != fixture or provider != audio["provider"] or
            plan["plan_scope_sha256"] != audio["plan_scope_sha256"] or plan["budget_issues"]):
        raise AnalysisError("P3 voice plan, provider or fixture provenance does not match")
    segments = script["segments"]
    if not len(segments) == len(audio["segments"]) == len(plan["segments"]):
        raise AnalysisError("Missing or extra P3 audio segments")
    if (root / "cache").is_symlink():
        raise AnalysisError("P3 cache must be local to its workspace")
    resolved, measurements, keys = {}, {}, []
    voice = {name: config[name] for name in p3.VOICE_FIELDS}
    for segment, row, planned in zip(segments, audio["segments"], plan["segments"]):
        name, key = segment["id"], row["cache_key"]
        identity = (name, hashlib.sha256(segment["text"].encode()).hexdigest(), segment["start_us"], segment["end_us"])
        fields = ("id", "text_sha256", "start_us", "end_us")
        if tuple(row[k] for k in fields) != identity or tuple(planned[k] for k in fields) != identity or (
                planned["cache_key"] != key or row["audio"] != f"cache/{key}/audio.wav"):
            raise AnalysisError(f"Audio segment does not match approved narration: {name}")
        target = root / row["audio"]
        if key not in measurements:
            cached = p3.cache_entry(root, key)
            if cached is None:
                raise AnalysisError(f"Missing or corrupted audio for {name}")
            original = read_json(target.with_name("metadata.json"))["original"]["sha256"]
            expected_key = digest({"version": p3.CACHE_VERSION, "adapter": p3.ADAPTER_VERSION,
                                   "text_sha256": identity[1], "voice": voice,
                                   "import_sha256": original if provider == "manual" else None})
            if key != expected_key:
                raise AnalysisError(f"Audio cache is bound to different voice inputs: {name}")
            if provider in p3.PAID:
                intent, attempted, saved = p3.request_status(root, key)
                if not attempted or not saved or not intent.get("authorization_sha256") or p2.file_sha(
                        root / "requests" / key / "response.audio", p3.MAX_AUDIO_BYTES) != original:
                    raise AnalysisError(f"Missing provider response or authorization provenance: {name}")
            checked = inspect_audio(target, timeout, log)
            with wave.open(str(target), "rb") as wav:
                samples = wav.getnframes()
            if (checked != cached or round(Fraction(samples * US, 48000)) != checked["duration_us"] or
                    p2.file_sha(target, p3.MAX_AUDIO_BYTES) != checked["sha256"]):
                raise AnalysisError(f"Audio duration or checksum mismatch: {name}")
            measurements[key] = checked, samples
        checked, samples = measurements[key]
        spoken = None if provider == "manual" else not fixture
        expected_origin = {"synthetic": {"synthetic", "cached"}, "manual": {"imported", "cached"}}
        available = segment["end_us"] - segment["start_us"]
        if (row["metadata"] != checked or row["spoken_narration"] is not spoken or
                row["source"] not in expected_origin.get(provider, {"generated", "recovered", "cached"}) or
                row["available_duration_us"] != available or row["exceeds_window"] != (checked["duration_us"] > available)):
            raise AnalysisError(f"Audio manifest metadata or provenance mismatch: {name}")
        resolved[name] = {"path": str(target), "sha256": checked["sha256"],
                          "samples": samples, "sample_rate": 48000, "spoken_narration": spoken}
        keys.append({"key": key})

    scope = digest({"workspace": read_json(root / "workspace-id.json")["id"],
                    "path_sha256": hashlib.sha256(str(root).encode()).hexdigest(),
                    "job": p3.scope_for(config, approval, script_sha, keys)})
    if (scope != audio["plan_scope_sha256"] or p2.file_sha(manifest) != audio_sha or
            p2.file_sha(voice_plan) != voice_sha):
        raise AnalysisError("P3 voice scope or manifest changed during validation")
    return resolved, {"audio_sha256": audio_sha, "voice_plan_sha256": voice_sha, "voice_config_sha256": digest(config)}


def source_clock(source, timeout, log):
    base = ["ffprobe", "-v", "error", *media.LOCAL_INPUT]
    output, errors = command([*base, "-show_entries",
        "stream=index,codec_type,start_pts,duration_ts,time_base,avg_frame_rate:stream_disposition=attached_pic:"
        "format=start_time,duration", "-of", "json", str(source)], timeout, log)
    result = json.loads(output)
    video = next((row for row in result["streams"] if row["codec_type"] == "video"
                  and not row.get("disposition", {}).get("attached_pic")), None)
    if errors or video is None:
        raise AnalysisError("Unable to verify the source video presentation clock")
    unit = Fraction(video["time_base"])
    start = int(video.get("start_pts", 0))
    origin = Fraction(result["format"].get("start_time", "0"))
    if abs(start * unit - origin) > Fraction(1, US):
        raise AnalysisError("Source video does not start on the P1 recording clock")
    if "duration_ts" in video:
        duration = int(video["duration_ts"]) * unit
    else:
        # Container duration may include a longer audio stream. Resolve the exact video end from packets.
        estimate = Fraction(result["format"]["duration"])
        begin = max(0, int(estimate) - 5)
        data, errors = command([*base, "-select_streams", str(video["index"]), "-read_intervals", f"{begin}%",
                                "-show_entries", "packet=pts,duration", "-of", "json", str(source)], timeout, log)
        packets = json.loads(data).get("packets", [])
        if errors or not packets or any("pts" not in row or row.get("duration", 0) <= 0 for row in packets):
            raise AnalysisError("Source has no verifiable exclusive video end")
        duration = (max(row["pts"] + row["duration"] for row in packets) - start) * unit
    if not 0 < duration <= media.MAX_DURATION_SECONDS:
        raise AnalysisError("Invalid source duration")
    return {"path": str(source), "stream_index": video["index"], "start_pts": start,
            "time_base": str(unit), "average_fps": video["avg_frame_rate"], "duration_seconds": str(duration)}


def stationary_frame(boundary, source, timeout, log):
    radius = Fraction(1, 2)
    if boundary - radius < 0 or boundary + radius > Fraction(source["duration_seconds"]):
        return None
    begin, end = (round(t * US) for t in (boundary - radius, boundary + radius))
    vf = f"settb=1/{US},trim=start_pts={begin}:end_pts={end}"
    output, errors = command([*media.ffmpeg(source["path"], source["stream_index"]),
                              "-loglevel", "error", "-vf", vf, "-fps_mode", "passthrough",
                              "-enc_time_base", "filter", "-threads:v", "1", "-c:v", "rawvideo",
                              "-f", "framehash", "-hash", "sha256", "-"], timeout, log)
    if errors:
        return None
    stamps, hashes = [], []
    unit = None
    for line in output.decode().splitlines():
        if line.startswith("#tb 0: "):
            unit = Fraction(line.split()[-1])
        if unit and line.startswith("0,"):
            _, _, pts, _, _, checksum = line.split(",")
            stamps.append(int(pts) * unit)
            hashes.append(checksum.strip())
    if (len(stamps) < 8 or len(set(hashes)) != 1 or stamps[0] > boundary - Fraction(3, 8) or
            stamps[-1] < boundary + Fraction(3, 8) or any(
                not 0 < b - a <= Fraction(1, 8) for a, b in zip(stamps, stamps[1:]))):
        return None
    return {"method": "consecutive_decoded_sha256", "sha256": hashes[0],
            "hold_frame_seconds": str(max(t for t in stamps if t <= boundary)),
            "verified_seconds": [str(stamps[0]), str(stamps[-1])], "decoded_frames": len(stamps)}
