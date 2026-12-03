"""Prepare, review, publish and validate P5 Remotion composition artifacts."""

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

from pipeline import editing_media as assets
from pipeline import editing_plan as decisions
from pipeline import media_analysis as media
from pipeline import semantic_analysis as p2
from pipeline import timeline_sync as p4
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, read_json

SOURCE = media.ROOT


def implementation_digest():
    names = ("pipeline/editing.py", "pipeline/editing_plan.py", "pipeline/editing_media.py", "pipeline/contracts.py",
             "schemas/editing.schema.json", "src/Root.tsx", "src/editing/geometry.ts",
             "src/editing/types.ts", "src/editing/Tutorial.tsx", "package-lock.json")
    return digest({name: media.file_hash(SOURCE / name, media.MAX_ARTIFACT_BYTES)[0] for name in names})


def review(plan, branding, captions, status):
    lines = ["# Editing review", "", f"Status: {status}", f"Timeline: `{plan['timeline_sha256']}`",
             f"Plan digest: `{digest(plan)}`", "",
             "Offline fixture with synthetic test tones and no spoken narration." if plan["fixture"]
             else "Production inputs have been validated. Preview and final-render approvals are downstream.",
             "The approved demonstration ranges are retained with approved narration. Demonstration source audio, music and sound effects are excluded.",
             f"Intro: {branding['intro_frames']} frames. Outro: {branding['outro_frames']} frames.",
             "Review branding.json and captions.json alongside editing-plan.json before signing.",
             f"Captions: {len(captions['segments'])} approved segments in a reserved {captions['position']} band.",
             "", "## Assembly", ""]
    intro = branding["intro_frames"]
    end = plan["output"]["duration_frames"] - branding["outro_frames"]
    for slot, start, stop in (("intro", 0, intro), ("demonstration", intro, end),
                              ("outro", end, plan["output"]["duration_frames"])):
        if start == stop:
            continue
        clip = plan["bookends"].get(slot)
        audio = (f"original audio from `{clip['asset']}` (SHA-256 `{clip['sha256']}`)" if clip
                 else "approved narration and intentional silence" if slot == "demonstration" else "silent title card")
        lines.append(f"- {slot.capitalize()} frames [{start}, {stop}) at {plan['output']['fps']} fps, {audio}.")
    lines += ["", "## Proposed effects", "",
              "Effect ranges are relative to the demonstration. Add the introduction length for complete-composition frames.", ""]
    for effect in plan["effects"]:
        proof = effect.get("evidence", {})
        citation = ", ".join(proof.get(key, "") for key in ("scene_id", "observation_id", "frame_id"))
        lines.append(f"- `{effect['id']}` / {effect['type']} / frames {effect['frames']} / "
                     + (f"evidence {citation}, target {effect['target']}" if proof else "content boundary"))
    if not plan["effects"]:
        lines.append("- No overlays or camera changes.")
    if plan["approval_required"]:
        lines += ["", "An independent editing signature must cover the exact plan digest before publication."]
    return ("\n".join(lines) + "\n").encode()


def scope(plan):
    return {"protocol": decisions.NAMESPACE + ("-fixture" if plan["fixture"] else ""),
            "plan_sha256": digest(plan), "timeline_sha256": plan["timeline_sha256"]}


def approval(args, plan, root):
    if not args.editing_approval:
        return None
    if not plan["approval_required"]:
        raise AnalysisError("Editing approval is stale for a plan that requires no signature")
    challenge = scope(plan)
    record = decisions.validate(read_json(args.editing_approval), "approval")
    signature_sha = p2.file_sha(args.editing_signature, 8192)
    with args.editing_signature.open("rb") as stream:
        data = stream.read(8193)
    if len(data) > 8192 or p4.hashes({"signature": data})["signature"] != signature_sha:
        raise AnalysisError("Editing signature changed during verification")
    with tempfile.TemporaryDirectory(prefix=".signature-", dir=root) as temp:
        signature = Path(temp) / "editing.sig"
        signature.write_bytes(data)
        if record["artifact_sha256"] != digest(challenge):
            raise AnalysisError("Editing approval is stale for the current plan")
        p2.verify_signature(record, challenge, args.signers, signature, kind="editing", namespace=challenge["protocol"])
    return {"record": record, "signature_sha256": signature_sha}


