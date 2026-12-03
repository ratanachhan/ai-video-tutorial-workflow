"""Plan, inspect, approve and validate local P4 timelines."""

import argparse
import hashlib
import json
import os
import sys
import tempfile
import wave
from fractions import Fraction
from pathlib import Path

from jsonschema import Draft202012Validator

from pipeline import semantic_analysis as p2
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, ROOT, ensure_source_unchanged, read_json
from pipeline.timeline_engine import US, issue, synchronize, trim_tracks, verify_tracks
from pipeline.timeline_media import narration_inputs, source_clock, stationary_frame, verified_audio

SCHEMA = ROOT / "schemas/timeline.schema.json"
NAMESPACE = "video-tutorial-timeline"
ALGORITHM = "p4-rational-clock-v1"
DEFAULTS = {"use_scene_gap": False, "adjustments": {}, "max_hold_frames": 30,
            "min_rate": "9/10", "timeout_seconds": 120}


def validate(document, kind):
    schema = {"$defs": read_json(SCHEMA)["$defs"], "$ref": f"#/$defs/{kind}"}
    error = next(Draft202012Validator(schema).iter_errors(document), None)
    if error is not None:
        location = ".".join(map(str, error.absolute_path))
        raise AnalysisError(f"Invalid timeline {kind} at {location or 'root'} ({error.validator})")
    return document


