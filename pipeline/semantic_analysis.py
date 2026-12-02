"""Prepare, validate, review and approve P2 tutorial drafts locally."""

import argparse
import fcntl
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from pipeline.contracts import approval_matches, digest
from pipeline.media_analysis import (
    ALGORITHM as P1_ALGORITHM,
    MAX_JSON_BYTES,
    MAX_SOURCE_BYTES,
    ROOT,
    AnalysisError,
    cache_lookup,
    ensure_source_unchanged,
    file_hash,
    read_json,
    sync_directory,
    write_json,
)
from pipeline.semantic_contracts import SCHEMA, build_script, safe_text, validate, validate_scenes

ALGORITHM = "semantic-analysis-v1"
SKILL = ROOT / ".agents/skills/video-tutorial/SKILL.md"
NAMESPACE = "video-tutorial-script"
DEFAULT_USAGE = {"model_calls": None, "input_tokens": None, "output_tokens": None}
DEFAULT_PROVENANCE = {"kind": "codex", "model": None, "revision": None}
REVIEW_FILES = ("scenes.json", "script.json", "script-review.md")


def file_sha(path, maximum=MAX_JSON_BYTES):
    if path.is_symlink() or not path.is_file():
        raise AnalysisError(f"Missing or invalid regular file: {path.name}")
    return file_hash(path, maximum)[0]


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, indent=2, allow_nan=False) + "\n").encode()


def p2_skill_bytes():
    # Later-stage references are outside the semantic prompt contract.
    return SKILL.read_bytes().partition(b"\n<!-- Later-stage guidance -->")[0]


def text_budget(value, settings):
    size = len(json_bytes(value)) + len(p2_skill_bytes())
    if size > settings["max_text_bytes"]:
        raise AnalysisError(f"Text context needs {size} bytes, above the configured limit")
    return size


def evidence(source, manifest_path):
    manifest_path = manifest_path.absolute()
    if manifest_path.name != "frame-manifest.json" or manifest_path.parent.is_symlink():
        raise AnalysisError("Provide the frame-manifest.json from a published P1 generation")
    generation = manifest_path.parent.resolve(strict=True)
    manifest_path = generation / manifest_path.name
    media_path = generation / "media.json"
    manifest = validate(read_json(manifest_path), "p1:frame-manifest")
    media = validate(read_json(media_path), "p1:media")
    key = manifest["cache_key"]
    binding = manifest["binding"]
    if key != digest(binding) or binding["algorithm"] != P1_ALGORITHM:
        raise AnalysisError("P1 evidence binding is invalid or uses an incompatible algorithm")
    project = generation.parent
    pointer = project / f"{key}.json"
    index = read_json(pointer)
    media_sha, manifest_sha = file_sha(media_path), file_sha(manifest_path)
    if index != {"generation": generation.name, "media.json": media_sha, "frame-manifest.json": manifest_sha}:
        raise AnalysisError("P1 evidence is stale or its publication index is invalid")
    cached = cache_lookup(project, pointer, binding, key)
    if not cached or cached != (generation, manifest):
        raise AnalysisError("P1 evidence is stale, missing or corrupted")

    source = source.resolve(strict=True)
    if not source.is_file():
        raise AnalysisError("Source must be a regular local recording")
    original = source.stat()
    checksum, size = file_hash(source, MAX_SOURCE_BYTES)
    ensure_source_unchanged(source, original)
    if (checksum, size) != (media["source_sha256"], media["size_bytes"]):
        raise AnalysisError("Source fingerprint differs from P1 evidence")
    if read_json(pointer) != index:
        raise AnalysisError("P1 evidence changed during validation")
    if any(frame["timestamp_us"] > round(media["duration_seconds"] * 1_000_000)
           for frame in manifest["frames"]):
        raise AnalysisError("P1 frame timestamp exceeds the recording duration")
    return media, manifest, media_sha, manifest_sha


