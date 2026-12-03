import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from pipeline import media_analysis as media, orchestrator as p7, preview, preview_render, project_store as store
from pipeline import semantic_analysis as p2, voice_production as voice
from pipeline.contracts import digest
from pipeline.production_stages import webvtt
import test_timeline_sync as fixtures


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="p7 store ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "projects"
        self.source = self.root / "source.mp4"
        self.source.write_bytes(b"fixture source")

    def call(self, *args, base=None, name="tutorial"):
        return p7.execute(p7.parser().parse_args(["--root", str(base or self.base), "--project", name, *map(str, args)]))

    def test_initialize_plan_discover_isolate_and_block_dependencies(self):
        self.call("init", "--source", self.source, "--fixture")
        self.call("init", "--source", self.source, name="another")
        state = self.call("status")
        self.assertEqual(state["next"]["stage"], "V0")
        self.assertEqual(self.call("render-final")["status"], "BLOCKED")
        self.assertEqual({item["id"] for item in self.call("list")["projects"]}, {"tutorial", "another"})
        self.call("remember", "agent_proposal", "Propose a shorter introduction.")
        self.assertEqual(self.call("status")["recent_memory"][0]["kind"], "agent_proposal")
        self.assertEqual(self.call("status", name="another")["recent_memory"], [])
        self.assertIsNone(self.call("context")["model_tokens_reported"])
        with self.assertRaises(media.AnalysisError):
            self.call("input", "../another/source", "--file", self.source)
        with self.assertRaises(media.AnalysisError):
            self.call("status", name="../another")
        with store.locked(self.base / "tutorial"):
            with self.assertRaisesRegex(media.AnalysisError, "locked"):
                self.call("status")

    def test_portable_manifest_restore_and_attack_rejection(self):
        self.call("init", "--source", self.source, "--fixture")
        archive = self.root / "portable.zip"
        self.assertEqual(self.call("export", archive)["kind"], "portable")
        fresh = self.root / "restored"
        self.assertEqual(self.call("restore", archive, base=fresh)["recorded_stages"], 0)
        self.assertEqual(self.call("status", base=fresh)["source"]["sha256"], store.sha(self.source))
        with self.assertRaisesRegex(media.AnalysisError, "already exists"):
            self.call("restore", archive, base=fresh)
        metadata = self.root / "metadata.zip"
        self.call("export", metadata, "--metadata-only")
        with self.assertRaisesRegex(media.AnalysisError, "Only complete"):
            self.call("restore", metadata, base=self.root / "r2")
        invalid = self.root / "invalid.zip"
        data = b"foreign"
        entry = {"version": 1, "kind": "portable", "project": "tutorial", "files": {
            "../escape": {"sha256": "0" * 64, "bytes": len(data)}, "project.json": {"sha256": "0" * 64, "bytes": 0},
            "orchestration.json": {"sha256": "0" * 64, "bytes": 0}}}
        with zipfile.ZipFile(invalid, "w") as value:
            value.writestr("checkpoint.json", p2.json_bytes(entry))
            value.writestr("../escape", data)
            value.writestr("project.json", b"")
            value.writestr("orchestration.json", b"")
        with self.assertRaises(media.AnalysisError):
            self.call("restore", invalid, base=self.root / "r3")
        self.assertFalse((self.root / "r3/tutorial").exists())

    def test_context_budget_and_observable_process_metrics(self):
        self.call("init", "--source", self.source, "--fixture")
        root = self.base / "tutorial"
        meta, state = p7.load(root)
        meta["budgets"]["context_bytes"] = 2048
        state["revisions"]["V0"] = {"number": 1, "awaiting": True, "note": "X" * 1800}
        settings = p7.parser().parse_args(["status"])
        rows, io = p7.scan(root, meta, state, settings)
        with self.assertRaisesRegex(media.AnalysisError, "context"):
            p7.context_plan(root, meta, state, rows, io)
        with store.Meter(1, 30) as meter:
            subprocess.run(["true"], check=True)
            with self.assertRaisesRegex(media.AnalysisError, "budget"):
                subprocess.run(["true"], check=True)
        self.assertEqual(meter.metrics()["subprocess_count"], 1)

    def test_ambiguous_request_is_observed_without_retry(self):
        self.call("init", "--source", self.source)
        root = self.base / "tutorial"
        ledger = root / "p3/requests" / ("a" * 64)
        ledger.mkdir(parents=True)
        store.atomic(ledger / "intent.json", {"key": "a" * 64, "billable_text_bytes": 25})
        store.atomic(ledger / "attempt.json", {"state": "started"})
        with patch.object(voice, "transport", side_effect=AssertionError("No provider activity")) as attempt:
            resources = self.call("resources")
            attempt.assert_not_called()
        self.assertEqual(resources["provider_ledger"]["unknown_outcomes"], 1)
        self.assertIsNone(resources["provider_ledger"]["actual_cost_microusd"])
        self.assertEqual(resources["orchestrator_paid_requests"], 0)

    def test_vtt_uses_cue_boundaries_and_plain_text(self):
        result = webvtt({"fps": 24, "captions": {"segments": [{"text": "Open <tag> & review.", "frames": [12, 36]}]}})
        self.assertIn("00:00:00.500 --> 00:00:01.500", result)
        self.assertIn("Open &lt;tag&gt; &amp; review.", result)