def json_bytes(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode()


def config(path):
    production = read_json(ROOT / "config/production.json")
    supplied = read_json(path) if path else {}
    if not isinstance(supplied, dict):
        raise AnalysisError("Timeline settings must be an object")
    settings = validate({**DEFAULTS, **{key: production[key] for key in ("fps", "width", "height")}, **supplied}, "config")
    rate = Fraction(settings["min_rate"])
    if not Fraction(4, 5) <= rate < 1:
        raise AnalysisError("The minimum playback rate must be in [4/5, 1)")
    return {**settings, "min_rate": str(rate)}


def plan(args, cfg, log):
    initial = args.source.stat()
    script, scenes, bindings, fixture, duration_us = narration_inputs(args, args.p2_dir)
    clips, audio = verified_audio(args.p3_dir, args.voice_plan, script, bindings, fixture, cfg["timeout_seconds"], log)
    source = source_clock(args.source, cfg["timeout_seconds"], log)
    duration = Fraction(source["duration_seconds"])
    if abs(duration * US - duration_us) > 1000:
        raise AnalysisError("Source video end differs from the active P1 duration")
    probed = {}

    def evidence(boundary):
        if boundary not in probed:
            try:
                probed[boundary] = stationary_frame(boundary, source, cfg["timeout_seconds"], log)
            except AnalysisError as exc:
                log.write((str(exc) + "\n").encode())
                probed[boundary] = None
        return probed[boundary]

    tracks = synchronize(duration, script["segments"], scenes, clips, cfg, evidence)
    if cfg.get("trims"):
        signed_frames = {frame for scene in scenes.values() for observation in scene["observations"]
                         if observation["question"] is None for frame in observation["frame_ids"]}
        protected = {row["id"]: Fraction(row["timestamp_us"], US) for row in read_json(args.manifest)["frames"]
                     if row["id"] in signed_frames}
        if protected.keys() != signed_frames:
            raise AnalysisError("Signed scene evidence is missing from the input manifest")
        tracks = trim_tracks(tracks, duration, cfg["fps"], cfg["trims"], protected)
    if not any(row["resolution"] == "unresolved" for row in tracks["conflicts"]):
        verify_tracks(tracks, duration, cfg["fps"])
    ensure_source_unchanged(args.source, initial)
    # Bind versions without making later-stage additions change the P2 approval challenge.
    bindings = {**bindings, **audio, "config_sha256": digest(cfg), "contract_sha256": p2.file_sha(SCHEMA),
                "implementation_sha256": digest({name: p2.file_sha(Path(__file__).with_name(name)) for name in (
                    "timeline_sync.py", "timeline_media.py", "timeline_engine.py")})}
    return validate({"version": 1, "algorithm": ALGORITHM, "status": "PROPOSED", "fixture": fixture,
                     "source": source, "source_audio": "excluded", "interval_end": "exclusive",
                     "config": cfg, "bindings": bindings, **tracks}, "plan")


def hashes(files):
    return {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}


def scope(proposal):
    namespace = NAMESPACE + ("-fixture" if proposal["fixture"] else "")
    return {"protocol": namespace, "plan_sha256": hashlib.sha256(json_bytes(proposal)).hexdigest(),
            **proposal["bindings"]}


def cached(root, entry, expected):
    try:
        if entry["files"] != expected:
            return None
        target = p2.active_path(root, entry["generation"], "timeline")
        if all(p2.file_sha(target / name) == checksum for name, checksum in expected.items()):
            return target
    except (AnalysisError, KeyError, OSError, TypeError):
        pass
    return None


def verify_approval(root, args, challenge):
    record = validate(read_json(args.approval_record), "approval")
    file_sha = p2.file_sha(args.signature, 8192)
    with args.signature.open("rb") as stream:
        data = stream.read(8193)
    if hashlib.sha256(data).hexdigest() != file_sha:
        raise AnalysisError("Adjustment signature changed during verification")
    with tempfile.TemporaryDirectory(prefix=".signature-", dir=root) as folder:
        signature = Path(folder) / "approval.sig"
        signature.write_bytes(data)
        p2.verify_signature(record, challenge, args.signers, signature, kind="timeline",
                            namespace=challenge["protocol"])
    return {"record": record, "signature_sha256": file_sha}


def review(proposal, report, conflicts):
    fps = proposal["config"]["fps"]
    lines = ["# Timeline review", "", f"Status: {report['status']}",
             f"Fixture: {'yes, synthetic tones without speech' if proposal['fixture'] else 'no'}",
             f"Source video duration: {proposal['source']['duration_seconds']} s",
             f"Composition: {proposal['duration_frames']} frames at {fps} fps", "",
             "The original recording is retained. The demonstration uses the reviewed source ranges and excludes source audio.",
             "Narration frame ranges are half-open, with separate intentional silence intervals.", "",
             "## Narration placement", ""]
    for row in proposal["narration"]:
        lines.append(f"- {row['id']}: {row['frames']} from source window {row['approved_source_seconds']} s.")
    lines += ["", "## Timing adjustments", ""]
    lines += [f"- {row['id']}: {row['kind']} at {row['start']}–{row['end']} s with rate {row['rate']}. "
              f"Adds {row['extra']} s. Evidence spans {row['evidence']['decoded_frames']} decoded frames."
              for row in proposal["adjustments"]] or ["- Retained footage plays at its original rate."]
    if trims := proposal["config"].get("trims"):
        lines += ["", "## Proposed source cuts", ""]
        for row in trims:
            a, b = row["frames"]
            lines.append(f"- Frames [{a}, {b}) | {a / fps:.3f}–{b / fps:.3f} s | {row['reason']}")
            for original, replacement in row.get("evidence_replacements", {}).items():
                lines.append(f"  - Compare `{original}` with retained source frame {replacement} "
                             f"({replacement / fps:.3f} s) before signing.")
    lines += ["", "## Conflicts and decisions", ""]
    lines += [f"- {row['segment_id'] or 'timeline'} / {row['resolution']}: {row['detail']}"
              for row in conflicts] or ["- No timing conflicts."]
    return ("\n".join(lines) + "\n").encode()


def finish(root, args, proposal):
    state = p2.state(root)
    challenge = scope(proposal)
    conflicts = list(proposal["conflicts"])
    needs_signature = bool(proposal["adjustments"] or proposal["config"].get("trims"))
    unresolved = any(row["resolution"] == "unresolved" for row in conflicts)
    plan_bytes = json_bytes(proposal)
    if args.action == "challenge":
        attempt = state.get("attempt", {})
        path = p2.active_path(root, attempt.get("generation"), "timeline") / "timeline-plan.json"
        if unresolved or not needs_signature or p2.file_sha(path) != challenge["plan_sha256"]:
            raise AnalysisError("Review a current, resolvable material adjustment plan first")
        return p2.approval_record(args.reviewer, challenge, kind="timeline",
                                  validator=lambda record: validate(record, "approval"))
    approval = None
    if needs_signature and not unresolved:
        if args.approval_record:
            try:
                approval = verify_approval(root, args, challenge)
            except (OSError, AnalysisError, ValueError) as exc:
                conflicts.append(issue("invalid_approval", None, str(exc)))
        else:
            conflicts.append(issue("approval_required", None, "An independent signature is required before publication."))
    elif args.approval_record and not needs_signature:
        conflicts.append(issue("unexpected_approval", None, "The supplied adjustment approval is stale for this plan."))
    if approval:
        conflicts = [{**row, "resolution": "approved", "detail": "Independent signature verified."}
                     if row["resolution"] == "approval_required" else row
                     for row in conflicts]
    blocked = any(row["resolution"] == "unresolved" for row in conflicts)
    publish = args.action in {"publish", "recover", "validate"} and not blocked
    status = "BLOCKED" if blocked else "VALIDATED" if publish else "APPROVED" if approval else "PROPOSED"
    report = validate({"version": 1, "status": status, "fixture": proposal["fixture"],
                       "production_ready": publish and not proposal["fixture"],
                       "plan_sha256": challenge["plan_sha256"], "approval": approval,
                       "provider_requests": 0, "paid_operations": 0, "conflicts": len(conflicts)}, "report")
    files = {"timeline-plan.json": plan_bytes, "timing-conflicts.json": json_bytes(validate(conflicts, "conflicts")),
             "timeline-review.md": review(proposal, report, conflicts), "timeline-report.json": json_bytes(report)}
    if publish:
        timeline = {**proposal, "status": "VALIDATED", "conflicts": conflicts, "approval": approval,
                    "plan_sha256": challenge["plan_sha256"], "production_ready": not proposal["fixture"]}
        files["timeline.json"] = json_bytes(validate(timeline, "timeline"))
    slot = "published" if publish else "attempt"
    expected = hashes(files)
    target = cached(root, state.get(slot, {}), expected) if not args.force or args.action == "validate" else None
    hit = target is not None
    if args.action == "validate":
        if not hit and not blocked:
            raise AnalysisError("No matching validated timeline. Review conflicts or publish against these inputs.")
    elif not hit:
        generation = p2.publish(root, "timeline", files)
        p2.switch_state(root, {**state, slot: {"generation": generation, "files": expected}})
        target = root / generation
    return {"status": status, "fixture": proposal["fixture"], "generation": str(target) if target else None,
            "cache_hit": hit, "provider_requests": 0, "paid_operations": 0}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    for field in ("source", "manifest", "p2-dir", "p3-dir", "voice-plan", "output-dir"):
        cli.add_argument(f"--{field}", required=True, type=Path)
    for field in ("config", "signers", "fixture-approval", "approval-record", "signature"):
        cli.add_argument(f"--{field}", type=Path)
    cli.add_argument("--force", action="store_true")
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("plan", "dry-run", "conflicts", "publish", "validate", "recover"):
        actions.add_parser(action)
    actions.add_parser("challenge").add_argument("--reviewer", required=True)
    return cli


def execute(args):
    if bool(args.signature) != bool(args.approval_record) or (
            not args.signers and (args.approval_record or not args.fixture_approval)):
        raise AnalysisError("Provide independent signer trust and both adjustment signature inputs when required")
    stages = (args.p2_dir, args.p3_dir, args.output_dir)
    if any(path.is_symlink() for path in stages):
        raise AnalysisError("Stage directories cannot be symlinks")
    args.p2_dir, args.p3_dir, args.output_dir = roots = tuple(path.resolve() for path in stages)
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i + 1:]):
        raise AnalysisError("Use separate, non-nested P2, P3 and P4 directories")
    if not args.p2_dir.is_dir() or not args.p3_dir.is_dir():
        raise AnalysisError("P2 and P3 directories must already exist")
    inputs = (args.source, args.manifest, args.voice_plan, args.config, args.signers,
              args.fixture_approval, args.approval_record, args.signature)
    for path in inputs:
        if path and (path.is_symlink() or not path.is_file() or path.resolve().is_relative_to(args.output_dir)):
            raise AnalysisError(f"Input must be a regular file outside the timeline workspace: {path.name}")
    if args.signers and any(args.signers.resolve().is_relative_to(root) for root in (*roots, ROOT)):
        raise AnalysisError("Signer trust must be maintained independently outside the repository and stage directories")
    args.source = args.source.resolve(strict=True)
    expected = p2.active_path(args.p3_dir, args.voice_plan.parent.name, "plan")
    if args.voice_plan.name != "voice-plan.json" or args.voice_plan.parent.resolve() != expected:
        raise AnalysisError("Use the published P3 voice plan from the audio run")
    cfg = config(args.config)
    with p2.workspace(args.p2_dir, args.source, args.manifest), p2.workspace(args.p3_dir, args.source, args.manifest), \
            p2.workspace(args.output_dir, args.source, args.manifest) as root:
        fd, log_path = tempfile.mkstemp(prefix="timeline-", suffix=".log", dir=root)
        with os.fdopen(fd, "wb") as log:
            try:
                result = finish(root, args, plan(args, cfg, log))
            except (AnalysisError, OSError, KeyError, TypeError, ValueError, wave.Error, EOFError, ZeroDivisionError) as exc:
                raise AnalysisError(f"{exc} (diagnostics: {log_path})") from exc
    return result


def main():
    try:
        result = execute(parser().parse_args())
    except (AnalysisError, OSError, ValueError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}), file=sys.stderr)
        return 1
    if result.get("kind") == "timeline":
        sys.stdout.buffer.write(p2.json_bytes(result))
    else:
        print(json.dumps(result))
    return 2 if result.get("status") == "BLOCKED" else 0


if __name__ == "__main__":
    sys.exit(main())