def options(brief, settings):
    production = read_json(ROOT / "config/production.json")
    defaults = {"title": "Software tutorial", "objective": "", "audience": "", "terminology": {}}
    limits = {"max_frames": production["max_analysis_frames"],
              "max_text_bytes": production["max_prompt_bytes"],
              "max_image_bytes": 32 * 1024**2, "language": production["language"],
              "speaking_rate": 150, "count_mode": "words"}
    if not isinstance(brief, dict) or not isinstance(settings, dict):
        raise AnalysisError("Brief and settings must be JSON objects")
    brief = validate({**defaults, **brief}, "brief")
    settings = validate({**limits, **settings}, "settings")
    for key in ("max_frames", "max_text_bytes"):
        if settings[key] > limits[key]:
            raise AnalysisError(f"Configured {key} exceeds the production limit")
    for entry in (brief["title"], brief["objective"], brief["audience"], *brief["terminology"],
                  *brief["terminology"].values()):
        if entry:
            safe_text(entry)
    return brief, settings, min(2, production["max_model_calls"])


def build_context(source, manifest_path, brief, settings):
    brief, settings, call_target = options(brief, settings)
    media, manifest, media_sha, manifest_sha = evidence(source, manifest_path)
    context = {
        "version": 1, "algorithm": ALGORITHM, "brief": brief, "settings": settings,
        "source_sha256": media["source_sha256"], "media_sha256": media_sha,
        "evidence_manifest_sha256": manifest_sha, "skill_sha256": hashlib.sha256(p2_skill_bytes()).hexdigest(),
        "contracts_sha256": digest({path.name: file_sha(path) for path in (
            SCHEMA, ROOT / "schemas/frame-manifest.schema.json",
            ROOT / "schemas/media.schema.json", ROOT / "schemas/approval.schema.json",
        )}),
        "duration_us": round(media["duration_seconds"] * 1_000_000), "coverage": "sampled",
        "limitations": list(manifest["limitations"]), "semantic_model_call_target": call_target,
    }
    remaining = list(manifest["frames"])
    selected = []
    image_bytes = 0
    # Consider representative anchors first, then prioritize temporal distance.
    anchors = []
    for reason in ("beginning", "middle", "ending"):
        anchor = next((frame for frame in remaining if reason in frame["reasons"]), None)
        if anchor is not None and anchor not in anchors:
            anchors.append(anchor)
    omitted_images = False
    while remaining and len(selected) < settings["max_frames"]:
        if anchors:
            candidate = anchors.pop(0)
        else:
            candidate = max(remaining, key=lambda f: min(
                (abs(f["timestamp_us"] - s["timestamp_us"]) for s in selected), default=0))
        remaining.remove(candidate)
        if image_bytes + candidate["size_bytes"] > settings["max_image_bytes"]:
            omitted_images = True
            continue
        selected.append({k: candidate[k] for k in ("id", "file", "timestamp_us", "sha256", "size_bytes")})
        image_bytes += candidate["size_bytes"]

    if remaining:
        context["limitations"].append("p2_frame_limit")
    if omitted_images:
        context["limitations"].append("p2_image_byte_limit")
    while selected:
        context.update(frames=sorted(selected, key=lambda f: f["timestamp_us"]),
                       image_count=len(selected), image_bytes=image_bytes)
        if len(json_bytes(context)) + len(p2_skill_bytes()) <= settings["max_text_bytes"]:
            return validate(context, "context")
        if "p2_text_byte_limit" not in context["limitations"]:
            context["limitations"].append("p2_text_byte_limit")
        image_bytes -= selected.pop()["size_bytes"]
    raise AnalysisError("No P1 frames fit the configured image and text-context limits")


@contextmanager
def workspace(path, source, manifest=None):
    path = path.resolve()
    if source.resolve().is_relative_to(path) or (manifest and path.is_relative_to(manifest.resolve().parent)):
        raise AnalysisError("Use a separate P2 output directory outside the P1 generation and source")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def state(root):
    path = root / "state.json"
    value = read_json(path) if path.exists() else {}
    if not isinstance(value, dict):
        raise AnalysisError("Invalid P2 workspace state")
    return value


def switch_state(root, value):
    with tempfile.TemporaryDirectory(prefix=".state-", dir=root) as directory:
        path = Path(directory) / "state.json"
        write_json(path, value)
        path.replace(root / "state.json")
        sync_directory(root)


