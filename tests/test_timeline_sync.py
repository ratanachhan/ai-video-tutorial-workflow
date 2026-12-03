import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from pipeline import media_analysis as p1
from pipeline import semantic_analysis as p2
from pipeline import timeline_sync as p4
from pipeline import voice_production as p3
from pipeline.contracts import digest
from pipeline.timeline_engine import frame_span, synchronize, trim_tracks, verify_tracks


def row(name, start, end):
    return {"id": name, "start_us": start, "end_us": end, "scene_id": "scene",
            "frame_ids": [], "observation_ids": []}


def make_tracks(rows, samples, **config):
    settings = {**p4.DEFAULTS, "fps": 24, **config}
    scene = {"start_us": 0, "end_us": 8_000_000, "observations": []}
    audio = {item["id"]: {"samples": n, "sample_rate": 48000} for item, n in zip(rows, samples)}
    return synchronize(Fraction(8), rows, {"scene": scene}, audio, settings, lambda _: {"decoded_frames": 24})


class ExactClockTests(unittest.TestCase):
    def test_frame_aligned_cuts_retime_cues_keep_samples_and_preserve_source_order(self):
        tracks = make_tracks([row("a", 1_000_000, 3_000_000), row("b", 5_000_000, 7_000_000)],
                             [48000, 48000])
        cuts = [{"frames": [0, 12]}, {"frames": [60, 96]}, {"frames": [180, 192]}]
        result = trim_tracks(tracks, Fraction(8), 24, cuts, {})
        verify_tracks(result, Fraction(8), 24)
        self.assertEqual(result["duration_frames"], 132)
        self.assertEqual([cue["frames"] for cue in result["narration"]], [[12, 36], [72, 96]])
        self.assertEqual([cue["samples"] for cue in result["narration"]], [48000, 48000])
        self.assertEqual([entry["kind"] for entry in result["video"]], ["cut", "source", "cut", "source", "cut"])
        self.assertEqual(result["silence"], [[0, 12], [36, 72], [96, 132]])
        self.assertEqual(result["conflicts"][0]["resolution"], "approval_required")

    def test_trims_reject_audio_loss_and_require_retained_nearby_evidence(self):
        tracks = make_tracks([row("a", 2_000_000, 4_000_000)], [48000])
        with self.assertRaisesRegex(p1.AnalysisError, "overlaps approved narration"):
            trim_tracks(tracks, Fraction(8), 24, [{"frames": [47, 49]}], {})
        evidence = {"frame-a": Fraction(1)}
        with self.assertRaisesRegex(p1.AnalysisError, "explicit replacements"):
            trim_tracks(tracks, Fraction(8), 24, [{"frames": [0, 25]}], evidence)
        trim = {"frames": [0, 25], "evidence_replacements": {"frame-a": 24}}
        with self.assertRaisesRegex(p1.AnalysisError, "retained source frame"):
            trim_tracks(tracks, Fraction(8), 24, [trim], evidence)
        trim["evidence_replacements"]["frame-a"] = 26
        duration = Fraction(383, 48)
        revised = trim_tracks(tracks, duration, 24, [trim, {"frames": [180, 192]}], evidence)
        verify_tracks(revised, duration, 24)
        self.assertEqual(revised["duration_frames"], 155)

    def test_half_open_adjacency_and_intentional_silence(self):
        schema = p1.read_json(p4.SCHEMA)
        Draft202012Validator.check_schema(schema)
        self.assertTrue(Draft202012Validator(schema).is_valid(
            {"scene_id": "a", "start_frame": 0, "duration_frames": 1, "audio_path": "a.wav"}))
        result = make_tracks([row("a", 0, 1_000_000), row("b", 1_000_000, 2_000_000)], [48000, 24000])
        self.assertEqual([r["frames"] for r in result["narration"]], [[0, 24], [24, 36]])
        self.assertEqual(result["silence"], [[36, 192]])
        self.assertEqual(result["conflicts"], [])

    def test_discontinuous_video_and_overlapping_audio_rejected(self):
        result = make_tracks([row("a", 0, 2_000_000)], [48000])
        verify_tracks(result, Fraction(8), 24)
        result["video"][0]["frames"] = [1, 192]
        with self.assertRaisesRegex(p1.AnalysisError, "discontinuous"):
            verify_tracks(result, Fraction(8), 24)
        result["video"][0]["frames"] = [0, 192]
        result["silence"][0] = [23, 192]
        with self.assertRaisesRegex(p1.AnalysisError, "partition"):
            verify_tracks(result, Fraction(8), 24)

    def test_forty_sequential_fractional_boundaries_without_drift(self):
        items = [row(f"seg-{i}", i * 103333, (i + 1) * 103333) for i in range(40)]
        result = make_tracks(items, [1800] * 40, fps=29)
        expected = [frame_span(Fraction(i * 103333, 1_000_000), Fraction(i * 103333, 1_000_000), 29)[0]
                    for i in range(40)]
        self.assertEqual([x["frames"][0] for x in result["narration"]], expected)
        self.assertEqual(result["duration_frames"], 232)
        self.assertEqual(result["conflicts"], [])

    def test_invalid_overlong_missing_and_overlapping_inputs(self):
        result = make_tracks([row("a", 0, 1_000_000), row("b", 500000, 1_500_000),
                              row("c", 2_000_000, 3_000_000), row("d", 7_000_000, 9_000_000)],
                             [72000, 24000])
        codes = {item["code"] for item in result["conflicts"]}
        self.assertTrue({"overlong_audio", "overlapping_windows", "audio_overlap", "missing_audio", "invalid_source_range"} <= codes)

    def test_bounded_slowdown_follows_hold_policy(self):
        result = make_tracks([row("a", 1_000_000, 2_000_000)], [50500], adjustments={"a": "either"},
                             min_rate="4/5", max_hold_frames=1)
        self.assertEqual([row["kind"] for row in result["video"]], ["source", "slow", "source"])
        self.assertEqual(result["video"][1]["rate"], "24/29")
        self.assertEqual(result["video"][1]["source_seconds"], ["7/4", "2"])
        self.assertEqual(result["conflicts"][0]["resolution"], "approval_required")


class SyntheticTimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(prefix="p4 source ")
        cls.addClassCleanup(temporary.cleanup)
        cls.origin = Path(temporary.name)
        source = cls.origin / "source.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=s=160x90:r=30000/1001:d=9", "-vf",
                        "drawbox=x=0:y=0:w=iw:h=ih:color=blue:t=fill:enable='between(t,3.5,5.5)',"
                        "select='not(eq(mod(n,7),3))'", "-fps_mode", "vfr", "-threads", "1", "-c:v", "mpeg4", str(source)],
                       check=True, capture_output=True, timeout=25)
        config = cls.origin / "sampling.json"
        config.write_bytes(p2.json_bytes({"temporal_interval_seconds": .25, "min_gap_seconds": .1}))
        result = p1.analyze("fixture", source, cls.origin / "p1", config)
        cls.manifest = Path(result["frame_manifest_json"])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="p4 run ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.origin / "source.mp4"
        self.p2, self.p3, self.output = (self.root / name for name in ("p2", "p3", "p4"))
        self.p2.mkdir()
        self.config = self.root / "timeline.json"
        self.config.write_bytes(p2.json_bytes({"fps": 24, "use_scene_gap": True, "adjustments": {"c": "hold"}}))
        self.fixture_approval = self.root / "fixture-approval.json"

    def make_audio(self, unresolved=False, short_cue=False):
        p2.prepare(self.p2, self.source, self.manifest, {}, {"speaking_rate": 600})
        state, context = p2.current_context(self.p2, self.source, self.manifest)
        definitions = [
            ("a", 0, 1_000_000, 0, 1_000_000, "Panel."),
            ("b", 2_000_000, 2_500_000, 1_000_000, 3_500_000, "Select Synchronization."),
            ("c", 4_000_000, 4_500_000, 3_500_000, 4_500_000, "Panel." if short_cue else "Inspect Synchronization."),
        ]
        if unresolved:
            definitions.append(("d", 7_000_000, 7_500_000, 6_000_000, 7_500_000, "Review Administration Settings."))
        scene_rows, narration = [], []
        for name, start, end, scene_start, scene_end, words in definitions:
            frame = next(item["id"] for item in context["frames"] if scene_start <= item["timestamp_us"] <= scene_end)
            observation = {"id": f"label-{name}", "kind": "screen_content", "text": "Synthetic timing fixture.",
                           "question": None, "frame_ids": [frame]}
            scene_rows.append({"id": name, "start_us": scene_start, "end_us": scene_end, "observations": [observation]})
            narration.append({**row(name, start, end), "scene_id": name, "role": "procedure",
                              "frame_ids": [frame], "observation_ids": [observation["id"]], "text": words})
        scenes = {"version": 1, "context_sha256": digest(context), "coverage": "sampled", "scenes": scene_rows}
        draft = {"version": 1, "context_sha256": digest(context), "scenes_sha256": digest(scenes),
                 "language": "en", "segments": narration}
        result = p2.finalize(self.p2, state, context, scenes, draft,
                             {"kind": "fixture", "model": None, "revision": "offline"},
                             {"model_calls": 0, "input_tokens": None, "output_tokens": None})
        script = Path(result["script"])
        self.fixture_approval.write_bytes(p2.json_bytes(p2.approval_record("offline-fixture", {
            "scope": "p3-offline-fixture-only", "script_sha256": p2.file_sha(script)})))
        args = p3.parser().parse_args(["--output-dir", str(self.p3), "--fixture-script", str(script),
                                       "--fixture-approval", str(self.fixture_approval), "generate"])
        with patch.object(p3, "transport", side_effect=AssertionError("network forbidden")) as provider:
            result = p3.execute(args)
            provider.assert_not_called()
        self.voice_plan = Path(result["voice_plan"])
        self.audio_manifest = Path(result["audio_manifest"])

    def options(self, action, extra=(), sub=()):
        return ["--source", str(self.source), "--manifest", str(self.manifest), "--output-dir", str(self.output),
                "--p2-dir", str(self.p2), "--p3-dir", str(self.p3), "--voice-plan", str(self.voice_plan),
                "--fixture-approval", str(self.fixture_approval), "--config", str(self.config), *extra, action, *sub]

    def run_stage(self, action, extra=(), sub=()):
        return p4.execute(p4.parser().parse_args(self.options(action, extra, sub)))

    def sign(self):
        approval = self.run_stage("challenge", sub=["--reviewer", "fixture@example.com"])
        record = self.root / "record.json"
        record.write_bytes(p2.json_bytes(approval))
        key = self.root / "test-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        trust = self.root / "allowed-signers"
        trust.write_text("fixture@example.com " + key.with_suffix(".pub").read_text())
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", p4.NAMESPACE + "-fixture", str(record)],
                       check=True, capture_output=True)
        return ["--signers", str(trust), "--approval-record", str(record), "--signature", str(record) + ".sig"]

    def test_vfr_fixture_safe_hold_exact_positions_and_unresolved_conflict(self):
        self.make_audio(unresolved=True)
        pts = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                       "frame=pts", "-of", "json", str(self.source)], timeout=10)
        ticks = [frame["pts"] for frame in json.loads(pts)["frames"]]
        self.assertGreater(len({b - a for a, b in zip(ticks, ticks[1:])}), 1)
        before = p2.file_sha(self.source, p1.MAX_SOURCE_BYTES)
        completed = subprocess.run([sys.executable, "-m", "pipeline.timeline_sync", *self.options("dry-run")],
                                   capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 2, completed.stderr)
        first = json.loads(completed.stdout)
        folder = Path(first["generation"])
        plan = p1.read_json(folder / "timeline-plan.json")
        self.assertEqual([item["frames"] for item in plan["narration"]], [[0,6], [48,61], [96,110], [170,187]])
        hold = plan["video"][1]
        self.assertEqual((hold["kind"], hold["frames"]), ("hold", [108,110]))
        self.assertGreaterEqual(hold["evidence"]["decoded_frames"], 8)
        self.assertEqual(plan["video"][-1]["source_seconds"][-1], plan["source"]["duration_seconds"])
        self.assertTrue(all(item["spoken_narration"] is False for item in plan["narration"]))
        self.assertEqual(first["status"], "BLOCKED")
        self.assertFalse((folder / "timeline.json").exists())
        self.assertEqual(self.run_stage("conflicts")["generation"], str(folder))
        second = Path(self.run_stage("dry-run", ["--force"])["generation"])
        self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()},
                         {p.name: p.read_bytes() for p in second.iterdir()})
        self.assertEqual(p2.file_sha(self.source, p1.MAX_SOURCE_BYTES), before)

    def test_unsigned_adjustments_signed_publication_recovery_and_invalidation(self):
        self.make_audio()
        self.assertEqual(self.run_stage("publish")["status"], "BLOCKED")
        signed = self.sign()
        self.assertEqual(self.run_stage("plan", signed)["status"], "APPROVED")
        result = self.run_stage("publish", signed)
        timeline = p1.read_json(Path(result["generation"]) / "timeline.json")
        self.assertEqual(timeline["status"], "VALIDATED")
        self.assertFalse(timeline["production_ready"])
        self.assertTrue(self.run_stage("validate", signed)["cache_hit"])
        before = p2.state(self.output)
        with patch.object(p2, "switch_state", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(p1.AnalysisError, "interrupted"):
                self.run_stage("publish", [*signed, "--force"])
        self.assertEqual(before, p2.state(self.output))
        self.assertTrue(self.run_stage("recover", signed)["cache_hit"])
        self.config.write_bytes(p2.json_bytes({**p1.read_json(self.config), "width": 1280}))
        self.assertEqual(self.run_stage("publish", signed)["status"], "BLOCKED")
        self.assertEqual(p2.state(self.output)["published"], before["published"])
        self.assertEqual(self.run_stage("validate", signed)["status"], "BLOCKED")
        self.assertEqual(self.run_stage("validate")["status"], "BLOCKED")

    def test_material_trim_requires_current_independent_signature(self):
        self.make_audio(short_cue=True)
        cut = {"frames": [192, 204], "reason": "Remove the idle fixture tail."}
        config = {"fps": 24, "use_scene_gap": True, "trims": [cut]}
        self.config.write_bytes(p2.json_bytes(config))
        self.assertEqual(self.run_stage("publish")["status"], "BLOCKED")
        signed = self.sign()
        result = self.run_stage("publish", signed)
        timeline = p1.read_json(Path(result["generation"]) / "timeline.json")
        self.assertEqual(timeline["status"], "VALIDATED")
        self.assertEqual([(row["kind"], row["frames"]) for row in timeline["video"] if row["kind"] == "cut"],
                         [("cut", [192, 192])])
        self.config.write_bytes(p2.json_bytes({**config, "trims": [{**cut, "frames": [192, 205]}]}))
        self.assertEqual(self.run_stage("publish", signed)["status"], "BLOCKED")

    def test_motion_proof_rejected_and_corrupted_dependencies_fail(self):
        self.make_audio(unresolved=True)
        cfg = p1.read_json(self.config)
        cfg["adjustments"]["d"] = "hold"
        self.config.write_bytes(p2.json_bytes(cfg))
        result = self.run_stage("conflicts")
        conflicts = p1.read_json(Path(result["generation"]) / "timing-conflicts.json")
        self.assertIn(("d", "unsafe_adjustment"), {(r["segment_id"], r["code"]) for r in conflicts})
        audio = self.p3 / p1.read_json(self.audio_manifest)["segments"][0]["audio"]
        data = audio.read_bytes()
        audio.unlink()
        with self.assertRaisesRegex(p1.AnalysisError, "Missing or corrupted audio"):
            self.run_stage("plan")
        audio.write_bytes(data + b"corrupt")
        with self.assertRaisesRegex(p1.AnalysisError, "Missing or corrupted audio"):
            self.run_stage("plan")
        audio.write_bytes(data)
        approval = self.fixture_approval.read_bytes()
        self.fixture_approval.write_bytes(approval.replace(b"offline-fixture", b"changed-reviewer"))
        with self.assertRaisesRegex(p1.AnalysisError, "stale offline fixture approval"):
            self.run_stage("plan")
        self.fixture_approval.write_bytes(approval)
        manifest = p1.read_json(self.audio_manifest)
        manifest["script_sha256"] = "a" * 64
        self.audio_manifest.write_bytes(p2.json_bytes(manifest))
        with self.assertRaisesRegex(p1.AnalysisError, "Stale or corrupted"):
            self.run_stage("plan")