def composition(plan, branding, captions, timeline, proof, source_size, index_sha):
    intro = branding["intro_frames"]
    narration = [{"id": row["id"], "frames": [frame + intro for frame in row["frames"]],
                  "asset": f"audio/{i}.wav", "sha256": row["sha256"], "samples": row["samples"],
                  "sample_rate": row["sample_rate"], "spoken_narration": row["spoken_narration"]}
                 for i, row in enumerate(timeline["narration"])]
    silence = [[start + intro, stop + intro] for start, stop in timeline["silence"]]
    end = intro + timeline["duration_frames"]
    if intro and "intro" not in plan["bookends"]:
        silence.insert(0, [0, intro])
    if branding["outro_frames"] and "outro" not in plan["bookends"]:
        silence.append([end, plan["output"]["duration_frames"]])
    return {"version": 1, **plan["output"], "fixture": plan["fixture"], "content_start": intro,
            "content_frames": timeline["duration_frames"], "source_duration": timeline["source"]["duration_seconds"],
            "source_size": source_size, "source_audio": plan["source_audio"], "narration": narration, "silence": silence,
            "effects": plan["effects"], "branding": branding, "bookends": plan["bookends"], "captions": captions,
            "editing_plan_sha256": digest(plan), "timeline_sha256": plan["timeline_sha256"],
            "assets_sha256": index_sha, "editing_approval": proof}


def reports(plan, branding, captions, proof, document=None):
    status = "VALIDATED" if document else "AWAITING_APPROVAL" if plan["approval_required"] else "PROPOSED"
    result = {"version": 1, "status": status, "fixture": plan["fixture"],
              "production_ready": bool(document and not plan["fixture"]), "plan_sha256": digest(plan),
              "timeline_sha256": plan["timeline_sha256"], "branding_sha256": digest(branding),
              "captions_sha256": digest(captions), "composition_sha256": digest(document) if document else None,
              "approval": proof, "provider_requests": 0, "paid_operations": 0,
              "caption_placement": "reserved band disjoint from source and annotation viewport"}
    files = {name + ".json": p4.json_bytes(value) for name, value in (
        ("editing-plan", plan), ("branding", branding), ("captions", captions), ("composition-report", result))}
    files["editing-review.md"] = review(plan, branding, captions, status)
    if document:
        files["composition.json"] = p4.json_bytes(document)
    return files


def cache_hit(root, entry, build, plan, branding, captions, proof):
    try:
        generation = p2.active_path(root, entry["generation"], "composition")
        saved = read_json(generation / "composition.json")
        size = saved["source_size"]
        if (not isinstance(size, list) or len(size) != 2
                or any(type(side) is not int or not 1 <= side <= 8192 for side in size)):
            return None
        expected = build(size, saved["assets_sha256"])
        checksums = p4.hashes(reports(plan, branding, captions, proof, expected))
        if (saved != expected or entry["files"] != checksums or
                any(p2.file_sha(generation / name) != checksum for name, checksum in checksums.items())):
            return None
        assets.verify_assets(generation, expected)
        return generation
    except (AnalysisError, KeyError, OSError, TypeError, ValueError, ZeroDivisionError):
        return None


def store(root, state, files, staged=None):
    if staged is None:
        name = p2.publish(root, "editing-review", files)
        key = "attempt"
    else:
        name = p2.publish(staged, "composition", files)
        generation = staged / name
        (staged / "assets").rename(generation / "assets")
        (staged / "assets.tsv").rename(generation / "assets.tsv")
        media.sync_directory(generation)
        generation.rename(root / name)
        media.sync_directory(root)
        key = "published"
    p2.switch_state(root, {**state, key: {"generation": name, "files": p4.hashes(files)}})
    return root / name