def publish(root, prefix, files):
    target = root / f"{prefix}-{uuid.uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix=".work-", dir=root) as directory:
        for name, data in files.items():
            path = Path(directory) / name
            if len(data) > MAX_JSON_BYTES:
                raise AnalysisError(f"P2 artifact exceeds 64 KiB: {name}")
            with path.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        sync_directory(Path(directory))
        Path(directory).rename(target)
        sync_directory(root)
    return target.name


def active_path(root, name, prefix):
    if not isinstance(name, str) or not re.fullmatch(rf"{prefix}-[a-f0-9]{{32}}", name):
        raise AnalysisError(f"No valid active {prefix} artifact")
    directory = root / name
    if directory.is_symlink() or not directory.is_dir():
        raise AnalysisError(f"Missing active {prefix} artifact")
    return directory


def prepare(root, source, manifest, brief, settings):
    context = build_context(source, manifest, brief, settings)
    current = state(root)
    hit = False
    try:
        old_path = active_path(root, current.get("context"), "context") / "analysis-context.json"
        hit = file_sha(old_path) == current.get("context_file_sha256") and read_json(old_path) == context
    except (AnalysisError, OSError, ValueError):
        pass
    if not hit:
        data = json_bytes(context)
        name = publish(root, "context", {"analysis-context.json": data})
        path = root / name / "analysis-context.json"
        switch_state(root, {"context": name, "context_file_sha256": file_sha(path)})
    else:
        path = old_path
    return {"analysis_context": str(path), "context_sha256": digest(context), "cache_hit": hit,
            "text_context_bytes": text_budget(context, context["settings"]),
            "image_count": context["image_count"], "image_bytes": context["image_bytes"],
            "semantic_model_call_target": context["semantic_model_call_target"]}


def current_context(root, source, manifest):
    current = state(root)
    path = active_path(root, current.get("context"), "context") / "analysis-context.json"
    if file_sha(path) != current.get("context_file_sha256"):
        raise AnalysisError("Active analysis context was modified")
    stored = validate(read_json(path), "context")
    if stored != build_context(source, manifest, stored["brief"], stored["settings"]):
        raise AnalysisError("Analysis context is stale; run prepare")
    return current, stored


def narration_context(scenes, context):
    validate_scenes(scenes, context)
    projection = {
        "context_sha256": digest(context), "scenes_sha256": digest(scenes),
        "brief": context["brief"], "language": context["settings"]["language"],
        "duration_us": context["duration_us"], "speaking_rate": context["settings"]["speaking_rate"],
        "count_mode": context["settings"]["count_mode"], "limitations": context["limitations"],
        "scenes": scenes["scenes"],
    }
    text_budget(projection, context["settings"])
    return projection


def review_markdown(context, scenes, script):
    def display(value):
        return re.sub(r"([\\\x60*_{}\[\]#|])", r"\\\1", html.escape(value))

    brief = context["brief"]
    lines = [f"# {display(brief['title'])}", "", f"Objective — {display(brief['objective'] or 'Unspecified')}",
             "", "## Evidence and scene review", "",
             "Sampled coverage — " + ", ".join(display(item) for item in context["limitations"])]
    questions = []
    for scene in sorted(scenes["scenes"], key=lambda item: item["start_us"]):
        lines += ["", f"### {scene['id']} · {scene['start_us'] / 1e6:.3f}–{scene['end_us'] / 1e6:.3f} s", ""]
        for observation in scene["observations"]:
            lines.append(f"- {observation['kind'].replace('_', ' ')} — {display(observation['text'])} "
                         f"({', '.join(observation['frame_ids'])})")
            if observation["question"]:
                questions.append(f"- {observation['id']} — {display(observation['question'])}")
    lines += ["", "## Proposed narration", ""]
    for segment, timing in zip(script["segments"], script["timing"]):
        lines.append(f"- {segment['id']} · {segment['role']} · {segment['start_us'] / 1e6:.3f}–"
                     f"{segment['end_us'] / 1e6:.3f} s · estimated {timing['estimated_duration_us'] / 1e6:.2f} s "
                     f"— {display(segment['text'])} ({segment['scene_id']}; {', '.join(segment['frame_ids'])})")
    lines += ["", "## Unresolved questions", "", *(questions or ["None recorded."]),
              "", "## Timing conflicts", ""]
    lines += [f"- {issue['segment_id']} — {issue['detail']}" for issue in script["issues"]] or ["None detected."]
    lines += ["", "Request revisions by scene or segment ID. Approve only after reviewing the cited frames and text.",
              "Speech durations are estimates.", ""]
    return "\n".join(lines).encode()


