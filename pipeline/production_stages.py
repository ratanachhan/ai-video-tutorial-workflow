"""Adapters from project orchestration to the existing production stages."""

import os
import subprocess
import tempfile
import time
import uuid
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path

from pipeline import editing, editing_media, media_analysis as media, preview, preview_quality
from pipeline import preview_render, semantic_analysis as p2, timeline_media, timeline_sync as p4
from pipeline import voice_production as p3
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, read_json
from pipeline.project_store import atomic, regular, safe_path, sha

STAGES = [f"V{i}" for i in range(10)]
INPUTS = {
    "V0": ("source",), "V1": ("evidence.json",), "V2": ("semantic.json", "scenes.json", "draft.json", "usage.json"),
    "V3": ("narration.sig",), "V4": ("voice.json", "imports.json"),
    "V5": ("timeline.json", "timing-record.json", "timing.sig"),
    "V6": ("editing.json", "logo.png", "intro.mp4", "outro.mp4", "editing-record.json", "editing.sig"),
    "V7": ("preview.json",), "V8": ("feedback.json", "preview-record.json", "preview.sig"), "V9": ("final.json",),
}
IMPLEMENTATIONS = {
    "V0": ("pipeline/media_analysis.py", "schemas/media.schema.json"),
    "V1": ("pipeline/media_analysis.py", "schemas/frame-manifest.schema.json"),
    "V2": ("pipeline/semantic_analysis.py", "pipeline/semantic_contracts.py", "schemas/semantic-analysis.schema.json"),
    "V3": ("pipeline/contracts.py", "schemas/approval.schema.json"),
    "V4": ("pipeline/voice_production.py", "pipeline/voice_audio.py", "pipeline/voice_providers.py", "schemas/voice-production.schema.json"),
    "V5": ("pipeline/timeline_sync.py", "pipeline/timeline_media.py", "pipeline/timeline_engine.py", "schemas/timeline.schema.json"),
    "V6": ("pipeline/editing.py", "pipeline/editing_media.py", "pipeline/editing_plan.py", "schemas/editing.schema.json",
           "src/Root.tsx", "src/editing/Tutorial.tsx", "src/editing/geometry.ts", "src/editing/types.ts"),
    "V7": ("pipeline/preview.py", "pipeline/preview_render.py", "pipeline/preview_quality.py",
           "config/preview-quality.json", "config/production.json", "schemas/preview.schema.json", "package-lock.json"),
    "V8": ("pipeline/contracts.py", "schemas/preview.schema.json"),
    "V9": ("pipeline/production_stages.py", "config/production.json", "schemas/project.schema.json"),
}


class Pending(AnalysisError):
    def __init__(self, kind, message, **details):
        super().__init__(message)
        self.kind = kind
        self.details = details


def args(parser, pairs, action, sub=()):
    options = []
    for key, value in pairs.items():
        if value is not None:
            options.extend((f"--{key}", str(value)))
    return parser().parse_args([*options, action, *map(str, sub)])


def cue_time(frame, fps):
    milliseconds = round(Fraction(frame * 1000, fps))
    seconds, ms = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02}.{ms:03}"


