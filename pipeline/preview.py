"""P6 offline preview production, technical QA and independent V8 review."""

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from pipeline import editing as p5
from pipeline import editing_media
from pipeline import media_analysis as media
from pipeline import preview_quality as qa
from pipeline import preview_render as rendering
from pipeline import semantic_analysis as p2
from pipeline import timeline_sync as p4
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError

SCHEMA = media.ROOT / "schemas/preview.schema.json"
DEFAULTS = {"max_height": 720, "concurrency": 2, "timeout_seconds": 900,
            "max_output_bytes": 512 * 1024**2, "max_review_frames": 24, "crf": 20}
MAX_METADATA = 4 * 1024**2
NAMESPACE = "video-tutorial-preview"
ROUTES = {"ui_readability": "P5", "framing": "P5", "annotation_accuracy": "P5", "captions": "P5",
          "branding": "P5", "sensitive_exposure": "P5", "pronunciation": "P3",
          "semantic_sync": "P2", "evidence_coverage": "P1", "audio_quality": "P3"}
SOUND_CHECKS = {"pronunciation", "semantic_sync", "audio_quality"}


def validate(document, kind):
    schema = {"$defs": media.read_json(SCHEMA)["$defs"], "$ref": f"#/$defs/{kind}"}
    issue = next(Draft202012Validator(schema).iter_errors(document), None)
    if issue is not None:
        raise AnalysisError(f"Invalid preview {kind} at {'.'.join(map(str, issue.path)) or 'root'} ({issue.validator})")
    return document


def checksum(path, ceiling=MAX_METADATA):
    return p2.file_sha(path, ceiling)


def read(path):
    if path.is_symlink() or not path.is_file():
        raise AnalysisError(f"Expected a regular local artifact: {path.name}")
    with path.open("rb") as stream:
        data = stream.read(MAX_METADATA + 1)
    if len(data) > MAX_METADATA:
        raise AnalysisError(f"Preview metadata exceeds its storage limit: {path.name}")
    return json.loads(data)


def plan_for(generation, comp, timeline, config, provenance, policy):
    width, height = rendering.dimensions(comp["width"], comp["height"], config["max_height"])
    implementation = {name: checksum(media.ROOT / name) for name in (
        "pipeline/preview.py", "pipeline/preview_quality.py", "pipeline/preview_render.py", "schemas/preview.schema.json")}
    return {"version": 1, "fixture": comp["fixture"], "width": width, "height": height,
            "fps": comp["fps"], "frames": comp["duration_frames"], "config": config, "renderer": provenance,
            "policy_sha256": digest(policy), "implementation_sha256": digest(implementation),
            "bindings": {**timeline["bindings"],
                         "composition_sha256": checksum(generation / "composition.json"),
                         "editing_plan_sha256": checksum(generation / "editing-plan.json"),
                         "composition_report_sha256": checksum(generation / "composition-report.json"),
                         "timeline_sha256": comp["timeline_sha256"], "assets_sha256": comp["assets_sha256"],
                         "editing_approval_sha256": digest(comp["editing_approval"]),
                         "timing_approval_sha256": digest(timeline["approval"])}}


def publish(root, state, slot, prefix, files, material=None):
    name = f"{prefix}-{uuid.uuid4().hex}"
    with tempfile.TemporaryDirectory(prefix=".publish-", dir=root) as folder:
        staged = Path(folder)
        for filename, artifact in files.items():
            data = artifact.encode() if isinstance(artifact, str) else p4.json_bytes(artifact)
            if len(data) > MAX_METADATA:
                raise AnalysisError(f"Preview metadata exceeds its storage limit: {filename}")
            with (staged / filename).open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        hashes = {filename: checksum(staged / filename) for filename in files}
        if material:
            mp4, ceiling = material
            with mp4.open("rb") as movie:
                os.fsync(movie.fileno())
            hashes["preview.mp4"] = checksum(mp4, ceiling)
            mp4.rename(staged / "preview.mp4")
            (mp4.parent / "review-frames").rename(staged / "review-frames")
        media.sync_directory(staged)
        staged.rename(root / name)
        media.sync_directory(root)
    p2.switch_state(root, {**state, slot: {"generation": name, "files": hashes}})
    return root / name


