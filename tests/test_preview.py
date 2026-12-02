import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import media_analysis as media
from pipeline import preview as p6
from pipeline import preview_quality as qa
from pipeline import preview_render as renderer
from pipeline import semantic_analysis as p2
import test_editing as editing_fixtures
import test_timeline_sync as timeline_fixtures


class PreviewContracts(unittest.TestCase):
    def test_dimensions_and_rendering_bounds(self):
        self.assertEqual(renderer.dimensions(1920, 1080, 720), (1280, 720))
        self.assertEqual(renderer.dimensions(320, 240, 720), (320, 240))
        self.assertEqual(renderer.dimensions(1080, 1920, 720), (396, 704))
        with self.assertRaises(media.AnalysisError):
            renderer.dimensions(1918, 1080, 720)
        with self.assertRaises(media.AnalysisError):
            p6.validate({**p6.DEFAULTS, "max_review_frames": 25}, "config")

    def test_process_timeout_and_decoder_limit(self):
        with tempfile.TemporaryFile() as log, tempfile.TemporaryFile() as output:
            with self.assertRaisesRegex(media.AnalysisError, "timed out"):
                qa.stream_output(["python3", "-c", "import time; time.sleep(3)"], .1, log, output, 1000)
            with self.assertRaisesRegex(media.AnalysisError, "limit"):
                qa.stream_output(["python3", "-c", "print('x'*1000)"], 3, log, output, 12)
        with tempfile.TemporaryDirectory() as name, tempfile.TemporaryFile() as log:
            directory = Path(name)
            cli = directory / "renderer"
            cli.write_text("#!/bin/sh\nsleep 5\n")
            cli.chmod(0o700)
            plan = {"width": 320, "height": 240, "config": {**p6.DEFAULTS, "timeout_seconds": 1}}
            with patch.object(renderer, "CLI", cli):
                with self.assertRaisesRegex(media.AnalysisError, "rendering timed out"):
                    renderer.render(directory, plan, {}, directory, Path("browser"), log)

    def test_review_gate_and_targeted_routing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "feedback.json"
            feedback = {"version": 1, "decision": "approve", "checks": [
                {"id": key, "status": "PASS", "note": "Fixture evidence reviewed.", "evidence": ["frame-00000000"]}
                for key in p6.ROUTES if key not in p6.SOUND_CHECKS]}
            path.write_bytes(p2.json_bytes(feedback))
            evidence = {"images": [{"id": "frame-00000000"}]}
            comp = {"narration": []}
            plan = {"fixture": True}
            failed = qa.finding("broken_decode", "technical", "FAIL", True, False, "Rerender.")
            with self.assertRaisesRegex(media.AnalysisError, "block preview approval"):
                p6.feedback_for(path, plan, {"status": "FAIL", "findings": [failed]}, evidence, comp)
            self.assertEqual(p6.feedback_for(path, plan, {"status": "PASS", "findings": []}, evidence, comp), feedback)
            feedback["decision"] = "revision_requested"
            feedback["checks"] = [
                {"id": "evidence_coverage", "status": "FAIL", "note": "Need a missing transition.", "evidence": []},
                {"id": "framing", "status": "FAIL", "note": "Target cropped.", "evidence": ["frame-00000000"]}]
            self.assertEqual([row["stage"] for row in p6.routes([failed], feedback)], ["P1", "P5", "P6"])
            feedback["checks"].append({"id": "pronunciation", "status": "PASS", "note": "Tones.", "evidence": []})
            path.write_bytes(p2.json_bytes(feedback))
            with self.assertRaisesRegex(media.AnalysisError, "Synthetic tones"):
                p6.feedback_for(path, plan, {"status": "PASS", "findings": []}, evidence, comp)

    def test_original_bookend_review_is_required_and_routes_to_editing(self):
        comp = {"narration": [], "content_start": 24, "content_frames": 48,
                "branding": {"bookends": {"intro": {"frames": 24}, "outro": {"frames": 24}}}}
        evidence = {"images": [{"id": "frame-00000000"}, {"id": "frame-00000072"}]}
        plan, report = {"fixture": True}, {"status": "PASS", "findings": []}
        feedback = {"version": 1, "decision": "approve", "checks": [
            {"id": key, "status": "PASS", "note": "Synthetic visual evidence.",
             "evidence": ["frame-00000000"]} for key in p6.ROUTES if key not in p6.SOUND_CHECKS]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "feedback.json"
            path.write_bytes(p2.json_bytes(feedback))
            with self.assertRaisesRegex(media.AnalysisError, "all applicable"):
                p6.feedback_for(path, plan, report, evidence, comp)
            note = {"id": "original_bookends", "status": "PASS", "note": "Both clips reviewed.",
                    "evidence": ["frame-00000000", "audio:bookend-intro", "audio:bookend-outro"]}
            feedback["checks"].append(note)
            path.write_bytes(p2.json_bytes(feedback))
            with self.assertRaisesRegex(media.AnalysisError, "within its window"):
                p6.feedback_for(path, plan, report, evidence, comp)
            note["evidence"].append("frame-00000072")
            path.write_bytes(p2.json_bytes(feedback))
            self.assertEqual(p6.feedback_for(path, plan, report, evidence, comp), feedback)
            note["status"] = "FAIL"
            self.assertEqual(p6.routes([], feedback)[0]["stage"], "P5")

    def test_scope_includes_exact_preview_report_and_feedback(self):
        plan = {"fixture": True, "bindings": dict.fromkeys(("timeline_sha256", "composition_sha256",
                "editing_plan_sha256", "script_sha256", "narration_approval_sha256", "audio_sha256"), "x")}
        report = {"preview_sha256": "a", "status": "PASS", "findings": []}
        scope = p6.scope_for(plan, report, {}, {"decision": "approve"})
        self.assertEqual(scope["protocol"], "video-tutorial-preview-fixture")
        modified = p6.scope_for(plan, {**report, "preview_sha256": "b"}, {}, {"decision": "approve"})
        changed_report = p6.scope_for(plan, {**report, "status": "FAIL"}, {}, {"decision": "approve"})
        self.assertNotEqual(scope["preview_sha256"], modified["preview_sha256"])
        self.assertNotEqual(scope["quality_report_sha256"], changed_report["quality_report_sha256"])

    def test_candidates_deduplicate_and_prioritize(self):
        timeline = {"video": [{"kind": "source", "source_seconds": ["0", "4"],
                               "output_seconds": ["0", "4"], "rate": "1", "frames": [0, 96]}]}
        comp = {"fps": 24, "duration_frames": 100, "content_start": 2, "content_frames": 96,
                "effects": [{"type": "zoom", "id": "focus", "frames": [4, 10]}],
                "captions": {"segments": [{"id": "first", "frames": [6, 12]}]}}
        found = renderer.candidates(comp, timeline, [{"start_us": 0, "end_us": 1000000}], {"findings": []})
        self.assertEqual([r[0] for r in found[:2]], [0, 99])
        labels = dict((i, labels) for i, labels, _ in found)
        self.assertEqual(labels[6], ["caption:first:entry", "zoom:focus:entry"])
        self.assertEqual(len(found), len(labels))


class MediaDefectTests(unittest.TestCase):
    def test_bad_resolution_clock_codec_and_missing_audio(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as log:
            root = Path(temp)
            bad = root / "bad.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=s=160x90:r=20:d=1", "-c:v", "libx264", "-threads", "1", str(bad)],
                           check=True, capture_output=True)
            policy = media.read_json(qa.POLICY)
            plan = {"config": p6.DEFAULTS, "frames": 30, "fps": 24, "width": 320, "height": 240,
                    "bindings": {"source_sha256": p2.file_sha(bad)}}
            comp = {"fixture": True, "content_start": 0, "effects": [], "captions": {"segments": []},
                    "narration": [{"id": "expected"}]}
            with patch.object(qa, "mapping_qa"):
                report = qa.analyze(bad, plan, comp, {"video": []}, root, bad, policy, log)
                failures = {note["id"] for note in report["findings"] if note["blocks_approval"]}
                self.assertTrue({"resolution", "frame_rate", "frame_count", "presentation_timestamps",
                                 "video_duration", "container_duration", "audio_stream"} <= failures)
                wrong_format = root / "disguised.mp4"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(bad),
                                "-c", "copy", "-f", "matroska", str(wrong_format)], check=True, capture_output=True)
                unusable = qa.analyze(wrong_format, plan, comp, {"video": []}, root, bad, policy, log)
                self.assertTrue(any(row["blocks_approval"] for row in unusable["findings"]))
                wrong_codec = root / "mpeg4.mp4"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(bad), "-c:v", "mpeg4",
                                str(wrong_codec)], check=True, capture_output=True)
                unusable = qa.analyze(wrong_codec, plan, comp, {"video": []}, root, bad, policy, log)
                self.assertTrue(unusable["findings"][0]["blocks_approval"])
                self.assertEqual(unusable["findings"][0]["id"], "container_codecs")
                broken = root / "corrupt.mp4"
                broken.write_bytes(b"broken video and audio")
                report = qa.analyze(broken, plan, comp, {"video": []}, root, bad, policy, log)
                self.assertEqual(report["status"], "FAIL")
                self.assertEqual(report["findings"][0]["id"], "complete_decode")

    def test_audio_silence_and_clipping(self):
        with tempfile.TemporaryDirectory() as temp, tempfile.TemporaryFile() as log:
            root = Path(temp)
            encoded = root / "audio.mp4"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "aevalsrc=if(lt(t\\,1)\\,0\\,sin(2*PI*400*t)*1.6):s=48000:d=2",
                            "-ac", "2", "-c:a", "aac", str(encoded)], check=True, capture_output=True)
            stream = qa.probe(encoded, 10, log)["streams"][0]
            policy = media.read_json(qa.POLICY)
            plan = {"config": p6.DEFAULTS, "frames": 48, "fps": 24}
            clip = {"id": "silent_clip", "frames": [0, 24], "samples": 48000, "sample_rate": 48000}
            notes = []
            qa.audio_qa(notes, encoded, stream, plan, {"narration": [clip], "silence": [[24, 48]]}, policy, 2, log)
            states = {row["id"]: row["status"] for row in notes}
            self.assertEqual((states["narration_0"], states["silence_0"], states["clipping"]), ("FAIL", "FAIL", "REVIEW"))
            notes = []
            good = {**clip, "frames": [24, 48]}
            qa.audio_qa(notes, encoded, stream, plan, {"narration": [good], "silence": [[0, 24]]}, policy, 2, log)
            states = {row["id"]: row["status"] for row in notes}
            self.assertEqual((states["narration_0"], states["silence_0"]), ("PASS", "PASS"))
            encoded.write_bytes(encoded.read_bytes()[:200])
            with self.assertRaises(media.AnalysisError):
                qa.audio_qa([], encoded, stream, plan, {"narration": [good], "silence": []}, policy, 2, log)


