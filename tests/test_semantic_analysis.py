import copy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from pipeline import media_analysis as p1
from pipeline import semantic_analysis as p2
from pipeline.contracts import approval_matches, digest
from pipeline.semantic_contracts import SCHEMA, estimate, validate, validate_scenes


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires local media tools")
class SemanticAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = tempfile.TemporaryDirectory(prefix="p2 fixture ")
        cls.addClassCleanup(workspace.cleanup)
        cls.assets = Path(workspace.name)
        source = cls.assets / "software fixture.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=s=160x90:r=10:d=8", "-threads", "1", "-c:v", "mpeg4", str(source),
        ], check=True, capture_output=True, timeout=20)
        result = p1.analyze("fixture", source, cls.assets / "p1", force=True)
        cls.manifest_relative = Path(result["frame_manifest_json"]).relative_to(cls.assets)

    def setUp(self):
        workspace = tempfile.TemporaryDirectory(prefix="p2 verification ")
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        shutil.copytree(self.assets, self.root / "assets")
        self.source = self.root / "assets/software fixture.mp4"
        self.manifest = self.root / "assets" / self.manifest_relative
        self.output = self.root / "p2"
        self.output.mkdir()

    def prepare(self, settings=None, brief=None):
        result = p2.prepare(self.output, self.source, self.manifest, brief or {}, settings or {})
        self.current, self.context = p2.current_context(self.output, self.source, self.manifest)
        return result

    def drafts(self):
        frames = self.context["frames"]
        scene = {
            "id": "settings", "start_us": 0, "end_us": self.context["duration_us"],
            "observations": [
                {"id": "label", "kind": "interface_element", "text": "The fixture label reads Settings.",
                 "frame_ids": [frames[0]["id"]], "question": None},
                {"id": "change", "kind": "state_change", "text": "The fixture panel changes.",
                 "frame_ids": [frames[0]["id"], frames[-1]["id"]], "question": None},
                {"id": "unclear", "kind": "inferred_action", "text": "A selection may have occurred.",
                 "frame_ids": [frames[-1]["id"]], "question": "What caused the visible change?"},
            ],
        }
        scenes = {"version": 1, "context_sha256": digest(self.context), "coverage": "sampled",
                  "scenes": [scene]}
        frames_for_label = scene["observations"][0]["frame_ids"]
        draft = {
            "version": 1, "context_sha256": digest(self.context), "scenes_sha256": digest(scenes),
            "language": self.context["settings"]["language"],
            "segments": [{"id": "step", "role": "procedure", "scene_id": "settings",
                          "observation_ids": ["label"], "frame_ids": frames_for_label,
                          "start_us": 0, "end_us": 4_000_000, "text": "Locate the Settings label."}],
        }
        return scenes, draft

    def finalize(self, scenes, draft, provenance=None, usage=None):
        return p2.finalize(self.output, self.current, self.context, scenes, draft,
                           provenance or {"kind": "fixture", "model": "offline", "revision": "v1"},
                           usage or {"model_calls": 0, "input_tokens": None, "output_tokens": None})

    def test_context_contract_and_cli_retains_exact_p1_frame_ids_and_timestamps(self):
        command = [sys.executable, "-m", "pipeline.semantic_analysis", "--source", str(self.source),
                   "--manifest", str(self.manifest), "--output-dir", str(self.output), "prepare"]
        result = subprocess.run(command, text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.prepare(brief={"title": "Settings", "audience": "Beginners"})
        p1_frames = {frame["id"]: frame for frame in p1.read_json(self.manifest)["frames"]}
        for frame in self.context["frames"]:
            self.assertEqual(frame["timestamp_us"], p1_frames[frame["id"]]["timestamp_us"])
        self.assertEqual(result["image_count"], len(self.context["frames"]))
        self.assertEqual(result["image_bytes"], sum(frame["size_bytes"] for frame in self.context["frames"]))
        self.assertNotIn(str(self.source), str(self.context))
        self.assertTrue(self.prepare(brief={"title": "Settings", "audience": "Beginners"})["cache_hit"])

    def test_missing_corrupt_and_stale_evidence(self):
        first = p1.read_json(self.manifest)["frames"][0]
        image = self.manifest.parent / first["file"]
        original = image.read_bytes()
        image.unlink()
        with self.assertRaisesRegex(p1.AnalysisError, "missing or corrupted"):
            self.prepare()
        image.write_bytes(b"bad")
        with self.assertRaisesRegex(p1.AnalysisError, "missing or corrupted"):
            self.prepare()
        image.write_bytes(original)
        self.source.write_bytes(self.source.read_bytes() + b"changed")
        with self.assertRaisesRegex(p1.AnalysisError, "fingerprint differs"):
            self.prepare()

    def test_superseded_generation_is_rejected(self):
        p1.analyze("fixture", self.source, self.root / "assets/p1", force=True)
        with self.assertRaisesRegex(p1.AnalysisError, "stale"):
            self.prepare()

    def test_context_budgets_account_for_text_and_images_independently(self):
        full = self.prepare()
        self.assertGreater(full["image_count"], 2)
        limited = self.prepare({"max_frames": 2, "max_image_bytes": full["image_bytes"]})
        self.assertEqual(limited["image_count"], 2)
        self.assertIn("p2_frame_limit", self.context["limitations"])
        self.assertLessEqual(limited["image_bytes"], full["image_bytes"])
        largest = max(f["size_bytes"] for f in p1.read_json(self.manifest)["frames"])
        self.assertLessEqual(self.prepare({"max_image_bytes": largest})["image_bytes"], largest)
        self.assertIn("p2_image_byte_limit", self.context["limitations"])
        reduced = self.prepare({"max_text_bytes": full["text_context_bytes"] - 100})
        self.assertLess(reduced["image_count"], full["image_count"])
        self.assertLessEqual(reduced["text_context_bytes"], full["text_context_bytes"] - 100)
        with self.assertRaisesRegex(p1.AnalysisError, "No P1 frames fit"):
            self.prepare({"max_image_bytes": 1})
        with self.assertRaisesRegex(p1.AnalysisError, "No P1 frames fit"):
            self.prepare({"max_text_bytes": 1})
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid settings"):
            self.prepare({"max_frames": 25})

    def test_grounding_rejects_unknown_frames_and_single_frame_change(self):
        self.prepare()
        scenes, _ = self.drafts()
        observation = scenes["scenes"][0]["observations"][1]
        observation["frame_ids"] = ["frame-999999999999"]
        with self.assertRaisesRegex(p1.AnalysisError, "outside the prepared context"):
            validate_scenes(scenes, self.context)
        observation["frame_ids"] = [self.context["frames"][0]["id"]]
        with self.assertRaisesRegex(p1.AnalysisError, "at least two"):
            validate_scenes(scenes, self.context)
        observation["kind"] = "unverified_behavior"
        with self.assertRaisesRegex(p1.AnalysisError, "require a question"):
            validate_scenes(scenes, self.context)

    def test_invalid_scene_and_narration_windows_and_missing_scene(self):
        self.prepare()
        scenes, draft = self.drafts()
        invalid = copy.deepcopy(scenes)
        invalid["scenes"][0]["end_us"] = 0
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid time window"):
            validate_scenes(invalid, self.context)
        draft["segments"][0]["end_us"] = 0
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid time window"):
            self.finalize(scenes, draft)
        draft["segments"][0].update(end_us=4_000_000, scene_id="unknown")
        with self.assertRaisesRegex(p1.AnalysisError, "missing scene"):
            self.finalize(scenes, draft)

    def test_rejects_unresolved_or_sensitive_narration_and_unbound_frame_refs(self):
        self.prepare()
        scenes, draft = self.drafts()
        segment = draft["segments"][0]
        segment["observation_ids"] = ["unclear"]
        with self.assertRaisesRegex(p1.AnalysisError, "unsupported or unresolved"):
            self.finalize(scenes, draft)
        segment.update(observation_ids=["label"], frame_ids=[self.context["frames"][-1]["id"]])
        with self.assertRaisesRegex(p1.AnalysisError, "match its cited observations"):
            self.finalize(scenes, draft)
        segment.update(frame_ids=[self.context["frames"][0]["id"]], text="Enter password: secret123")
        with self.assertRaisesRegex(p1.AnalysisError, "suspected credentials"):
            self.finalize(scenes, draft)

    def test_duration_estimates_conflicts_and_review_content(self):
        self.prepare()
        scenes, draft = self.drafts()
        original = draft["segments"][0]
        original["end_us"] = 1_000_000
        draft["segments"].append({**original, "id": "step-two", "start_us": 500_000, "end_us": 5_000_000})
        result = self.finalize(scenes, draft)
        self.assertEqual(estimate("Locate the Settings label.", 150, "words"), (4, 1_600_000))
        self.assertEqual(estimate("設定", 120, "characters"), (2, 1_000_000))
        self.assertEqual({issue["code"] for issue in result["timing_issues"]}, {"window_too_short", "overlap"})
        self.assertFalse(result["approval_ready"])
        review = Path(result["review"]).read_text()
        self.assertIn("estimated 1.60 s", review)
        self.assertIn("What caused the visible change?", review)
        self.assertIn("Shorten to about 2 speaking units", review)
        with self.assertRaisesRegex(p1.AnalysisError, "timing conflicts"):
            p2.approval_artifact(self.output, p2.state(self.output), self.context)

    def test_schemas_fixture_review_and_reported_model_budget(self):
        Draft202012Validator.check_schema(p1.read_json(SCHEMA))
        self.prepare()
        scenes, draft = self.drafts()
        self.assertEqual(p2.narration_context(scenes, self.context)["scenes_sha256"], digest(scenes))
        with self.assertRaisesRegex(p1.AnalysisError, "Reported semantic model calls"):
            self.finalize(scenes, draft, usage={"model_calls": 3, "input_tokens": None, "output_tokens": None})
        result = self.finalize(scenes, draft)
        validate(p1.read_json(Path(result["script"])), "script")
        self.assertIsNone(result["usage"]["input_tokens"])
        self.assertFalse(result["approval_ready"])
        with self.assertRaisesRegex(p1.AnalysisError, "fixtures cannot"):
            p2.approval_artifact(self.output, p2.state(self.output), self.context)

    def test_cache_provenance_context_invalidation_and_failed_publication(self):
        self.prepare()
        scenes, draft = self.drafts()
        provenance = {"kind": "codex", "model": "verification-only", "revision": "fixture-v1"}
        first = self.finalize(scenes, draft, provenance)
        self.current = p2.state(self.output)
        self.assertTrue(p2.reuse(self.output, self.current, provenance)["cache_hit"])
        self.assertFalse(p2.reuse(self.output, self.current, {**provenance, "revision": "fixture-v2"})["cache_hit"])
        self.assertFalse(p2.reuse(self.output, self.current, {**provenance, "revision": None})["cache_hit"])
        self.assertTrue(self.finalize(scenes, draft, provenance)["cache_hit"])
        draft["segments"][0]["text"] = "Find the Settings label."
        with patch.object(p2, "switch_state", side_effect=OSError("interrupted publication")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                self.finalize(scenes, draft, provenance)
        self.assertEqual(p2.reuse(self.output, p2.state(self.output), provenance)["script"], first["script"])
        self.prepare(brief={"title": "A different tutorial"})
        self.assertFalse(p2.reuse(self.output, self.current, provenance)["cache_hit"])

    @unittest.skipUnless(shutil.which("ssh-keygen"), "requires local OpenSSH")
    def test_human_signature_binding_and_revision_invalidation(self):
        self.prepare()
        scenes, draft = self.drafts()
        # Exercise external signature verification with an ephemeral test key.
        provenance = {"kind": "codex", "model": "verification-only", "revision": "fixture-v1"}
        self.finalize(scenes, draft, provenance)
        self.current = p2.state(self.output)
        artifact = p2.approval_artifact(self.output, self.current, self.context)
        signer = "reviewer@example.test"
        record = p2.approval_record(signer, artifact)
        self.assertTrue(approval_matches(record, artifact, "script"))
        self.assertFalse(approval_matches(record, {**artifact, "source_sha256": "a" * 64}, "script"))

        key = self.root / "ephemeral-reviewer"
        allowlist = self.root / "allowed-signers"
        payload = self.root / "challenge.json"
        signature = self.root / "challenge.json.sig"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       check=True, capture_output=True, timeout=10)
        allowlist.write_text(signer + " " + key.with_suffix(".pub").read_text())
        payload.write_bytes(p2.json_bytes(record))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-n", p2.NAMESPACE, "-f", str(key), str(payload)],
                       check=True, capture_output=True, timeout=10)
        with self.assertRaisesRegex(p1.AnalysisError, "No valid active approval"):
            p2.check_approval(self.output, self.current, artifact, allowlist)
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid signature"):
            p2.approve(self.output, self.current, artifact, "another@example.test", allowlist, signature)
        self.assertEqual(p2.approve(self.output, self.current, artifact, signer, allowlist, signature)["status"], "PASS")
        self.current = p2.state(self.output)
        self.assertEqual(p2.check_approval(self.output, self.current, artifact, allowlist)["reviewer"], signer)
        draft["segments"][0]["text"] = "Find the Settings label."
        self.finalize(scenes, draft, provenance)
        self.current = p2.state(self.output)
        revised = p2.approval_artifact(self.output, self.current, self.context)
        self.assertNotEqual(digest(artifact), digest(revised))
        self.assertNotIn("approval", self.current)
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid signature"):
            p2.approve(self.output, self.current, revised, signer, allowlist, signature)