def cache(root, state, plan):
    try:
        entry = state["published"]
        folder = p2.active_path(root, entry["generation"], "preview")
        expected = {"preview-plan.json", "preview-manifest.json", "quality-report.json", "quality-review.md",
                    "review-feedback.json", "review-frames.json", "preview.mp4"}
        if set(entry["files"]) != expected or read(folder / "preview-plan.json") != plan:
            return None
        for name, sha in entry["files"].items():
            limit = plan["config"]["max_output_bytes"] if name == "preview.mp4" else MAX_METADATA
            if checksum(folder / name, limit) != sha:
                return None
        report = read(folder / "quality-report.json")
        evidence = read(folder / "review-frames.json")
        manifest = read(folder / "preview-manifest.json")
        preview_sha = entry["files"]["preview.mp4"]
        if (report["status"] != "PASS" or report["preview_sha256"] != preview_sha
                or report["bytes"] != (folder / "preview.mp4").stat().st_size
                or evidence["preview_sha256"] != preview_sha or manifest != preview_manifest(plan, report, evidence)
                or len(evidence["images"]) > plan["config"]["max_review_frames"]
                or evidence["candidate_count"] != len(evidence["images"]) + len(evidence["omitted"])
                or evidence["image_bytes"] != sum(image["bytes"] for image in evidence["images"])):
            return None
        images = folder / "review-frames"
        if images.is_symlink() or not images.is_dir():
            return None
        names = set()
        for image in evidence["images"]:
            name = f"frame-{image['frame']:08d}"
            if image["id"] != name or not 0 <= image["frame"] < plan["frames"] or name in names:
                return None
            names.add(name)
            path = images / f"{name}.png"
            if checksum(path, image["bytes"]) != image["sha256"] or path.stat().st_size != image["bytes"]:
                return None
        if {p.name for p in images.iterdir()} != {name + ".png" for name in names}:
            return None
        return folder
    except (AnalysisError, OSError, KeyError, TypeError, ValueError):
        return None


def preview_manifest(plan, report, evidence):
    return {"version": 1, "fixture": plan["fixture"], "preview_plan_sha256": digest(plan),
            "preview_sha256": report["preview_sha256"], "bytes": report["bytes"],
            "quality_report_sha256": digest(report), "review_frames_sha256": digest(evidence),
            "width": plan["width"], "height": plan["height"], "frames": plan["frames"], "fps": plan["fps"]}


def findings_with_evidence(report, evidence):
    for item in report["findings"]:
        if item["frames"]:
            a, b = item["frames"]
            item["evidence"] = [row["id"] for row in evidence["images"] if a <= row["frame"] < b]
    return report


def markdown(report, evidence):
    lines = ["# Preview quality review", "",
             f"Technical result: {report['status']}", f"Preview SHA-256: `{report['preview_sha256']}`",
             f"Fixture: {'yes, synthetic test tones' if report['fixture'] else 'no'}",
             f"Review frames: {len(evidence['images'])}; image bytes: {evidence['image_bytes']}; omitted: {len(evidence['omitted'])}",
             "", "Measured technical timing does not establish semantic synchronization.",
             "Human review is pending. All qualitative checks are NOT RUN until reviewed.", "", "## Technical findings", ""]
    for note in report["findings"]:
        cited = ", ".join(note["evidence"]) or "no sampled frame"
        lines.append(f"- `{note['id']}` · {note['status']} · {note['severity']} · {cited}")
        if note["status"] in ("FAIL", "REVIEW"):
            lines.append(f"  {note['correction']} Return stage: {note['return_stage']}.")
    return "\n".join(lines) + "\n"


