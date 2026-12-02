"""Manage and resume isolated V0–V9 tutorial projects without paid or external media operations."""

import argparse
import hashlib
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

from pipeline import editing_media, media_analysis as media, preview
from pipeline import project_store as store, semantic_analysis as p2, voice_production as p3
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, read_json
from pipeline.production_stages import IMPLEMENTATIONS, INPUTS, STAGES, Pending, StageIO

SCHEMA = media.ROOT / "schemas/project.schema.json"
VERSION = 1
BUDGETS = {"context_bytes": 48000, "command_output_bytes": 65536, "subprocesses_per_stage": 200, "stage_seconds": 1800}
KINDS = {"V2": "reasoning", "V3": "human", "V8": "human"}
STAGE_OUTPUTS = {
    "V0": "media metadata", "V1": "timestamped evidence", "V2": "reviewable narration",
    "V3": "signed narration decision", "V4": "verified audio manifest", "V5": "synchronized timeline",
    "V6": "validated composition", "V7": "decoded preview and QA evidence", "V8": "signed preview decision",
    "V9": "verified final video, manifest and optional captions",
}
FILES = {name: stage for stage, names in INPUTS.items() for name in names}
REASONING_REFERENCES = {"V2": "video-tutorial/SKILL.md → semantic evidence procedure",
                        "V6": "video-tutorial/SKILL.md → P5 editing and composition",
                        "V7": "video-tutorial/SKILL.md → P6 preview quality",
                        "V8": "video-tutorial/SKILL.md → P6 independent review"}


def validate(document, kind):
    schema = {"$defs": read_json(SCHEMA)["$defs"], "$ref": f"#/$defs/{kind}"}
    error = next(Draft202012Validator(schema).iter_errors(document), None)
    if error:
        raise AnalysisError(f"Invalid {kind} configuration at {'.'.join(map(str, error.path)) or 'root'} ({error.validator})")
    return document


def external(path, base):
    if path is None:
        return None
    store.regular(path)
    resolved = path.resolve()
    if resolved.is_relative_to(base.resolve()) or resolved.is_relative_to(media.ROOT):
        raise AnalysisError("Reviewer trust must be maintained outside project storage and the repository")
    return resolved


def load(root):
    for directory in store.ROOTS:
        path = root / directory
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise AnalysisError("Managed project directories must be local directories")
    meta = validate(read_json(store.regular(root / "project.json")), "project")
    if meta["id"] != root.name or digest(meta["brief"]) != meta["brief_sha256"]:
        raise AnalysisError("Project identity or brief binding is invalid")
    state = read_json(store.regular(root / "orchestration.json"))
    if state.get("version") != VERSION or state.get("identity") != meta["identity"]:
        raise AnalysisError("Project state does not belong to this project")
    return meta, state


def initialize(base, name, source, brief, fixture, budgets):
    root = store.project(base, name)
    base = base.resolve()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.exists() or source.resolve().is_relative_to(root):
        raise AnalysisError("Project already exists or source is already inside it")
    p2.options(brief, {})
    with tempfile.TemporaryDirectory(prefix=".init-", dir=base) as folder:
        staged = Path(folder) / name
        (staged / "inputs").mkdir(mode=0o700, parents=True)
        fingerprint = store.transfer(source, staged / "inputs/source", media.MAX_SOURCE_BYTES)
        metadata = validate({"version": VERSION, "id": name, "identity": uuid.uuid4().hex, "fixture": fixture,
                             "brief": brief, "brief_sha256": digest(brief), "source": fingerprint,
                             "budgets": {**BUDGETS, **budgets}}, "project")
        store.atomic(staged / "project.json", metadata)
        store.atomic(staged / "orchestration.json", {"version": VERSION, "identity": metadata["identity"],
                                                      "receipts": {}, "revisions": {}, "pending": None, "running": None})
        store.record(staged, "initialized", fixture=fixture, brief_sha256=metadata["brief_sha256"])
        media.sync_directory(staged / "inputs")
        media.sync_directory(staged)
        staged.rename(root)
        media.sync_directory(base)
    return {"project": name, "source": metadata["source"], "fixture": fixture, "status": "PASS"}


def artifact_refs(root, artifacts):
    return {key: {"path": path.relative_to(root).as_posix(), "sha256": store.sha(path)}
            for key, path in artifacts.items()}