def active_review(root, current):
    review = active_path(root, current.get("review"), "review")
    hashes = {name: file_sha(review / name) for name in REVIEW_FILES}
    if hashes != current.get("review_files"):
        raise AnalysisError("Active review is incomplete or was modified")
    return review, validate(read_json(review / "script.json"), "script")


def review_result(review, script, cache_hit):
    return {"scenes": str(review / "scenes.json"), "script": str(review / "script.json"),
            "review": str(review / "script-review.md"), "cache_hit": cache_hit,
            "approval_ready": not script["issues"] and script["provenance"]["kind"] != "fixture",
            "timing_issues": script["issues"],
            "usage": script["usage"]}


def finalize(root, current, context, scenes, draft, provenance, usage):
    narration_context(scenes, context)
    script = build_script(draft, scenes, context, provenance, usage)
    if usage["model_calls"] is not None and usage["model_calls"] > context["semantic_model_call_target"]:
        raise AnalysisError("Reported semantic model calls exceed the configured target")
    files = {"scenes.json": json_bytes(scenes), "script.json": json_bytes(script),
             "script-review.md": review_markdown(context, scenes, script)}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    if hashes == current.get("review_files"):
        try:
            review, _ = active_review(root, current)
        except (AnalysisError, OSError, ValueError):
            pass
        else:
            return review_result(review, script, cache_hit=True)
    name = publish(root, "review", files)
    next_state = {key: current[key] for key in ("context", "context_file_sha256")}
    switch_state(root, {**next_state, "review": name, "review_files": hashes})
    return review_result(root / name, script, cache_hit=False)


def reuse(root, current, provenance):
    validate(provenance, "provenance")
    if provenance["kind"] == "codex" and not (provenance["model"] and provenance["revision"]):
        return {"cache_hit": False, "reason": "Codex model and revision are needed for skipping analysis"}
    try:
        review, script = active_review(root, current)
    except (AnalysisError, OSError, ValueError):
        return {"cache_hit": False, "reason": "No valid active review"}
    if script["provenance"] != provenance:
        return {"cache_hit": False, "reason": "Model provenance changed"}
    return review_result(review, script, cache_hit=True)


def approval_artifact(root, current, context):
    _, script = active_review(root, current)
    if script["issues"]:
        raise AnalysisError("Resolve narration timing conflicts before requesting approval")
    if script["provenance"]["kind"] == "fixture":
        raise AnalysisError("Offline fixtures cannot receive production narration approval")
    return {
        "version": 1, "protocol": NAMESPACE, "context_sha256": current["context_file_sha256"],
        "source_sha256": context["source_sha256"],
        "evidence_manifest_sha256": context["evidence_manifest_sha256"],
        "review_files": current["review_files"],
    }


def approval_record(reviewer, artifact, *, kind="script", validator=None):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@+-]{0,99}", reviewer):
        raise AnalysisError("Reviewer must be a single allowed-signers principal")
    record = {"kind": kind, "decision": "approved", "reviewer": reviewer,
              "artifact_sha256": digest(artifact)}
    return validator(record) if validator else validate(record, "p1:approval")