def pending_feedback(comp=None):
    keys = [*ROUTES, *(["original_bookends"] if (comp or {}).get("branding", {}).get("bookends") else [])]
    return {"version": 1, "decision": "pending", "checks": [
        {"id": key, "status": "NOT RUN", "note": "Independent review pending.", "evidence": []} for key in keys]}


def feedback_for(path, plan, report, evidence, comp):
    feedback = validate(read(path), "feedback")
    seen = set()
    valid_visual = {image["id"] for image in evidence["images"]}
    valid_audio = {f"audio:{row['id']}" for row in comp["narration"]}
    bookends = comp.get("branding", {}).get("bookends", {})
    # Distinct evidence IDs avoid collisions with narration segment IDs.
    bookend_audio = {f"audio:bookend-{role}" for role in bookends}
    if valid_audio & bookend_audio:
        raise AnalysisError("Reserved bookend audio evidence ID conflicts with narration")
    narration_audio = set(valid_audio)
    valid_audio |= bookend_audio
    if not bookends and any(note["id"] == "original_bookends" for note in feedback["checks"]):
        raise AnalysisError("No original bookends are present to review")
    for note in feedback["checks"]:
        key = note["id"]
        refs = set(note["evidence"])
        if key in seen or not refs <= valid_visual | valid_audio:
            raise AnalysisError("Review checks use duplicate IDs or unverifiable evidence references.")
        if plan["fixture"] and key in SOUND_CHECKS and note["status"] != "NOT RUN":
            raise AnalysisError("Synthetic tones cannot verify qualitative narration or semantic sync.")
        if key == "original_bookends" and note["status"] == "PASS":
            if not bookends or not bookend_audio <= refs:
                raise AnalysisError("Original bookend review requires both original audio and relevant visual evidence")
            for role, clip in bookends.items():
                start = 0 if role == "intro" else comp["content_start"] + comp["content_frames"]
                if not any(image["id"] in refs and start <= int(image["id"].split("-")[-1]) < start + clip["frames"]
                           for image in evidence["images"]):
                    raise AnalysisError("Review each original bookend using a cited frame within its window")
        if note["status"] == "PASS":
            needed = narration_audio if key in SOUND_CHECKS else valid_visual
            if not refs & needed or (key == "semantic_sync" and not refs & valid_visual):
                raise AnalysisError("A qualitative PASS requires the relevant reviewed evidence.")
        seen.add(key)
    if feedback["decision"] == "approve":
        if report["status"] != "PASS" or any(row["blocks_approval"] for row in report["findings"]):
            raise AnalysisError("Mandatory technical findings block preview approval.")
        required = set(ROUTES) - (SOUND_CHECKS if plan["fixture"] else set())
        if bookends:
            required.add("original_bookends")
        passed = {row["id"] for row in feedback["checks"] if row["status"] == "PASS"}
        if passed != required:
            raise AnalysisError("Approval requires independently reviewed PASS results for all applicable qualitative checks.")
    elif not any(row["status"] == "FAIL" for row in feedback["checks"]):
        raise AnalysisError("Rejection or revision requires at least one specific failed check.")
    return feedback


def scope_for(plan, report, evidence, feedback):
    return {"version": 1, "protocol": NAMESPACE + ("-fixture" if plan["fixture"] else ""),
            "fixture": plan["fixture"], "decision": feedback["decision"], **plan["bindings"],
            "preview_sha256": report["preview_sha256"], "quality_report_sha256": digest(report),
            "review_frames_sha256": digest(evidence), "rendering_configuration_sha256": digest(plan),
            "review_feedback_sha256": digest(feedback)}