def execute(args):
    stages = ("p2_dir", "p3_dir", "p4_dir", "output_dir")
    paths = tuple(getattr(args, key) for key in stages)
    if any(path.is_symlink() for path in paths):
        raise AnalysisError("Stage directories cannot be symlinks")
    roots = tuple(path.resolve() for path in paths)
    if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(roots) for b in roots[i + 1:]):
        raise AnalysisError("Use four separate, non-nested P2 through P5 workspaces")
    for key, path in zip(stages, roots):
        setattr(args, key, path)
    if any(not path.is_dir() for path in roots[:3]):
        raise AnalysisError("Published P2, P3 and P4 workspaces are required")
    pairs = ((args.timing_approval, args.timing_signature), (args.editing_approval, args.editing_signature))
    if any(bool(a) != bool(b) for a, b in pairs) or (not args.signers and (not args.fixture_approval or any(a for a, _ in pairs))):
        raise AnalysisError("Provide the relevant independent signer trust, approval records and signatures")
    for path in (args.source, args.manifest, args.voice_plan, args.timeline_config, args.fixture_approval,
                 args.signers, args.config, *(p for pair in pairs for p in pair)):
        if path and (path.is_symlink() or not path.is_file() or path.resolve().is_relative_to(args.output_dir)):
            raise AnalysisError(f"Expected a regular local input outside the P5 workspace: {path.name}")
    if args.signers and any(args.signers.resolve().is_relative_to(root) for root in (*roots, SOURCE)):
        raise AnalysisError("Trust must be maintained independently of the repository and stages")
    args.source = args.source.resolve(strict=True)
    p3_plan = p2.active_path(args.p3_dir, args.voice_plan.parent.name, "plan") / "voice-plan.json"
    if p3_plan != args.voice_plan.resolve():
        raise AnalysisError("Use the published P3 voice plan")
    timing = SimpleNamespace(**{**vars(args), "action": "validate", "approval_record": args.timing_approval,
                                "signature": args.timing_signature, "force": False})
    with contextlib.ExitStack() as stack:
        for root in roots:
            stack.enter_context(p2.workspace(root, args.source, args.manifest))
        with tempfile.NamedTemporaryFile(prefix="editing-", suffix=".log", dir=args.output_dir, delete=False) as log:
            try:
                return run_locked(args, timing, log)
            except (AnalysisError, OSError, ValueError, TypeError, KeyError, ZeroDivisionError,
                    wave.Error, EOFError, subprocess.SubprocessError) as exc:
                raise AnalysisError(f"{exc} (diagnostics: {log.name})") from exc


