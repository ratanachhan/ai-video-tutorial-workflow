"""P2 contract validation, reference checks, and deterministic narration timing."""

import re

from jsonschema import Draft202012Validator

from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, ROOT, read_json

SCHEMA = ROOT / "schemas" / "semantic-analysis.schema.json"
GROUNDED = {"screen_content", "interface_element", "state_change"}
SENSITIVE = re.compile(
    r"-----BEGIN [^-\n]*PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{16,}|AKIA[A-Z0-9]{16})\b|"
    r"\b(?:password|secret|api[ _-]?key|access[ _-]?token)\s*[:=]\s*[^\s,;]+",
    re.IGNORECASE,
)


def validate(value, name):
    if name.startswith("p1:"):
        schema = read_json(ROOT / "schemas" / f"{name[3:]}.schema.json")
    else:
        schema = {**read_json(SCHEMA), "$ref": "#/$defs/" + name}
    error = next(Draft202012Validator(schema).iter_errors(value), None)
    if error:
        location = ".".join(map(str, error.absolute_path))
        raise AnalysisError(f"Invalid {name} contract at {location or 'root'} ({error.validator})")
    return value


def safe_text(value):
    if (not value.strip() or SENSITIVE.search(value) or
            any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise AnalysisError("Text is empty or contains suspected credentials or control characters")


def window(item, duration):
    if not 0 <= item["start_us"] < item["end_us"] <= duration:
        raise AnalysisError(f"Invalid time window for {item['id']}")


def validate_scenes(value, context):
    validate(value, "scenes")
    if value["context_sha256"] != digest(context):
        raise AnalysisError("Scene draft is bound to a different analysis context")
    frames = {frame["id"]: frame["timestamp_us"] for frame in context["frames"]}
    scenes = {}
    observation_ids = set()
    for scene in value["scenes"]:
        window(scene, context["duration_us"])
        if scene["id"] in scenes:
            raise AnalysisError("Duplicate scene ID")
        scenes[scene["id"]] = scene
        for observation in scene["observations"]:
            if observation["id"] in observation_ids:
                raise AnalysisError("Duplicate observation ID")
            observation_ids.add(observation["id"])
            safe_text(observation["text"])
            evidence = observation["frame_ids"]
            if any(frame_id not in frames for frame_id in evidence):
                raise AnalysisError("Observation references a frame outside the prepared context")
            if any(not scene["start_us"] <= frames[frame_id] <= scene["end_us"] for frame_id in evidence):
                raise AnalysisError("Observation evidence timestamp falls outside the scene")
            if observation["kind"] == "state_change" and len(evidence) < 2:
                raise AnalysisError("A screen-state change requires at least two timestamped frames")
            question = observation["question"]
            if question is not None:
                safe_text(question)
            if observation["kind"] not in GROUNDED and question is None:
                raise AnalysisError("Inferred, unverified and unreadable observations require a question")
    return scenes


def estimate(text, rate, mode):
    if mode == "characters":
        units = sum(char.isalnum() for char in text)
    else:
        units = len(re.findall(r"[^\W_]+(?:['’-][^\W_]+)*", text))
    if not units:
        raise AnalysisError("Narration must contain at least one speaking unit")
    return units, (units * 60_000_000 + rate - 1) // rate


def build_script(draft, scene_artifact, context, provenance, usage):
    validate(draft, "scriptDraft")
    scenes = validate_scenes(scene_artifact, context)
    validate(provenance, "provenance")
    validate(usage, "usage")
    if (draft["context_sha256"] != digest(context) or
            draft["scenes_sha256"] != digest(scene_artifact) or
            draft["language"] != context["settings"]["language"]):
        raise AnalysisError("Narration draft dependencies or language differ from the prepared context")

    ids = set()
    timing = []
    issues = []
    rate = context["settings"]["speaking_rate"]
    mode = context["settings"]["count_mode"]
    ordered = sorted(draft["segments"], key=lambda item: (item["start_us"], item["id"]))
    roles = [segment["role"] for segment in ordered]
    if "procedure" not in roles or roles != sorted(
            roles, key=("introduction", "procedure", "conclusion").index):
        raise AnalysisError("Narration must include a procedure, with introduction and conclusion in order")
    previous_end = -1
    for segment in ordered:
        window(segment, context["duration_us"])
        segment_id = segment["id"]
        if segment_id in ids:
            raise AnalysisError("Duplicate narration segment ID")
        ids.add(segment_id)
        safe_text(segment["text"])
        scene = scenes.get(segment["scene_id"])
        if scene is None:
            raise AnalysisError("Narration references a missing scene")
        if segment["role"] == "procedure" and not (
                scene["start_us"] <= segment["start_us"] < segment["end_us"] <= scene["end_us"]):
            raise AnalysisError("Procedural narration window falls outside its scene")
        observations = {o["id"]: o for o in scene["observations"]}
        evidence = set()
        for observation_id in segment["observation_ids"]:
            observation = observations.get(observation_id)
            if not observation or observation["kind"] not in GROUNDED or observation["question"] is not None:
                raise AnalysisError("Narration references an unsupported or unresolved observation")
            evidence.update(observation["frame_ids"])
        if set(segment["frame_ids"]) != evidence:
            raise AnalysisError("Narration frame references must match its cited observations")
        units, duration = estimate(segment["text"], rate, mode)
        available = segment["end_us"] - segment["start_us"]
        suggested = available * rate // 60_000_000
        timing.append({"segment_id": segment_id, "estimated_duration_us": duration,
                       "available_duration_us": available, "units": units,
                       "suggested_max_units": suggested})
        if duration > available:
            issues.append({"code": "window_too_short", "segment_id": segment_id,
                           "detail": f"Shorten to about {suggested} speaking units or extend the window."})
        if segment["start_us"] < previous_end:
            issues.append({"code": "overlap", "segment_id": segment_id,
                           "detail": "Move the start past the end of the preceding narration."})
        previous_end = max(previous_end, segment["end_us"])

    script = {**draft, "segments": ordered, "provenance": provenance, "usage": usage,
              "timing": timing, "issues": issues}
    return validate(script, "script")