def signature_record(args, scope, root):
    record = validate(read(args.record), "approval")
    signature_sha = checksum(args.signature, 8192)
    with args.signature.open("rb") as stream:
        data = stream.read(8193)
    if p4.hashes({"signature": data})["signature"] != signature_sha:
        raise AnalysisError("Review signature changed during validation.")
    with tempfile.TemporaryDirectory(prefix=".review-", dir=root) as directory:
        saved = Path(directory) / "preview.sig"
        saved.write_bytes(data)
        if record["artifact_sha256"] != digest(scope):
            raise AnalysisError("Stale preview signature or mismatched preview, QA report or feedback.")
        p2.verify_signature(record, scope, args.review_signers, saved, kind="preview", namespace=scope["protocol"])
    decision = scope["decision"]
    status = {"approve": "FIXTURE_APPROVED" if scope["fixture"] else "APPROVED",
              "reject": "REJECTED", "revision_requested": "REVISION_REQUESTED"}[decision]
    return {"version": 1, "status": status, "production_approved": status == "APPROVED",
            "fixture": scope["fixture"], "scope": scope, "record": record, "signature_sha256": signature_sha}


def routes(rows, feedback=None):
    notes = [row for row in rows if row["status"] in ("FAIL", "REVIEW")]
    if feedback and feedback["decision"] != "pending":
        notes.extend(qa.finding(row["id"], "qualitative", "FAIL", "independently reviewed",
                                row["note"], row["note"], stage="P5" if row["id"] == "original_bookends" else ROUTES[row["id"]], evidence=row["evidence"])
                     for row in feedback["checks"] if row["status"] == "FAIL")
    by_stage = {}
    for row in notes:
        by_stage.setdefault(row["return_stage"], []).append(row)
    return [{"stage": stage, "findings": findings} for stage, findings in sorted(by_stage.items())]


def response(status, folder, **result):
    return {"status": status, "generation": str(folder), "provider_requests": 0, "paid_operations": 0, **result}


def current_review(root, state, plan, report, evidence):
    try:
        entry = state["review"]
        path = p2.active_path(root, entry["generation"], "preview-review")
        for name in ("review-feedback.json", "preview-approval.json"):
            if checksum(path / name) != entry["files"][name]:
                return None
        feedback = read(path / "review-feedback.json")
        record = read(path / "preview-approval.json")
        if record["scope"] == scope_for(plan, report, evidence, feedback):
            return feedback
    except (AnalysisError, OSError, KeyError, TypeError, ValueError):
        pass
    return None


def analyze(path, plan, comp, timeline, generation, args, policy, log):
    return qa.analyze(path, plan, comp, timeline, generation, args.source, policy, log)