def verify_signature(record, artifact, allowed_signers, signature, *, kind="script", namespace=NAMESPACE):
    if not approval_matches(record, artifact, kind):
        raise AnalysisError("Approval does not match the current narration and evidence" if kind == "script"
                            else "Approval does not match the current timeline plan")
    file_sha(allowed_signers)
    file_sha(signature, 8192)
    try:
        result = subprocess.run([
            "ssh-keygen", "-Y", "verify", "-f", str(allowed_signers.resolve()),
            "-I", record["reviewer"], "-n", namespace, "-s", str(signature.resolve()),
        ], input=json_bytes(record), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AnalysisError("Unable to verify the reviewer signature locally") from exc
    if result.returncode:
        raise AnalysisError("Invalid signature or reviewer is not trusted by the supplied allowlist")


def approve(root, current, artifact, reviewer, allowed_signers, signature):
    record = approval_record(reviewer, artifact)
    file_sha(signature, 8192)
    with signature.open("rb") as stream:
        signature_bytes = stream.read(8193)
    if len(signature_bytes) > 8192:
        raise AnalysisError("Approval signature exceeds the size limit")
    with tempfile.TemporaryDirectory(prefix=".verify-", dir=root) as work:
        candidate = Path(work) / "signature"
        candidate.write_bytes(signature_bytes)
        verify_signature(record, artifact, allowed_signers, candidate)
    name = publish(root, "approval", {"script-approval.json": json_bytes(record),
                                      "script-approval.sig": signature_bytes})
    directory = root / name
    switch_state(root, {**current, "approval": name})
    return {"status": "PASS", "approval": str(directory / "script-approval.json"),
            "artifact_sha256": record["artifact_sha256"]}


def check_approval(root, current, artifact, allowed_signers):
    directory = active_path(root, current.get("approval"), "approval")
    record = validate(read_json(directory / "script-approval.json"), "p1:approval")
    verify_signature(record, artifact, allowed_signers, directory / "script-approval.sig")
    return {"status": "PASS", "reviewer": record["reviewer"], "artifact_sha256": record["artifact_sha256"]}


def read_optional(path, default):
    return read_json(path) if path is not None else default


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, required=True, help="Local P1 source for fingerprint verification")
    cli.add_argument("--manifest", type=Path, required=True, help="Active P1 frame-manifest.json")
    cli.add_argument("--output-dir", type=Path, required=True, help="Private P2 working directory")
    commands = cli.add_subparsers(dest="action", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--brief", type=Path)
    prep.add_argument("--config", type=Path)
    narration = commands.add_parser("narration-context")
    narration.add_argument("--scenes", type=Path, required=True)
    finish = commands.add_parser("finalize")
    finish.add_argument("--scenes", type=Path, required=True)
    finish.add_argument("--draft", type=Path, required=True)
    finish.add_argument("--provenance", type=Path)
    finish.add_argument("--usage", type=Path)
    commands.add_parser("reuse").add_argument("--provenance", type=Path)
    commands.add_parser("challenge").add_argument("--reviewer", required=True)
    approval = commands.add_parser("approve")
    approval.add_argument("--reviewer", required=True)
    approval.add_argument("--allowed-signers", type=Path, required=True)
    approval.add_argument("--signature", type=Path, required=True)
    commands.add_parser("check-approval").add_argument("--allowed-signers", type=Path, required=True)
    return cli


def execute(root, args):
    if args.action == "prepare":
        return prepare(root, args.source, args.manifest,
                       read_optional(args.brief, {}), read_optional(args.config, {}))
    current, context = current_context(root, args.source, args.manifest)
    if args.action == "narration-context":
        return narration_context(read_json(args.scenes), context)
    if args.action == "finalize":
        return finalize(root, current, context, read_json(args.scenes), read_json(args.draft),
                        read_optional(args.provenance, DEFAULT_PROVENANCE),
                        read_optional(args.usage, DEFAULT_USAGE))
    if args.action == "reuse":
        return reuse(root, current, read_optional(args.provenance, DEFAULT_PROVENANCE))
    artifact = approval_artifact(root, current, context)
    if args.action == "challenge":
        return approval_record(args.reviewer, artifact)
    if args.action == "approve":
        if args.allowed_signers.resolve().is_relative_to(root):
            raise AnalysisError("Use a human-managed allowed-signers file outside the P2 workspace")
        return approve(root, current, artifact, args.reviewer, args.allowed_signers, args.signature)
    if args.allowed_signers.resolve().is_relative_to(root):
        raise AnalysisError("Use a human-managed allowed-signers file outside the P2 workspace")
    return check_approval(root, current, artifact, args.allowed_signers)


def main():
    args = parser().parse_args()
    try:
        with workspace(args.output_dir, args.source, args.manifest) as root:
            result = execute(root, args)
    except (AnalysisError, OSError, ValueError, RuntimeError) as exc:
        print(f"Semantic analysis failed: {exc}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(json_bytes(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