def webvtt(comp):
    cues = ["WEBVTT", ""]
    for row in comp["captions"]["segments"]:
        a, b = (cue_time(frame, comp["fps"]) for frame in row["frames"])
        # Text remains plain WebVTT. Do not expose an arbitrary markup channel.
        text = " ".join(row["text"].split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        cues.extend([f"{a} --> {b}", text, ""])
    return "\n".join(cues) + "\n"


class StageIO:
    def __init__(self, root, metadata, settings, artifacts):
        self.root = root
        self.meta = metadata
        self.settings = settings
        self.artifacts = artifacts
        self.source = root / "inputs/source"
        self.signers = settings.signers
        self.review_signers = settings.review_signers

    def input(self, key):
        path = self.root / "inputs" / key
        if path.is_symlink():
            raise AnalysisError("Symbolic links cannot be stage inputs")
        return regular(path) if path.exists() else None

    def dep(self, stage, name):
        return self.root / self.artifacts[stage][name]["path"]

    def path(self, stage):
        return self.root / stage

    def semantic(self, action, sub=()):
        with p2.workspace(self.path("p2"), self.source, self.dep("V1", "manifest")) as root:
            # Required subcommand arguments must be present before argparse validates them.
            p2_args = args(p2.parser, {"source": self.source, "manifest": self.dep("V1", "manifest"),
                                      "output-dir": root}, action, sub)
            return p2.execute(root, p2_args)

    def voice_args(self):
        if self.meta["fixture"]:
            return {"fixture-script": self.dep("V2", "script"), "fixture-approval": self.dep("V3", "record")}
        return {"source": self.source, "manifest": self.dep("V1", "manifest"),
                "p2-dir": self.path("p2"), "allowed-signers": self.signers}

    def timing(self):
        return {"source": self.source, "manifest": self.dep("V1", "manifest"), "p2-dir": self.path("p2"),
                "p3-dir": self.path("p3"), "voice-plan": self.dep("V4", "plan"),
                "signers": self.signers, "fixture-approval": self.dep("V3", "record") if self.meta["fixture"] else None}

    def edits(self):
        return {**self.timing(), "p4-dir": self.path("p4"), "timeline-config": self.input("timeline.json"),
                "timing-approval": self.input("timing-record.json"), "timing-signature": self.input("timing.sig"),
                "config": self.input("editing.json"), "editing-approval": self.input("editing-record.json"),
                "editing-signature": self.input("editing.sig")}

    def preview_settings(self):
        return {**self.edits(), "p5-dir": self.path("p5"), "output-dir": self.path("p6"),
                "chromium": self.settings.chromium, "preview-config": self.input("preview.json"),
                "review-signers": self.review_signers}

    def review_options(self):
        result = []
        for flag in ("feedback", "preview-record", "preview"):
            file = self.input(flag + (".sig" if flag == "preview" else ".json"))
            if not file:
                raise Pending("human", "Independent preview review is required.")
            result.extend(("--" + {"preview-record": "record", "preview": "signature"}.get(flag, flag), file))
        if not self.review_signers:
            raise Pending("human", "Supply independently managed preview signer trust.")
        return result

    def fixture_scope(self):
        return {"scope": "p3-offline-fixture-only", "script_sha256": sha(self.dep("V2", "script"))}

    def challenge(self, stage, reviewer):
        if stage == "V3":
            if self.meta["fixture"]:
                return p2.approval_record("offline-fixture", self.fixture_scope())
            return self.semantic("challenge", ("--reviewer", reviewer))
        if stage == "V5":
            return p4.execute(args(p4.parser, {**self.timing(), "config": self.input("timeline.json"),
                                               "output-dir": self.path("p4")}, "challenge", ("--reviewer", reviewer)))
        if stage == "V6":
            return editing.execute(args(editing.parser, {**self.edits(), "output-dir": self.path("p5")},
                                        "challenge", ("--reviewer", reviewer)))
        if stage == "V8":
            feedback = self.input("feedback.json")
            if not feedback:
                raise Pending("human", "Supply reviewed feedback for the preview decision.")
            return preview.execute(args(preview.parser, self.preview_settings(), "challenge",
                                        ("--reviewer", reviewer, "--feedback", feedback)))
        raise AnalysisError("This stage has no independent approval challenge")

    def v0(self):
        checksum, size = media.file_hash(self.source, media.MAX_SOURCE_BYTES)
        with tempfile.TemporaryFile() as log:
            document, _ = media.inspect(self.source, (checksum, size), 120, log)
        path = self.path("inputs") / "inspection.json"
        atomic(path, document)
        return {"media": path}, {}

    def v1(self):
        result = media.analyze(self.root.name, self.source, self.path("evidence"), self.input("evidence.json"))
        path = Path(result["frame_manifest_json"])
        evidence = read_json(path)
        return {"manifest": path, "media": path.parent / "media.json"}, {
            "image_count": len(evidence["frames"]), "image_bytes": sum(row["size_bytes"] for row in evidence["frames"]),
            "cache_hit": result["cache_hit"]}

    def v2(self):
        with p2.workspace(self.path("p2"), self.source, self.dep("V1", "manifest")) as root:
            result = p2.prepare(root, self.source, self.dep("V1", "manifest"), self.meta["brief"],
                                read_json(self.input("semantic.json")) if self.input("semantic.json") else {})
            if not self.input("scenes.json") or not self.input("draft.json"):
                raise Pending("reasoning", "Ground scenes and narration in the selected media evidence.", **result)
            state, context = p2.current_context(root, self.source, self.dep("V1", "manifest"))
            provenance = {"kind": "fixture", "model": None, "revision": "offline"} if self.meta["fixture"] else p2.DEFAULT_PROVENANCE
            usage = read_json(self.input("usage.json")) if self.input("usage.json") else p2.DEFAULT_USAGE
            if isinstance(usage, Mapping) and isinstance(usage.get("model_calls"), int) and usage["model_calls"] > context["semantic_model_call_target"]:
                raise AnalysisError("Reported model calls exceed the semantic context budget")
            saved = p2.finalize(root, state, context, read_json(self.input("scenes.json")),
                                read_json(self.input("draft.json")), provenance, usage)
        return {"script": Path(saved["script"]), "scenes": Path(saved["scenes"]), "context": Path(result["analysis_context"])}, {
            **{key: result[key] for key in ("text_context_bytes", "image_count", "image_bytes")}, "reported_usage": usage,
            "cache_hit": saved.get("cache_hit")}

    def v3(self):
        signature = self.input("narration.sig")
        if not signature or not self.signers:
            raise Pending("human", "Independent narration approval is required.")
        if self.meta["fixture"]:
            scope = self.fixture_scope()
            record = p2.approval_record("offline-fixture", scope)
            p2.verify_signature(record, scope, self.signers, signature, kind="script",
                                namespace="video-tutorial-narration-fixture")
            path = self.path("inputs") / "verified-fixture-narration.json"
            atomic(path, record)
            return {"record": path, "signature": signature}, {}
        if not self.settings.reviewer:
            raise Pending("human", "Provide the independent narration reviewer identity.")
        saved = self.semantic("approve", ("--reviewer", self.settings.reviewer,
                                          "--allowed-signers", self.signers, "--signature", signature))
        path = Path(saved["approval"])
        return {"record": path, "signature": path.with_suffix(".sig")}, {}

    def v4(self):
        imports = self.input("imports.json")
        options = {**self.voice_args(), "output-dir": self.path("p3"), "config": self.input("voice.json")}
        if imports:
            import_map = read_json(imports)
            resolved = {}
            for key, name in import_map.items():
                if not name.startswith("manual/"):
                    raise AnalysisError("Manual audio must be imported under inputs/manual")
                resolved[key] = str(regular(safe_path(self.path("inputs"), name)))
            options["imports"] = self.path("inputs") / ".resolved-imports.json"
            atomic(options["imports"], resolved)
        voice_config = read_json(self.input("voice.json")) if self.input("voice.json") else {}
        if not self.meta["fixture"] and voice_config.get("provider", "synthetic") == "synthetic":
            raise Pending("human", "Production requires manually supplied narration or previously verified provider audio.")
        planned = p3.execute(args(p3.parser, options, "plan"))
        if planned["budget_issues"] or planned["planned_requests"]:
            raise Pending("spending", "Voice is blocked. P7 does not issue paid requests.", **planned)
        result = p3.execute(args(p3.parser, options, "generate"))
        return {"audio": Path(result["audio_manifest"]), "plan": Path(result["voice_plan"])}, result["totals"]

    def v5(self):
        settings = {**self.timing(), "output-dir": self.path("p4"), "config": self.input("timeline.json"),
                    "approval-record": self.input("timing-record.json"), "signature": self.input("timing.sig")}
        result = p4.execute(args(p4.parser, settings, "publish"))
        if result["status"] != "VALIDATED":
            raise Pending("human", "Resolve timing conflicts or supply independent timing approval.", **result)
        folder = Path(result["generation"])
        return {"timeline": folder / "timeline.json", "report": folder / "timeline-report.json"}, result

    def v6(self):
        settings = {**self.edits(), "output-dir": self.path("p5")}
        if not self.input("editing-record.json"):
            planned = editing.execute(args(editing.parser, settings, "plan"))
            if planned["status"] == "AWAITING_APPROVAL":
                raise Pending("human", "Independent editing approval is required.", **planned)
        result = editing.execute(args(editing.parser, settings, "publish"))
        folder = Path(result["generation"])
        return {"composition": folder / "composition.json", "plan": folder / "editing-plan.json",
                "assets": folder / "assets.tsv"}, result

    def v7(self):
        began = time.monotonic()
        result = preview.execute(args(preview.parser, self.preview_settings(), "render"))
        if result["status"] != "PASS":
            raise Pending("quality", "Preview quality checks blocked review.", **result)
        folder = Path(result["generation"])
        return {"preview": folder / "preview.mp4", "manifest": folder / "preview-manifest.json",
                "report": folder / "quality-report.json", "evidence": folder / "review-frames.json",
                "plan": folder / "preview-plan.json"}, {**result, "render_stage_seconds": round(time.monotonic() - began, 3)}

    def v8(self):
        result = preview.execute(args(preview.parser, self.preview_settings(), "review", self.review_options()))
        expected = "FIXTURE_APPROVED" if self.meta["fixture"] else "APPROVED"
        if result["status"] != expected:
            raise Pending("human", "Preview review did not approve the current production.", **result)
        folder = Path(result["generation"])
        return {"record": folder / "preview-approval.json", "feedback": folder / "review-feedback.json"}, result

    def v9(self):
        result = preview.execute(args(preview.parser, self.preview_settings(), "verify-approval", self.review_options()))
        expected = "FIXTURE_APPROVED" if self.meta["fixture"] else "APPROVED"
        approved = Path(result["generation"]) / "preview-approval.json"
        if result["status"] != expected or approved != self.dep("V8", "record"):
            raise AnalysisError("Final rendering requires the current independent preview approval.")
        overrides = read_json(self.input("final.json")) if self.input("final.json") else {}
        settings = {"crf": read_json(preview.PRODUCTION_CONFIG)["final_crf"], **overrides}
        from pipeline.orchestrator import validate
        validate(settings, "final")
        plan = preview.read(self.dep("V7", "plan"))
        if any(settings.get(key, plan[key]) != plan[key] for key in ("width", "height")):
            raise Pending("human", "Render and independently approve a preview at the requested final dimensions.")
        proposed = {**plan, "config": {**plan["config"], **{k: v for k, v in settings.items() if k not in ("width", "height")}}}
        browser, provenance = preview_render.renderer(self.settings.chromium)
        if plan["renderer"] != provenance:
            raise AnalysisError("Renderer changed since preview approval")
        expected_preview_sha = sha(self.dep("V7", "preview"))
        expected_approval_sha = sha(approved)
        expected_comp_sha = sha(self.dep("V6", "composition"))
        comp = read_json(self.dep("V6", "composition"))
        generation = self.dep("V6", "composition").parent
        timeline = read_json(self.dep("V5", "timeline"))
        root = self.path("final")
        root.mkdir(mode=0o700, exist_ok=True)
        began = time.monotonic()
        with tempfile.NamedTemporaryFile(prefix="final-", suffix=".log", dir=root, delete=False) as log:
            try:
                with tempfile.TemporaryDirectory(prefix=".final-", dir=root) as folder:
                    temp = Path(folder)
                    output = preview_render.render(temp, proposed, comp, generation / "assets", browser, log)
                    policy = read_json(preview_quality.POLICY)
                    report = preview_quality.analyze(output, proposed, comp, timeline, generation, self.source, policy, log)
                    if report["status"] != "PASS":
                        raise AnalysisError("Final output failed technical quality verification")
                    still_approved = preview.execute(args(preview.parser, self.preview_settings(),
                                                          "verify-approval", self.review_options()))
                    if (still_approved["status"] != expected or sha(approved) != expected_approval_sha
                            or sha(self.dep("V7", "preview")) != expected_preview_sha
                            or sha(self.dep("V6", "composition")) != expected_comp_sha):
                        raise AnalysisError("Approved inputs changed before final publication")
                    target = root / f"final-{uuid.uuid4().hex}"
                    manifest = {"version": 1, "fixture": self.meta["fixture"], "production_approved": not self.meta["fixture"],
                                "output_sha256": report["preview_sha256"], "output_bytes": report["bytes"],
                                "qa_sha256": digest(report), "renderer": provenance, "render_plan": proposed,
                                "preview_sha256": expected_preview_sha,
                                "preview_approval_sha256": expected_approval_sha, "bindings": plan["bindings"],
                                "subtitles_sha256": None}
                    output.rename(temp / "final.mp4")
                    if comp["captions"]["segments"]:
                        path = temp / "captions.vtt"
                        path.write_text(webvtt(comp))
                        manifest["subtitles_sha256"] = sha(path)
                    manifest_path = temp / "final.json"
                    atomic(manifest_path, manifest)
                    report_bytes = p4.json_bytes(report)
                    if len(report_bytes) > preview.MAX_METADATA:
                        raise AnalysisError("Final quality report exceeds the metadata limit")
                    (temp / "quality-report.json").write_bytes(report_bytes)
                    for item in temp.iterdir():
                        if item.is_file():
                            with item.open("rb") as handle:
                                os.fsync(handle.fileno())
                    media.sync_directory(temp)
                    temp.rename(target)
                    media.sync_directory(root)
            except (AnalysisError, subprocess.SubprocessError, OSError) as exc:
                raise AnalysisError(f"{exc} (final diagnostics: {log.name})") from exc
        artifacts = {"video": target / "final.mp4", "manifest": target / "final.json", "report": target / "quality-report.json"}
        if manifest["subtitles_sha256"]:
            artifacts["subtitles"] = target / "captions.vtt"
        return artifacts, {"render_stage_seconds": round(time.monotonic() - began, 3),
                           "output_bytes": report["bytes"], "frames": plan["frames"], "fps": plan["fps"]}