def run_locked(args, root, generation, comp, timeline, scenes, plan, browser, policy, log):
    state = p2.state(root)
    if args.action == "plan":
        saved = publish(root, state, "plan", "preview-plan", {"preview-plan.json": plan})
        return response("PLANNED", saved, fixture=plan["fixture"])
    old = cache(root, state, plan)
    if args.action in ("render", "recover"):
        if old and not args.force:
            return inspect(old, True)
        with tempfile.TemporaryDirectory(prefix=".render-", dir=root) as directory:
            try:
                output = rendering.render(Path(directory), plan, comp, generation / "assets", browser, log)
                report = analyze(output, plan, comp, timeline, generation, args, policy, log)
                if report["status"] == "FAIL":
                    saved = publish(root, state, "attempt", "preview-failure",
                                    {"preview-plan.json": plan, "quality-report.json": report})
                    return response("FAIL", saved, routes=routes(report["findings"]))
                evidence = rendering.evidence(output, Path(directory), plan, comp, timeline, scenes, report, policy, log)
                findings_with_evidence(report, evidence)
            except (AnalysisError, OSError, subprocess.SubprocessError) as exc:
                note = qa.finding("preview_execution", "technical", "FAIL", "complete preview",
                                  "see local diagnostic log", "Resolve the render or evidence error and recover.")
                report = {"version": 1, "status": "FAIL", "findings": [note]}
                publish(root, state, "attempt", "preview-failure", {"preview-plan.json": plan, "quality-report.json": report})
                raise AnalysisError(str(exc)) from exc
            files = {"preview-plan.json": plan, "preview-manifest.json": preview_manifest(plan, report, evidence),
                     "quality-report.json": report, "quality-review.md": markdown(report, evidence),
                     "review-feedback.json": pending_feedback(comp), "review-frames.json": evidence}
            saved = publish(root, state, "published", "preview", files, (output, plan["config"]["max_output_bytes"]))
            return inspect(saved, False)
    if args.action == "route" and args.attempt:
        entry = state.get("attempt", {})
        failed = p2.active_path(root, entry.get("generation"), "preview-failure")
        if (checksum(failed / "quality-report.json") != entry["files"]["quality-report.json"]
                or read(failed / "preview-plan.json") != plan):
            raise AnalysisError("No current failed preview attempt.")
        return response("FAIL", failed, routes=routes(read(failed / "quality-report.json")["findings"]))
    if not old:
        raise AnalysisError("No intact validated preview matches the active dependencies and policy.")
    report = read(old / "quality-report.json")
    evidence = read(old / "review-frames.json")
    if args.action == "verify":
        checked = analyze(old / "preview.mp4", plan, comp, timeline, generation, args, policy, log)
        if findings_with_evidence(checked, evidence) != report:
            raise AnalysisError("Recomputed technical quality differs from the saved quality report.")
        return inspect(old, True)
    if args.action in ("inspect", "evidence"):
        return inspect(old, True)
    if args.action == "route":
        return response(report["status"], old, routes=routes(report["findings"], current_review(root, state, plan, report, evidence)))

    feedback = feedback_for(args.feedback, plan, report, evidence, comp)
    scope = scope_for(plan, report, evidence, feedback)
    if args.action == "challenge":
        return p2.approval_record(args.reviewer, scope, kind="preview",
                                  validator=lambda value: validate(value, "approval"))
    record = signature_record(args, scope, root)
    if args.action == "verify-approval":
        entry = state.get("review", {})
        saved = p2.active_path(root, entry.get("generation"), "preview-review")
        for name, value in (("preview-approval.json", record), ("review-feedback.json", feedback)):
            if checksum(saved / name) != entry["files"].get(name) or read(saved / name) != value:
                raise AnalysisError("No matching independently signed preview review was published.")
    else:
        saved = publish(root, state, "review", "preview-review",
                        {"preview-approval.json": record, "review-feedback.json": feedback})
    return response(record["status"], saved, production_approved=record["production_approved"],
                    routes=routes(report["findings"], feedback))


def inspect(folder, hit):
    manifest = read(folder / "preview-manifest.json")
    evidence = read(folder / "review-frames.json")
    return response("PASS", folder, cache_hit=hit, **manifest, review_frames=len(evidence["images"]),
                    image_bytes=evidence["image_bytes"], omitted=len(evidence["omitted"]))