class PreviewTrial(unittest.TestCase):
    setUpClass = classmethod(timeline_fixtures.SyntheticTimelineTests.setUpClass.__func__)
    setUp = timeline_fixtures.SyntheticTimelineTests.setUp
    make_audio = timeline_fixtures.SyntheticTimelineTests.make_audio
    options = timeline_fixtures.SyntheticTimelineTests.options
    run_stage = timeline_fixtures.SyntheticTimelineTests.run_stage
    sign = timeline_fixtures.SyntheticTimelineTests.sign
    prepare = editing_fixtures.EditingStageTests.prepare
    run_editing = editing_fixtures.EditingStageTests.run_editing
    material_edits = editing_fixtures.EditingStageTests.material_edits

    def call(self, action, extra=(), sub=()):
        translation = {"--approval-record": "--timing-approval", "--signature": "--timing-signature"}
        args = ["--source", str(self.source), "--manifest", str(self.manifest), "--p2-dir", str(self.p2),
                "--p3-dir", str(self.p3), "--p4-dir", str(self.output), "--p5-dir", str(self.p5_root),
                "--voice-plan", str(self.voice_plan), "--output-dir", str(self.target), "--config", str(self.editor),
                "--preview-config", str(self.settings), "--fixture-approval", str(self.fixture_approval),
                "--timeline-config", str(self.config), "--chromium", os.environ.get("P6_CHROMIUM", "/usr/bin/chromium"),
                *(translation.get(value, value) for value in self.timing), *self.edits, *extra, action, *sub]
        return p6.execute(p6.parser().parse_args(args))

    @unittest.skipUnless(os.environ.get("P8_ASSEMBLY_SMOKE") == "1", "Requires local Chromium assembly trial")
    def test_original_bookends_full_preview_and_defects(self):
        self.prepare()
        for role, color, hz in (("intro", "red", 440), ("outro", "green", 660)):
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            f"color=c={color}:s=320x240:r=24:d=2", "-f", "lavfi", "-i",
                            f"sine=frequency={hz}:sample_rate=48000:duration=2",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-threads", "1",
                            "-c:a", "aac", "-ac", "2", "-t", "2", str(self.root / f"{role}.mp4")],
                           check=True, capture_output=True, timeout=30)
        self.editor.write_bytes(p2.json_bytes({"bookends": {"intro": "intro.mp4", "outro": "outro.mp4"}}))
        self.assertEqual(self.run_editing("plan")["status"], "AWAITING_APPROVAL")
        record = self.run_editing("challenge", sub=["--reviewer", "fixture@example.com"])
        approval = self.root / "assembly-record.json"
        approval.write_bytes(p2.json_bytes(record))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.root / "test-key"),
                        "-n", "video-tutorial-editing-fixture", str(approval)], check=True, capture_output=True)
        self.edits = ["--editing-approval", str(approval), "--editing-signature", str(approval) + ".sig"]
        generation = Path(self.run_editing("publish", self.edits)["generation"])
        comp = p6.read(generation / "composition.json")
        self.assertEqual(comp["content_start"], 48)
        self.assertEqual(comp["duration_frames"], comp["content_frames"] + 96)
        self.assertTrue(all(a >= 48 and b <= 48 + comp["content_frames"] for a, b in comp["silence"]))
        self.target = self.root / "assembly-preview"
        self.settings = self.root / "assembly-preview.json"
        self.settings.write_text('{"max_height":180,"max_review_frames":12,"timeout_seconds":180}')
        result = self.call("render")
        report = p6.read(Path(result["generation"]) / "quality-report.json")
        self.assertEqual(result["status"], "PASS", report)
        status = {row["id"]: row["status"] for row in report["findings"]}
        for role in ("intro", "outro"):
            self.assertEqual(status[f"bookend_video_{role}"], "PASS")
            self.assertEqual(status[f"bookend_audio_{role}"], "PASS")
            self.assertEqual(p2.file_sha(self.root / f"{role}.mp4"), p2.file_sha(generation / "assets" / f"{role}.mp4"))
        # A technically valid but wrong soundtrack must fail the original audio comparison.
        folder = Path(result["generation"])
        muted = self.root / "muted.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(folder / "preview.mp4"),
                        "-c:v", "copy", "-af", "volume=0", "-c:a", "aac", str(muted)],
                       check=True, capture_output=True, timeout=60)
        plan = p6.read(folder / "preview-plan.json")
        timeline = p6.read(self.timeline_generation / "timeline.json")
        with tempfile.TemporaryFile() as log:
            checked = qa.analyze(muted, plan, comp, timeline, generation, self.source, media.read_json(qa.POLICY), log)
        self.assertEqual(checked["status"], "FAIL")
        self.assertTrue(any(row["id"] == "bookend_audio_intro" and row["status"] == "FAIL" for row in checked["findings"]))
        # Changing the staged clip invalidates the composition.
        clip = generation / "assets/intro.mp4"
        clip.write_bytes(clip.read_bytes() + b"changed")
        with self.assertRaises(media.AnalysisError):
            self.run_editing("validate", self.edits)

    @unittest.skipUnless(os.environ.get("P6_SMOKE") == "1", "Run with P6_SMOKE=1 for the full preview trial")
    def test_synthetic_preview_technical_qa_approval_and_recovery(self):
        self.prepare()
        self.edits = self.material_edits()
        active_p5 = Path(self.run_editing("publish", self.edits)["generation"])
        self.target = self.root / "p6"
        self.settings = self.root / "p6-settings.json"
        self.settings.write_text('{"max_height":180,"max_review_frames":4,"timeout_seconds":120}')
        source_hash = p2.file_sha(self.source, media.MAX_SOURCE_BYTES)
        self.assertEqual(self.call("plan")["status"], "PLANNED")
        result = self.call("render")
        if result["status"] != "PASS":
            print(p6.read(Path(result["generation"]) / "quality-report.json"))
        self.assertEqual(result["status"], "PASS")
        folder = Path(result["generation"])
        manifest = p6.read(folder / "review-frames.json")
        self.assertEqual((result["frames"], result["fps"], result["review_frames"]), (224, 24, 4))
        self.assertEqual((result["width"], result["height"]), (240, 180))
        self.assertGreater(result["omitted"], 0)
        self.assertEqual(manifest["candidate_count"], result["review_frames"] + result["omitted"])
        self.assertEqual(result["image_bytes"], sum(row["bytes"] for row in manifest["images"]))
        report = p6.read(folder / "quality-report.json")
        status = {row["id"]: row["status"] for row in report["findings"]}
        for name in ("presentation_timestamps", "frame_count", "audio_decode", "narration_0",
                     "narration_1", "narration_2", "hold_0", "source_frame_mapping", "decoded_source_samples", "source_sha256"):
            self.assertEqual(status[name], "PASS")
        self.assertTrue(self.call("verify")["cache_hit"])
        self.assertTrue(self.call("recover")["cache_hit"])
        before = p2.state(self.target)["published"]
        with patch.object(renderer, "render", side_effect=media.AnalysisError("controlled render failure")):
            with self.assertRaisesRegex(media.AnalysisError, "controlled render failure"):
                self.call("recover", ["--force"])
        self.assertEqual(p2.state(self.target)["published"], before)
        self.assertEqual(self.call("route", sub=["--attempt"])["routes"][0]["stage"], "P6")
        with tempfile.TemporaryDirectory(dir=self.target) as staging:
            material = Path(staging) / "preview.mp4"
            shutil.copyfile(folder / "preview.mp4", material)
            shutil.copytree(folder / "review-frames", Path(staging) / "review-frames")
            saved = {name: (folder / name).read_text() for name in before["files"] if name != "preview.mp4"}
            with patch.object(p2, "switch_state", side_effect=OSError("interrupted publication")):
                with self.assertRaisesRegex(OSError, "interrupted publication"):
                    p6.publish(self.target, p2.state(self.target), "published", "preview", saved,
                               (material, p6.DEFAULTS["max_output_bytes"]))
        self.assertEqual(p2.state(self.target)["published"], before)
        self.assertTrue(self.call("recover")["cache_hit"])
        path = self.root / "feedback.json"
        feedback = {"version": 1, "decision": "approve", "checks": [
            {"id": key, "status": "PASS", "note": "Fixture evidence.", "evidence": [manifest["images"][0]["id"]]}
            for key in p6.ROUTES if key not in p6.SOUND_CHECKS]}
        path.write_bytes(p2.json_bytes(feedback))
        record = self.call("challenge", sub=["--reviewer", "fixture@example.com", "--feedback", str(path)])
        record_file = self.root / "preview-record.json"
        record_file.write_bytes(p2.json_bytes(record))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.root / "test-key"), "-n", p6.NAMESPACE + "-fixture",
                        str(record_file)], check=True, capture_output=True)
        signature = ["--feedback", str(path), "--record", str(record_file), "--signature", str(record_file) + ".sig"]
        trust = ["--review-signers", str(self.root / "allowed-signers")]
        approved = self.call("review", trust, signature)
        self.assertEqual(approved["status"], "FIXTURE_APPROVED")
        self.assertFalse(approved["production_approved"])
        self.assertEqual(self.call("verify-approval", trust, signature)["status"], "FIXTURE_APPROVED")
        revised_path = self.root / "revision.json"
        revised_path.write_bytes(p2.json_bytes({"version": 1, "decision": "revision_requested", "checks": [
            {"id": "framing", "status": "FAIL", "note": "Controlled reviewer fixture.",
             "evidence": [manifest["images"][0]["id"]]}]}))
        revise = self.call("challenge", sub=["--reviewer", "fixture@example.com", "--feedback", str(revised_path)])
        revise_record = self.root / "revision-record.json"
        revise_record.write_bytes(p2.json_bytes(revise))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.root / "test-key"), "-n", p6.NAMESPACE + "-fixture",
                        str(revise_record)], check=True, capture_output=True)
        decision = self.call("review", trust, ["--feedback", str(revised_path), "--record", str(revise_record),
                                               "--signature", str(revise_record) + ".sig"])
        self.assertEqual(decision["status"], "REVISION_REQUESTED")
        self.assertFalse(decision["production_approved"])
        self.assertEqual(self.call("route")["routes"][0]["stage"], "P5")
        feedback["checks"][0]["note"] = "Updated review invalidates signature."
        path.write_bytes(p2.json_bytes(feedback))
        with self.assertRaisesRegex(media.AnalysisError, "Stale preview signature"):
            self.call("verify-approval", trust, signature)
        for name in ("quality-report.json", "preview.mp4"):
            with self.subTest(name=name):
                path = folder / name
                value = path.read_bytes()
                path.write_bytes(value + b"modified")
                with self.assertRaisesRegex(media.AnalysisError, "No intact"):
                    self.call("verify-approval", trust, signature)
                path.write_bytes(value)
        composition = active_p5 / "composition.json"
        composition.write_bytes(composition.read_bytes() + b"changed")
        with self.assertRaisesRegex(media.AnalysisError, "No matching validated composition"):
            self.call("inspect")
        self.assertEqual(p2.file_sha(self.source, media.MAX_SOURCE_BYTES), source_hash)
        print(f"P6 trial: {result['frames']} frames, {result['fps']} fps, {result['review_frames']} review images, "
              f"{result['image_bytes']} image bytes, {result['omitted']} omitted, 3 audio windows, 2 held frames.")