@lru_cache(maxsize=32)
def binary_checksum(path, identity):
    return store.sha(path)


def tools_for(io, stage):
    names = {"V0": ("ffprobe",), "V1": ("ffmpeg", "ffprobe"), "V4": ("ffmpeg", "ffprobe"),
             "V5": ("ffmpeg", "ffprobe"), "V6": ("ffmpeg", "ffprobe"),
             "V7": ("ffmpeg", "ffprobe", "node", "chromium"),
             "V9": ("ffmpeg", "ffprobe", "node", "chromium")}.get(stage, ())
    values = {}
    for name in names:
        binary = ((io.settings.chromium or shutil.which("chromium") or shutil.which("google-chrome"))
                  if name == "chromium" else shutil.which(name))
        if not binary:
            values[name] = None
            continue
        path = Path(binary).resolve(strict=True)
        info = path.stat()
        values[name] = binary_checksum(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    return values


def key_for(io, stage, state, earlier):
    meta = io.meta
    files = {name: store.sha(path) if (path := io.input(name)) else None for name in INPUTS[stage]}
    if stage == "V4" and io.input("imports.json"):
        for name in read_json(io.input("imports.json")).values():
            if not isinstance(name, str) or not name.startswith("manual/"):
                raise AnalysisError("Manual audio imports must stay in the project")
            files[f"import/{name}"] = store.sha(store.safe_path(io.path("inputs"), name))
    binding = {"version": VERSION, "stage": stage, "identity": meta["identity"],
               "fixture": meta["fixture"], "previous": earlier, "input_sha256": files,
               "revision": state["revisions"].get(stage, {}).get("number", 0),
               "implementation": digest({name: store.sha(media.ROOT / name) for name in IMPLEMENTATIONS[stage]})}
    if stage == "V2":
        binding["brief_sha256"] = meta["brief_sha256"]
        binding["skill_sha256"] = hashlib.sha256(p2.p2_skill_bytes()).hexdigest()
    if stage in {"V3", "V8"}:
        signer = io.signers if stage == "V3" else io.review_signers
        binding["trust_sha256"] = store.sha(signer) if signer else None
        if stage == "V3" and not meta["fixture"]:
            binding["reviewer"] = io.settings.reviewer
    if stage == "V4":
        # P3 binds selection and spending scope to the absolute workspace.
        binding["workspace_sha256"] = digest(str(io.path("p3")))
    tools = tools_for(io, stage)
    if tools:
        binding["toolchain"] = tools
    return binding


def intact(io, stage, receipt):
    root = io.root
    refs = receipt["artifacts"]
    for row in refs.values():
        if store.sha(store.safe_path(root, row["path"])) != row["sha256"]:
            return False
    if stage == "V1":
        p2.evidence(io.source, store.safe_path(root, refs["manifest"]["path"]))
    if stage == "V2":
        state, context = p2.current_context(io.path("p2"), io.source, io.dep("V1", "manifest"))
        folder, _ = p2.active_review(io.path("p2"), state)
        if folder / "script.json" != root / refs["script"]["path"]:
            return False
    if stage == "V3":
        if not io.signers:
            return False
        if io.meta["fixture"]:
            record = read_json(root / refs["record"]["path"])
            if record.get("reviewer") != "offline-fixture":
                return False
            p2.verify_signature(record, io.fixture_scope(), io.signers, root / refs["signature"]["path"],
                                kind="script", namespace="video-tutorial-narration-fixture")
        else:
            current, context = p2.current_context(io.path("p2"), io.source, io.dep("V1", "manifest"))
            approved = p2.active_path(io.path("p2"), current["approval"], "approval")
            if approved / "script-approval.json" != root / refs["record"]["path"]:
                return False
            p2.check_approval(io.path("p2"), current, p2.approval_artifact(io.path("p2"), current, context), io.signers)
    if stage == "V4":
        audio = root / refs["audio"]["path"]
        state = p2.state(io.path("p3"))
        if (p2.active_path(io.path("p3"), state["audio"], "audio") / "audio.json" != audio
                or state["audio_sha256"] != refs["audio"]["sha256"]):
            return False
        for clip in read_json(audio)["segments"]:
            if not p3.cache_entry(io.path("p3"), clip["cache_key"]):
                return False
    if stage in {"V5", "V6", "V7", "V8"}:
        dir_name, slot, prefix, name = {
            "V5": ("p4", "published", "timeline", "timeline"),
            "V6": ("p5", "published", "composition", "composition"),
            "V7": ("p6", "published", "preview", "preview"),
            "V8": ("p6", "review", "preview-review", "record"),
        }[stage]
        state = p2.state(io.path(dir_name))
        entry = state[slot]
        generation = p2.active_path(io.path(dir_name), entry["generation"], prefix)
        if generation != (root / refs[name]["path"]).parent:
            return False
        if stage == "V7":
            return bool(preview.cache(io.path("p6"), state, preview.read(root / refs["plan"]["path"])))
        for file, checksum in entry["files"].items():
            if store.sha(store.safe_path(generation, file)) != checksum:
                return False
        if stage == "V6":
            editing_media.verify_assets(generation, read_json(root / refs[name]["path"]))
        if stage == "V8":
            if not io.review_signers:
                return False
            plan = preview.read(io.dep("V7", "plan"))
            report = preview.read(io.dep("V7", "report"))
            evidence = preview.read(io.dep("V7", "evidence"))
            comp = read_json(io.dep("V6", "composition"))
            feedback = preview.feedback_for(io.input("feedback.json"), plan, report, evidence, comp)
            expected = "FIXTURE_APPROVED" if io.meta["fixture"] else "APPROVED"
            record = preview.read(root / refs["record"]["path"])
            scope = preview.scope_for(plan, report, evidence, feedback)
            if (record["status"] != expected or scope["decision"] != "approve" or record["scope"] != scope
                    or record["record"] != preview.read(io.input("preview-record.json"))
                    or record["signature_sha256"] != store.sha(io.input("preview.sig"), 8192)):
                return False
            p2.verify_signature(record["record"], scope, io.review_signers, io.input("preview.sig"),
                                kind="preview", namespace=scope["protocol"])
    return True


def scan(root, meta, state, settings, stop=None):
    valid = {}
    rows = []
    previous = None
    missing = False
    io = StageIO(root, meta, settings, valid)
    if store.source_fingerprint(io.source) != meta["source"]:
        raise AnalysisError("Original source hash changed. Use an explicit source revision.")
    for stage in STAGES:
        key = None
        if missing:
            rows.append({"stage": stage, "status": "WAITING", "artifacts": {}})
        else:
            key = key_for(io, stage, state, previous)
            receipt = state["receipts"].get(stage)
            try:
                matches = bool(receipt and receipt["binding"] == key and intact(io, stage, receipt))
            except (AnalysisError, ValueError, OSError, KeyError, TypeError, AttributeError):
                matches = False
            if matches:
                valid[stage] = receipt["artifacts"]
                previous = digest({"binding": key, "artifacts": receipt["artifacts"]})
                rows.append({"stage": stage, "status": "VALID", "binding": digest(key), "artifacts": valid[stage]})
            else:
                missing = True
                rows.append({"stage": stage, "status": "STALE" if receipt else "PENDING",
                             "binding": digest(key), "artifacts": {}})
        if stage == stop:
            break
    return rows, io


def view(rows, state):
    row = next((row for row in rows if row["status"] != "VALID"), None)
    if row is None:
        return {"stage": None, "kind": "complete", "reason": "All selected dependencies are valid."}
    stage = row["stage"]
    pending = state.get("pending")
    revision = state["revisions"].get(stage, {})
    if revision.get("awaiting"):
        return {"stage": stage, "kind": "revision", "reason": revision["note"]}
    if pending and pending["stage"] == stage and pending["binding"] == row.get("binding"):
        return {"stage": stage, "kind": pending["kind"], "reason": pending["reason"],
                "review_artifacts": pending.get("review_artifacts", {})}
    return {"stage": stage, "kind": KINDS.get(stage, "deterministic"), "reason": row["status"]}


def save_state(root, state):
    store.atomic(root / "orchestration.json", state)


def invoke(root, meta, state, io, stage):
    index = STAGES.index(stage)
    previous = None
    if index:
        prior = state["receipts"][STAGES[index - 1]]
        previous = digest({"binding": prior["binding"], "artifacts": prior["artifacts"]})
    binding = key_for(io, stage, state, previous)
    state["running"] = {"stage": stage, "binding": digest(binding)}
    save_state(root, state)
    meter = store.Meter(meta["budgets"]["subprocesses_per_stage"], meta["budgets"]["stage_seconds"])
    try:
        with meter:
            artifacts, accounting = getattr(io, stage.lower())()
        state["receipts"][stage] = {"binding": binding, "artifacts": artifact_refs(root, artifacts)}
        state["pending"] = None
        result = {"status": "PASS", "stage": stage, "artifacts": state["receipts"][stage]["artifacts"]}
    except Pending as blocked:
        accounting = blocked.details
        evidence = {}
        for field in ("generation", "analysis_context", "voice_plan"):
            value = accounting.get(field)
            if value and Path(value).is_relative_to(root):
                evidence[field] = Path(value).relative_to(root).as_posix()
        state["pending"] = {"stage": stage, "kind": blocked.kind, "binding": digest(binding), "reason": str(blocked),
                            "review_artifacts": evidence}
        result = {"status": "BLOCKED", "stage": stage, "kind": blocked.kind, "reason": str(blocked),
                  "review_artifacts": evidence}
    except (AnalysisError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        accounting = {}
        result = {"status": "FAIL", "stage": stage, "reason": str(exc)}
    state["running"] = None
    metrics = {**meter.metrics(), **{field: accounting[field] for field in (
        "text_context_bytes", "image_count", "image_bytes", "reported_usage", "cached_segments", "cache_hit",
        "planned_requests", "reserved_requests", "attempted_requests", "confirmed_responses", "unknown_outcomes",
        "actual_cost_microusd", "render_stage_seconds", "review_frames", "omitted", "output_bytes") if field in accounting}}
    metrics["stage_response_bytes"] = len(p2.json_bytes(result))
    store.record(root, "stage_invocation", stage=stage, status=result["status"], metrics=metrics,
                 binding=digest(binding), reason=result.get("reason"))
    save_state(root, state)
    return result


def context_plan(root, meta, state, rows, io):
    next_action = view(rows, state)
    stage = next_action["stage"]
    index = STAGES.index(stage) if stage else len(STAGES)
    context = {"project": meta["id"], "fixture": meta["fixture"], "brief": meta["brief"],
               "source_sha256": meta["source"]["sha256"], "next": next_action,
               "expected_output": STAGE_OUTPUTS.get(stage), "skill_reference": REASONING_REFERENCES.get(stage),
               "dependencies": {key: io.artifacts[key] for key in STAGES[max(0, index - 2):index] if key in io.artifacts},
               "budgets": meta["budgets"], "images": [], "image_bytes": 0,
               "omitted": ["source video", "full logs", "unrelated stage artifacts", "full preview video"],
               "model_calls_observed": None, "model_tokens_reported": None}
    if stage == "V2" and "V1" in io.artifacts:
        settings = read_json(io.input("semantic.json")) if io.input("semantic.json") else {}
        selected = p2.build_context(io.source, io.dep("V1", "manifest"), meta["brief"], settings)
        context["images"] = selected["frames"]
        context["image_root"] = io.dep("V1", "manifest").parent.relative_to(root).as_posix()
        context["image_bytes"] = selected["image_bytes"]
        context["semantic_context_sha256"] = digest(selected)
        context["semantic_context_bytes"] = p2.text_budget(selected, selected["settings"])
        context["model_call_target"] = selected["semantic_model_call_target"]
        context["omitted_evidence"] = selected["limitations"]
    elif stage == "V8" and "V7" in io.artifacts:
        manifest = preview.read(io.dep("V7", "evidence"))
        context["images"] = manifest["images"]
        context["image_root"] = (io.dep("V7", "evidence").parent / "review-frames").relative_to(root).as_posix()
        context["image_bytes"] = manifest["image_bytes"]
        context["omitted_evidence"] = manifest["omitted"]
    limit = min(meta["budgets"]["context_bytes"], meta["budgets"]["command_output_bytes"])
    while len(p2.json_bytes(context)) + 80 > limit:
        if not context["images"]:
            raise AnalysisError("The relevant project context exceeds its configured text or output budget")
        image = context["images"].pop()
        context["image_bytes"] -= image.get("size_bytes", image.get("bytes", 0))
        if "additional images exceeded the context text budget" not in context["omitted"]:
            context["omitted"].append("additional images exceeded the context text budget")
    context["image_count"] = len(context["images"])
    context["text_context_bytes"] = len(p2.json_bytes(context))
    return context


def validate_restore(root):
    meta, state = load(root)
    if store.source_fingerprint(root / "inputs/source") != meta["source"]:
        raise AnalysisError("Restored managed source does not match the project")
    if not isinstance(state["receipts"], dict) or set(state["receipts"]) - set(STAGES):
        raise AnalysisError("Invalid stage records in checkpoint")
    for stage, saved in state["receipts"].items():
        if saved["binding"]["identity"] != meta["identity"] or saved["binding"]["fixture"] != meta["fixture"]:
            raise AnalysisError("Checkpoint contains a foreign project or mixed fixture scope")
        for row in saved["artifacts"].values():
            if store.sha(store.safe_path(root, row["path"])) != row["sha256"]:
                raise AnalysisError("Required resumable artifact failed independent verification")
        if stage == "V1":
            p2.evidence(root / "inputs/source", store.safe_path(root, saved["artifacts"]["manifest"]["path"]))
        if stage == "V4":
            audio = read_json(store.safe_path(root, saved["artifacts"]["audio"]["path"]))
            for clip in audio["segments"]:
                if not p3.cache_entry(root / "p3", clip["cache_key"]):
                    raise AnalysisError("Required normalized audio is missing or corrupted")
        if stage == "V6":
            cp = store.safe_path(root, saved["artifacts"]["composition"]["path"])
            editing_media.verify_assets(cp.parent, read_json(cp))
        if stage == "V7":
            plan = store.safe_path(root, saved["artifacts"]["plan"]["path"])
            if not preview.cache(root / "p6", p2.state(root / "p6"), preview.read(plan)):
                # An interrupted revision may have newer stage state. Historical receipts
                # are still hash verified and are never evidence of current approval.
                if p2.state(root / "p6")["published"]["generation"] == plan.parent.name:
                    raise AnalysisError("Required preview evidence is missing or corrupted")
    store.record(root, "restored", scope="revalidate absolute P3 workspace bindings before reuse")
    return {"fixture": meta["fixture"], "recorded_stages": len(state["receipts"])}


def changed(states, name, note=None):
    old = states["revisions"].get(name, {})
    states["revisions"][name] = {"number": old.get("number", 0) + 1, "awaiting": bool(note), "note": note}


def set_input(root, meta, state, key, source):
    manual = re.fullmatch(r"manual/[A-Za-z0-9][A-Za-z0-9_.-]{0,100}", key)
    if key not in FILES and not manual:
        raise AnalysisError("Input slot is not recognized")
    target = store.safe_path(root / "inputs", key)
    stage = FILES.get(key, "V4")
    if source and source.resolve().is_relative_to(root):
        raise AnalysisError("Install project inputs from regular files outside the project")
    if source is None:
        if key == "source":
            raise AnalysisError("Managed source cannot be removed")
        if not target.exists():
            return {"status": "PASS", "changed": False, "stage": stage}
        target.unlink()
        media.sync_directory(target.parent)
        info = None
    else:
        store.regular(source)
        if key.endswith(".json"):
            data = read_json(source)
            if not isinstance(data, dict):
                raise AnalysisError("Only structured JSON objects are accepted")
        if key.endswith(".sig") and source.stat().st_size > 8192:
            raise AnalysisError("Signature exceeds its size limit")
        if key == "source":
            store.source_fingerprint(source)
        if target.exists() and store.sha(source) == store.sha(target):
            return {"status": "PASS", "changed": False, "stage": stage}
        info = store.install(source, target)
        if key == "source":
            meta["source"] = info
            store.atomic(root / "project.json", meta)
    if state["revisions"].get(stage, {}).get("awaiting"):
        state["revisions"][stage]["awaiting"] = False
    store.record(root, "user_input", stage=stage, input=key, fingerprint=info)
    save_state(root, state)
    return {"status": "PASS", "changed": True, "stage": stage}


def explain_resources(root):
    history = store.events(root)
    runs = [event for event in history if event["kind"] == "stage_invocation"]
    totals = {key: round(sum(row["metrics"].get(key) or 0 for row in runs), 3) for key in (
        "subprocess_count", "subprocess_seconds", "wall_seconds", "render_stage_seconds", "image_count", "image_bytes",
        "captured_subprocess_output_bytes", "stage_response_bytes")}
    latest_voice = next((event["metrics"] for event in reversed(runs) if event["stage"] == "V4"), {})
    ledger = root / "p3/requests"
    intents = attempted = saved = unknown = billable_intent = 0
    for area in ledger.glob("*"):
        if area.is_symlink() or not re.fullmatch(r"[a-f0-9]{64}", area.name):
            raise AnalysisError("Invalid provider recovery ledger")
        intent, attempt, response = p3.request_status(root / "p3", area.name)
        intents += int(bool(intent))
        attempted += int(attempt)
        saved += int(response)
        unknown += int(bool(intent) and not response)
        billable_intent += intent.get("billable_text_bytes", 0)
    return {"project": root.name, "stage_invocations": len(runs), "observed_totals": totals,
            "latest_voice": latest_voice, "provider_ledger": {"intents": intents, "attempted": attempted,
                "confirmed_responses": saved, "unknown_outcomes": unknown, "reserved_billable_text_bytes": billable_intent,
                "actual_cost_microusd": None if intents else 0},
            "orchestrator_paid_requests": 0, "cache_hits": sum(r["metrics"].get("cache_hit") is True for r in runs),
            "cache_misses": sum(r["metrics"].get("cache_hit") is False for r in runs),
            "reported_model_usage": [row["metrics"]["reported_usage"] for row in runs if "reported_usage" in row["metrics"]],
            "worker_internal_tokens": None, "subprocess_output_bytes": None}


def run_until(root, meta, state, settings, target=None):
    recovered = state.get("running")
    if recovered:
        store.record(root, "interrupted_stage_detected", **recovered)
        state["running"] = None
        save_state(root, state)
    while True:
        rows, io = scan(root, meta, state, settings, stop=target)
        next_action = view(rows, state)
        stage = next_action["stage"]
        if stage is None:
            return {"status": "PASS", "project": root.name, "next": next_action, "artifacts": io.artifacts.get(target or "V9", {})}
        if (target and stage != target) or next_action["kind"] == "revision":
            return {"status": "BLOCKED", "project": root.name, "next": next_action}
        result = invoke(root, meta, state, io, stage)
        if result["status"] != "PASS" or target:
            return {**result, "project": root.name}


def parser():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--root", type=Path, default=Path("projects/production"))
    cli.add_argument("--project")
    cli.add_argument("--signers", type=Path)
    cli.add_argument("--review-signers", type=Path)
    cli.add_argument("--chromium", type=Path)
    cli.add_argument("--reviewer")
    action = cli.add_subparsers(dest="action", required=True)
    init = action.add_parser("init")
    init.add_argument("--source", required=True, type=Path)
    init.add_argument("--brief", type=Path)
    init.add_argument("--budgets", type=Path)
    init.add_argument("--fixture", action="store_true")
    for name in ("list", "status", "plan", "context", "dependencies", "approvals",
                 "continue", "resume", "resources", "render-final"):
        action.add_parser(name)
    action.add_parser("run").add_argument("stage", choices=STAGES)
    challenge = action.add_parser("challenge")
    challenge.add_argument("stage", choices=["V3", "V5", "V6", "V8"])
    challenge.add_argument("--principal", required=True)
    installed = action.add_parser("input")
    installed.add_argument("slot")
    mode = installed.add_mutually_exclusive_group(required=True)
    mode.add_argument("--file", type=Path)
    mode.add_argument("--remove", action="store_true")
    action.add_parser("brief").add_argument("file", type=Path)
    revision = action.add_parser("revise")
    revision.add_argument("stage", choices=STAGES)
    revision.add_argument("note")
    memory = action.add_parser("remember")
    memory.add_argument("kind", choices=["user_instruction", "agent_proposal", "unresolved_question"])
    memory.add_argument("note")
    exp = action.add_parser("export")
    exp.add_argument("file", type=Path)
    exp.add_argument("--metadata-only", action="store_true")
    action.add_parser("restore").add_argument("file", type=Path)
    return cli


def execute(settings):
    action = settings.action
    if action == "list":
        roots = settings.root
        found = []
        for item in sorted(roots.iterdir()) if roots.is_dir() else ():
            if item.is_dir() and not item.is_symlink() and store.PROJECT_ID.fullmatch(item.name):
                try:
                    project, _ = load(item)
                    found.append({"id": project["id"], "fixture": project["fixture"],
                                  "title": project["brief"].get("title"), "source_sha256": project["source"]["sha256"]})
                except (AnalysisError, ValueError, KeyError, TypeError, OSError):
                    found.append({"id": item.name, "status": "INVALID"})
        return {"projects": found}
    if action == "restore":
        root, result = store.restore(settings.root, settings.file, validate_restore)
        return {"status": "PASS", "project": root.name, **result,
                "recovery": "Use resume with independent trust. Relocation invalidates P3 workspace scope and downstream approvals."}
    if not settings.project:
        raise AnalysisError("--project is required for this command")
    if action == "init":
        return initialize(settings.root, settings.project, settings.source, read_json(settings.brief) if settings.brief else {},
                          settings.fixture, read_json(settings.budgets) if settings.budgets else {})
    settings.signers = external(settings.signers, settings.root)
    settings.review_signers = external(settings.review_signers, settings.root)
    root = store.project(settings.root, settings.project)
    with store.locked(root):
        meta, state = load(root)
        if action == "input":
            return set_input(root, meta, state, settings.slot, settings.file)
        if action == "brief":
            brief = read_json(settings.file)
            p2.options(brief, {})
            if digest(brief) != meta["brief_sha256"]:
                meta.update(brief=brief, brief_sha256=digest(brief))
                store.atomic(root / "project.json", meta)
                if state["revisions"].get("V2", {}).get("awaiting"):
                    state["revisions"]["V2"]["awaiting"] = False
                save_state(root, state)
                store.record(root, "user_instruction", stage="V2", brief_sha256=meta["brief_sha256"])
            return {"status": "PASS", "brief_sha256": meta["brief_sha256"]}
        if action in {"remember", "revise"}:
            if not 1 <= len(settings.note.strip()) <= 1000:
                raise AnalysisError("Memory notes must contain between 1 and 1000 characters")
            if action == "revise":
                changed(state, settings.stage, settings.note)
                save_state(root, state)
                store.record(root, "revision_requested", stage=settings.stage, note=settings.note)
            else:
                store.record(root, settings.kind, note=settings.note)
            return {"status": "PASS"}
        if action == "resources":
            return explain_resources(root)
        if action == "export":
            if store.source_fingerprint(root / "inputs/source") != meta["source"]:
                raise AnalysisError("Managed source changed; checkpoint is stale")
            return {"status": "PASS", **store.export(root, settings.file, settings.metadata_only)}
        if action in {"run", "continue", "resume", "render-final"}:
            return run_until(root, meta, state, settings, "V9" if action == "render-final" else getattr(settings, "stage", None))
        rows, io = scan(root, meta, state, settings)
        next_action = view(rows, state)
        if action in {"plan", "context"}:
            return context_plan(root, meta, state, rows, io)
        if action == "challenge":
            index = STAGES.index(settings.stage)
            if STAGES[index - 1] not in io.artifacts:
                raise Pending("dependency", "Complete the preceding stages before requesting approval.")
            return io.challenge(settings.stage, settings.principal)
        if action == "approvals":
            return {"next": next_action, "verified": {key: io.artifacts[key] for key in ("V3", "V8") if key in io.artifacts}}
        if action == "dependencies":
            return {"project": root.name, "stages": rows}
        notes = [event for event in store.events(root) if event["kind"] in
                 {"user_instruction", "agent_proposal", "unresolved_question", "revision_requested", "restored"}]
        return {"project": root.name, "source": meta["source"], "fixture": meta["fixture"],
                "brief_sha256": meta["brief_sha256"], "next": next_action, "interrupted": state.get("running"),
                "stages": {row["stage"]: row["status"] for row in rows}, "recent_memory": notes[-8:]}


def main():
    try:
        result = execute(parser().parse_args())
    except Pending as exc:
        result = {"status": "BLOCKED", "kind": exc.kind, "reason": str(exc)}
    except (AnalysisError, OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile) as exc:
        result = {"status": "FAIL", "reason": str(exc)}
    sys.stdout.buffer.write(p2.json_bytes(result))
    return {"FAIL": 1, "BLOCKED": 2}.get(result.get("status"), 0)


if __name__ == "__main__":
    sys.exit(main())