def execute(args):
    roots = tuple(path.resolve() for path in (args.p2_dir, args.p3_dir, args.p4_dir, args.p5_dir, args.output_dir))
    if any(path.is_symlink() for path in (args.p2_dir, args.p3_dir, args.p4_dir, args.p5_dir, args.output_dir)):
        raise AnalysisError("Stage directories may not be symlinks.")
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i + 1:]):
        raise AnalysisError("Use distinct, non-nested workspaces for P2 through P6.")
    for path in (args.preview_config, args.review_signers, getattr(args, "feedback", None),
                 getattr(args, "record", None), getattr(args, "signature", None)):
        if path and (path.is_symlink() or not path.is_file() or path.resolve().is_relative_to(roots[-1])):
            raise AnalysisError("Preview configuration and reviewer inputs must be regular files outside the P6 workspace.")
    if args.review_signers and any(args.review_signers.resolve().is_relative_to(root) for root in (*roots, media.ROOT)):
        raise AnalysisError("Preview review trust must be maintained independently of the repository and stage workspaces.")
    args.p2_dir, args.p3_dir, args.p4_dir, args.p5_dir, args.output_dir = roots
    before = [digest(p2.state(root)) for root in roots[:-1]]
    p5_args = SimpleNamespace(**{**vars(args), "output_dir": args.p5_dir, "action": "validate", "force": False})
    validated = p5.execute(p5_args)
    generation = Path(validated["generation"])
    args.source = p5_args.source
    config = validate({**DEFAULTS, **(read(args.preview_config) if args.preview_config else {})}, "config")
    policy = media.read_json(qa.POLICY)
    browser, provenance = rendering.renderer(args.chromium)
    with contextlib.ExitStack() as stack:
        for workspace in roots:
            stack.enter_context(p2.workspace(workspace, args.source, args.manifest))
        root = args.output_dir
        if before != [digest(p2.state(workspace)) for workspace in roots[:-1]]:
            raise AnalysisError("An upstream generation changed during P6 validation. Retry using the current artifacts.")
        active = p2.state(args.p5_dir)["published"]
        expected_files = {"editing-plan.json", "branding.json", "captions.json", "composition-report.json",
                          "editing-review.md", "composition.json"}
        if (active["generation"] != generation.name or set(active["files"]) != expected_files
                or any(checksum(generation / name) != sha for name, sha in active["files"].items())):
            raise AnalysisError("P5 composition changed after validation.")
        comp = read(generation / "composition.json")
        editing_media.verify_assets(generation, comp)
        timeline_folder = p2.active_path(args.p4_dir, p2.state(args.p4_dir)["published"]["generation"], "timeline")
        if checksum(timeline_folder / "timeline.json") != comp["timeline_sha256"]:
            raise AnalysisError("P4 timeline changed after validation.")
        timeline = read(timeline_folder / "timeline.json")
        review_dir = p2.active_path(args.p2_dir, p2.state(args.p2_dir)["review"], "review")
        if checksum(review_dir / "scenes.json") != timeline["bindings"]["scenes_sha256"]:
            raise AnalysisError("P2 scenes changed after validation.")
        scenes = read(review_dir / "scenes.json")["scenes"]
        plan = plan_for(generation, comp, timeline, config, provenance, policy)
        with tempfile.NamedTemporaryFile(prefix="preview-", suffix=".log", dir=root, delete=False) as log:
            try:
                return run_locked(args, root, generation, comp, timeline, scenes, plan, browser, policy, log)
            except (AnalysisError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                raise AnalysisError(f"{exc} (diagnostics: {log.name})") from exc


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "manifest", "p2-dir", "p3-dir", "voice-plan", "p4-dir", "p5-dir", "output-dir"):
        cli.add_argument(f"--{name}", required=True, type=Path)
    for name in ("config", "timeline-config", "fixture-approval", "signers", "timing-approval",
                 "timing-signature", "editing-approval", "editing-signature", "preview-config", "chromium"):
        cli.add_argument(f"--{name}", type=Path)
    cli.add_argument("--review-signers", type=Path)
    cli.add_argument("--force", action="store_true")
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("plan", "render", "recover", "verify", "inspect", "evidence"):
        actions.add_parser(action)
    actions.add_parser("route").add_argument("--attempt", action="store_true")
    challenger = actions.add_parser("challenge")
    challenger.add_argument("--reviewer", required=True)
    challenger.add_argument("--feedback", required=True, type=Path)
    for action in ("review", "verify-approval"):
        signed = actions.add_parser(action)
        for name in ("feedback", "record", "signature"):
            signed.add_argument(f"--{name}", required=True, type=Path)
    return cli


def main():
    cli = parser()
    args = cli.parse_args()
    if args.action in ("review", "verify-approval") and not args.review_signers:
        cli.error("Independent --review-signers is required.")
    if args.force and args.action not in ("render", "recover"):
        cli.error("--force applies only to render or recover.")
    try:
        result = execute(args)
    except (AnalysisError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(p2.json_bytes(result))
    return 2 if result.get("status") in {"FAIL", "REJECTED", "REVISION_REQUESTED"} else 0


if __name__ == "__main__":
    sys.exit(main())