class FullTrial(unittest.TestCase):
    setUpClass = classmethod(fixtures.SyntheticTimelineTests.setUpClass.__func__)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="p7 trial ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "projects"
        self.source = self.origin / "source.mp4"
        self.key = self.root / "fixture-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)], check=True)
        self.trust = self.root / "trusted-public-signers"
        public = self.key.with_suffix(".pub").read_text()
        self.trust.write_text("fixture@example.com,offline-fixture " + public)
        self.browser = os.environ.get("P7_CHROMIUM", "/usr/bin/chromium")

    def call(self, *args, base=None):
        return p7.execute(p7.parser().parse_args(["--root", str(base or self.base), "--project", "tutorial",
                         "--signers", str(self.trust), "--review-signers", str(self.trust),
                         "--chromium", self.browser, *map(str, args)]))

    def cli(self, *args, base=None, exit_code=0):
        command = [sys.executable, "-m", "pipeline.orchestrator", "--root", str(base or self.base),
                   "--project", "tutorial", "--signers", str(self.trust), "--review-signers", str(self.trust),
                   "--chromium", self.browser, *map(str, args)]
        result = subprocess.run(command, cwd=media.ROOT, capture_output=True, text=True, timeout=150)
        self.assertEqual(result.returncode, exit_code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def install(self, name, data):
        file = self.root / ("value-" + name.replace("/", "-"))
        file.write_bytes(p2.json_bytes(data))
        self.call("input", name, "--file", file)

    def challenge(self, stage, namespace, record_name, signature_name, base=None):
        record = self.call("challenge", stage, "--principal", "fixture@example.com", base=base)
        path = Path(tempfile.mkstemp(prefix="challenge-", dir=self.root)[1])
        path.write_bytes(p2.json_bytes(record))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", namespace, str(path)],
                       check=True, capture_output=True)
        if record_name:
            self.call("input", record_name, "--file", path, base=base)
        self.call("input", signature_name, "--file", str(path) + ".sig", base=base)

    def depend(self, stage, artifact, base=None):
        details = self.call("dependencies", base=base)
        ref = next(row for row in details["stages"] if row["stage"] == stage)["artifacts"][artifact]
        return (base or self.base) / "tutorial" / ref["path"]

    def test_production_v3_challenge_and_signature_via_orchestrator(self):
        # Exercise the non-fixture signing path with isolated synthetic media and a test-only key.
        # No real production project, provider, or rendering operation is involved.
        principal = "fixture@example.com"
        self.call("init", "--source", self.source)
        self.install("evidence.json", {"temporal_interval_seconds": .25, "min_gap_seconds": .1})
        self.install("semantic.json", {"speaking_rate": 600})
        self.assertEqual(self.cli("continue", exit_code=2)["stage"], "V2")
        context = self.call("context")
        frame = context["images"][0]["id"]
        scene = {"id": "scene", "start_us": 0, "end_us": 4_000_000, "observations": [
            {"id": "observed", "kind": "screen_content", "text": "Synthetic test pattern.",
             "question": None, "frame_ids": [frame]}]}
        scenes = {"version": 1, "context_sha256": context["semantic_context_sha256"],
                  "coverage": "sampled", "scenes": [scene]}
        draft = {"version": 1, "context_sha256": context["semantic_context_sha256"],
                 "scenes_sha256": digest(scenes), "language": "en", "segments": [
                     {**fixtures.row("a", 0, 1_000_000), "role": "procedure",
                      "observation_ids": ["observed"], "frame_ids": [frame], "text": "Test pattern."}]}
        self.install("scenes.json", scenes)
        self.install("draft.json", draft)
        self.install("usage.json", {"model_calls": 0, "input_tokens": None, "output_tokens": None})
        self.assertEqual(self.cli("resume", exit_code=2)["stage"], "V3")
        record = self.cli("--reviewer", principal, "challenge", "V3", "--principal", principal)
        self.assertEqual(record["reviewer"], principal)
        root = self.base / "tutorial"
        direct = subprocess.run([sys.executable, "-m", "pipeline.semantic_analysis",
                                 "--source", str(root / "inputs/source"), "--manifest",
                                 str(self.depend("V1", "manifest")), "--output-dir", str(root / "p2"),
                                 "challenge", "--reviewer", principal],
                                cwd=media.ROOT, capture_output=True, check=True, timeout=30)
        self.assertEqual(direct.stdout, p2.json_bytes(record))
        challenge = self.root / "production-path-test.json"
        challenge.write_bytes(direct.stdout)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", p2.NAMESPACE,
                        str(challenge)], check=True, capture_output=True)
        self.call("input", "narration.sig", "--file", str(challenge) + ".sig")
        # Same signed bytes must be rejected under a different, unauthorized principal.
        self.assertEqual(self.cli("--reviewer", "untrusted@example.com", "run", "V3",
                                  exit_code=1)["status"], "FAIL")
        self.assertEqual(self.cli("--reviewer", principal, "run", "V3")["status"], "PASS")
        self.assertEqual(self.call("--reviewer", principal, "status")["next"]["stage"], "V4")
        self.assertEqual(self.call("resources")["orchestrator_paid_requests"], 0)

    @unittest.skipUnless(os.getenv("P7_SMOKE") == "1", "requires local Chromium trial")
    def test_complete_resumable_fixture_final_and_portable_restore(self):
        source_hash = store.sha(self.source)
        self.call("init", "--source", self.source, "--fixture")
        self.install("evidence.json", {"temporal_interval_seconds": .25, "min_gap_seconds": .1})
        self.install("semantic.json", {"speaking_rate": 600})
        self.install("timeline.json", {"fps": 24, "width": 320, "height": 240})
        self.install("preview.json", {"max_height": 180, "max_review_frames": 4, "timeout_seconds": 120})
        self.assertEqual(self.cli("continue", exit_code=2)["stage"], "V2")
        context = self.call("context")
        self.assertLessEqual(context["image_count"], 24)
        scene = {"id": "scene", "start_us": 0, "end_us": 4_000_000, "observations": [
            {"id": "observed", "kind": "screen_content", "text": "Explicit synthetic fixture observation.",
             "question": None, "frame_ids": [context["images"][0]["id"]]}]}
        scenes = {"version": 1, "context_sha256": context["semantic_context_sha256"], "coverage": "sampled", "scenes": [scene]}
        draft = {"version": 1, "context_sha256": context["semantic_context_sha256"], "scenes_sha256": digest(scenes),
                 "language": "en", "segments": [
                     {**fixtures.row("a", 0, 1_000_000), "role": "procedure", "observation_ids": ["observed"],
                      "frame_ids": scene["observations"][0]["frame_ids"], "text": "Fixture panel."},
                     {**fixtures.row("b", 2_000_000, 3_200_000), "role": "procedure", "observation_ids": ["observed"],
                      "frame_ids": scene["observations"][0]["frame_ids"], "text": "Second fixture panel."}]}
        self.install("scenes.json", scenes)
        self.install("draft.json", draft)
        self.install("usage.json", {"model_calls": 0, "input_tokens": None, "output_tokens": None})
        self.assertEqual(self.cli("resume", exit_code=2)["stage"], "V3")
        self.challenge("V3", "video-tutorial-narration-fixture", None, "narration.sig")
        with patch.object(voice, "transport", side_effect=AssertionError("network forbidden")) as transport:
            waiting = self.call("continue")
            self.assertEqual(waiting["stage"], "V8", waiting)
            transport.assert_not_called()
        self.assertEqual(self.call("render-final")["status"], "BLOCKED")
        evidence = preview.read(self.depend("V7", "evidence"))
        feedback = {"version": 1, "decision": "approve", "checks": [
            {"id": key, "status": "PASS", "note": "Controlled visual fixture review.",
             "evidence": [evidence["images"][0]["id"]]} for key in preview.ROUTES if key not in preview.SOUND_CHECKS]}
        self.install("feedback.json", feedback)
        self.challenge("V8", preview.NAMESPACE + "-fixture", "preview-record.json", "preview.sig")
        self.assertEqual(self.call("run", "V8")["status"], "PASS")
        self.install("final.json", {"width": 320, "height": 240})
        self.assertEqual(self.call("render-final")["status"], "BLOCKED")
        self.install("final.json", {"width": 240, "height": 180})
        result = self.call("render-final")
        self.assertEqual(result["status"], "PASS", result)
        final = preview.read(self.depend("V9", "manifest"))
        self.assertTrue(final["fixture"])
        self.assertFalse(final["production_approved"])
        self.assertEqual(final["output_sha256"], store.sha(self.depend("V9", "video")))
        self.assertEqual((final["render_plan"]["width"], final["render_plan"]["height"]), (240, 180))
        self.assertEqual(final["render_plan"]["config"]["crf"], 18)
        self.assertEqual(preview.read(self.depend("V9", "report"))["status"], "PASS")
        published = self.depend("V9", "video")
        original_bytes = store.sha(published)
        current = self.base / "tutorial"
        original_state = p7.load(current)[1]
        self.install("final.json", {"crf": 19})
        with patch.object(preview_render, "render", side_effect=media.AnalysisError("controlled interruption")):
            self.assertEqual(self.call("render-final")["status"], "FAIL")
        self.assertEqual(p7.load(current)[1]["receipts"]["V9"], original_state["receipts"]["V9"])
        self.assertEqual(store.sha(published), original_bytes)
        self.install("final.json", {"width": 240, "height": 180, "crf": 18})
        recovered = p7.load(current)[1]
        recovered["running"] = {"stage": "V9", "binding": "interrupted"}
        p7.save_state(current, recovered)
        self.assertEqual(self.call("status")["interrupted"]["stage"], "V9")
        self.assertEqual(self.call("resume")["status"], "PASS")
        self.assertTrue(any(row["kind"] == "interrupted_stage_detected" for row in store.events(current)))
        preview_file = self.depend("V7", "preview")
        verified_bytes = preview_file.read_bytes()
        preview_file.write_bytes(verified_bytes + b"modified")
        self.assertEqual(self.call("render-final")["status"], "BLOCKED")
        preview_file.write_bytes(verified_bytes)
        resource_snapshot = self.call("resources")
        self.assertEqual(resource_snapshot["provider_ledger"]["intents"], 0)
        self.assertIsNone(resource_snapshot["worker_internal_tokens"])
        self.assertGreater(resource_snapshot["observed_totals"]["subprocess_count"], 0)
        print(f"P7 observed resource snapshot: {resource_snapshot['stage_invocations']} stage invocations, "
              f"{resource_snapshot['observed_totals']['subprocess_count']} child processes, "
              f"{resource_snapshot['observed_totals']['captured_subprocess_output_bytes']} captured output bytes, "
              f"{context['image_count']} context images / {context['image_bytes']} image bytes, "
              f"{context['text_context_bytes']} context JSON bytes.")
        archive = self.root / "complete.zip"
        self.assertEqual(self.call("export", archive)["kind"], "portable")
        fresh = self.root / "fresh-worker"
        self.assertEqual(self.cli("restore", archive, base=fresh)["recorded_stages"], 10)
        self.assertEqual(self.call("status", base=fresh)["next"]["stage"], "V4")
        self.assertEqual(self.call("render-final", base=fresh)["status"], "BLOCKED")
        restored_audio = self.cli("run", "V4", base=fresh)
        self.assertEqual(restored_audio["status"], "PASS")
        self.assertEqual(self.call("resources", base=fresh)["latest_voice"]["cached_segments"], 2)
        # Branding invalidates editing onward, preserving the exact approved voice assets.
        audio_sha = store.sha(self.depend("V4", "audio"))
        self.install("editing.json", {"branding": {"intro": {"frames": 2, "title": "Fixture branding"}}})
        self.assertEqual(self.call("status")["next"]["stage"], "V6")
        self.assertEqual(store.sha(self.depend("V4", "audio")), audio_sha)
        self.assertEqual(self.call("continue")["stage"], "V6")
        self.assertEqual(self.call("render-final")["status"], "BLOCKED")
        # A narration revision requires a new signature, but the unaffected segment is cached.
        self.call("revise", "V2", "Change the first fixture segment.")
        self.assertEqual(self.call("resume")["next"]["kind"], "revision")
        draft["segments"][0]["text"] = "Updated fixture panel."
        self.install("draft.json", draft)
        self.assertEqual(self.call("run", "V2")["status"], "PASS")
        self.assertEqual(self.call("run", "V3")["status"], "FAIL")
        self.challenge("V3", "video-tutorial-narration-fixture", None, "narration.sig")
        self.assertEqual(self.call("run", "V3")["status"], "PASS")
        self.assertEqual(self.call("run", "V4")["status"], "PASS")
        self.assertEqual(self.call("resources")["latest_voice"]["cached_segments"], 1)
        self.assertEqual(store.sha(self.source), source_hash)
        self.assertEqual(store.sha(self.base / "tutorial/inputs/source"), source_hash)
        print(f"P7 fixture: {final['render_plan']['frames']} frames at {final['render_plan']['fps']} fps, "
              f"240x180, {final['output_bytes']} bytes; restored cache 2/2, revised cache 1/2.")