def run_locked(args, timing, log):
    root = args.output_dir
    original = args.source.stat()
    proposal = p4.plan(timing, p4.config(args.timeline_config), log)
    verified = p4.finish(args.p4_dir, timing, proposal)
    if verified["status"] != "VALIDATED":
        raise AnalysisError("P5 requires an active, validated P4 timeline and its exact timing approval")
    path = Path(verified["generation"]) / "timeline.json"
    timeline = p4.validate(read_json(path), "timeline")
    if timeline["duration_frames"] > assets.MAX_FRAMES:
        raise AnalysisError("Timeline exceeds the P5 frame count limit")
    bindings = timeline["bindings"]
    # P4 has already validated the full upstream chain under these same workspace locks.
    manifest = read_json(args.manifest)
    current = p2.state(args.p2_dir)
    review_dir, script = p2.active_review(args.p2_dir, current)
    if (p2.file_sha(args.manifest), current["review_files"]["script.json"]) != (
            bindings["evidence_sha256"], bindings["script_sha256"]):
        raise AnalysisError("P1 or P2 changed during composition planning")
    scenes = {row["id"]: row for row in read_json(review_dir / "scenes.json")["scenes"]}
    config = decisions.validate(read_json(args.config), "input") if args.config else {}
    bookends = {}
    for slot, name in config.get("bookends", {}).items():
        parent = args.config.resolve().parent
        clip = assets.local_file(parent / name, parent)
        if any(clip.is_relative_to(stage) for stage in (args.output_dir, args.p4_dir, args.p3_dir, args.p2_dir)):
            raise AnalysisError("Place bookend assets in an independent configuration directory")
        bookends[slot] = (clip, assets.inspect_bookend(clip, timeline["config"]["fps"],
                                                      timeline["config"]["timeout_seconds"], log))
    plan, branding, captions, logo = decisions.build(timeline, p2.file_sha(path), script, scenes, manifest,
                                                     args.config, implementation_digest(),
                                                     bookends={slot: clip for slot, (_, clip) in bookends.items()}, raw=config)
    if logo and any(logo[0].resolve().is_relative_to(stage) for stage in (args.output_dir, args.p4_dir, args.p3_dir, args.p2_dir)):
        raise AnalysisError("Place branding assets in an independent configuration directory")
    state = p2.state(root)
    if args.action == "challenge":
        planned = p2.active_path(root, state.get("attempt", {}).get("generation"), "editing-review")
        if not plan["approval_required"] or read_json(planned / "editing-plan.json") != plan:
            raise AnalysisError("Review the exact current editing plan before requesting an approval challenge")
        return p2.approval_record(args.reviewer, scope(plan), kind="editing",
                                  validator=lambda value: decisions.validate(value, "approval"))
    proof = approval(args, plan, root)
    if args.action == "plan":
        target = store(root, state, reports(plan, branding, captions, None))
        return response("AWAITING_APPROVAL" if plan["approval_required"] else "PROPOSED", target, timeline)
    if plan["approval_required"] and not proof:
        raise AnalysisError("Independent editing approval is required to publish this plan")

    def build(size, checksum):
        return composition(plan, branding, captions, timeline, proof, size, checksum)

    cached = None if args.force else cache_hit(root, state.get("published", {}), build, plan, branding, captions, proof)
    if cached:
        media.ensure_source_unchanged(args.source, original)
        return response("VALIDATED", cached, timeline, True)
    if args.action == "validate":
        raise AnalysisError("No matching validated composition or one of its assets was modified")
    with tempfile.TemporaryDirectory(prefix=".assets-", dir=root) as path:
        staged = Path(path)
        size, checksum = assets.stage_assets(staged, timeline, logo, log, bookends)
        document = build(size, checksum)
        assets.verify_assets(staged, document)
        if media.file_hash(args.source, media.MAX_SOURCE_BYTES)[0] != bindings["source_sha256"]:
            raise AnalysisError("Source fingerprint changed during composition publication")
        media.ensure_source_unchanged(args.source, original)
        target = store(root, state, reports(plan, branding, captions, proof, document), staged)
    return response("VALIDATED", target, timeline)


def response(status, root, timeline, hit=False):
    return {"status": status, "generation": str(root), "fixture": timeline["fixture"], "cache_hit": hit,
            "provider_requests": 0, "paid_operations": 0}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "manifest", "p2-dir", "p3-dir", "voice-plan", "p4-dir", "output-dir"):
        cli.add_argument(f"--{name}", required=True, type=Path)
    for name in ("config", "timeline-config", "fixture-approval", "signers",
                 "timing-approval", "timing-signature", "editing-approval", "editing-signature"):
        cli.add_argument(f"--{name}", type=Path)
    cli.add_argument("--force", action="store_true")
    actions = cli.add_subparsers(dest="action", required=True)
    for action in ("plan", "publish", "validate", "recover"):
        actions.add_parser(action)
    actions.add_parser("challenge").add_argument("--reviewer", required=True)
    return cli


def main():
    try:
        result = execute(parser().parse_args())
    except (AnalysisError, OSError, ValueError) as exc:
        print(json.dumps({"status": "FAIL", "error": str(exc)}), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(p2.json_bytes(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
