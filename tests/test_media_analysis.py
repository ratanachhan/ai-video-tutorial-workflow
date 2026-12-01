import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from pipeline import media_analysis as p1


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires local FFmpeg and FFprobe")
class MediaAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = tempfile.TemporaryDirectory(prefix="p1 fixtures ")
        cls.addClassCleanup(cls.fixtures.cleanup)
        directory = Path(cls.fixtures.name)
        cls.cuts = directory / "hard cuts.mp4"
        cls.static = directory / "static screen.mp4"
        cls.short = directory / "one frame.mp4"
        cls.vfr = directory / "variable timestamps.mp4"
        cls.make_video(cls.static, "-f", "lavfi", "-i", "color=blue:s=192x108:r=10:d=8")
        cls.make_video(cls.short, "-f", "lavfi", "-i", "color=blue:s=192x108:r=10:d=0.1")
        cls.make_video(
            cls.vfr, "-f", "lavfi", "-i", "testsrc2=s=192x108:r=10:d=3",
            "-vf", "select='not(mod(n,3))+eq(n,28)'", "-fps_mode", "vfr",
        )
        inputs = [arg for color in ("black", "white", "black", "white", "black", "white")
                  for arg in ("-f", "lavfi", "-i", f"color={color}:s=192x108:r=10:d=1")]
        streams = "".join(f"[{i}:v]" for i in range(6))
        cls.make_video(
            cls.cuts, *inputs, "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=6",
            "-filter_complex_threads", "1", "-filter_complex", f"{streams}concat=n=6:v=1:a=0[v]",
            "-map", "[v]", "-map", "6:a", "-c:a", "aac",
        )

    @staticmethod
    def make_video(path, *args):
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", *args, "-threads", "1", "-c:v", "mpeg4", str(path)],
            check=True, capture_output=True, timeout=20,
        )

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="p1 results ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "analysis output"
        self.config = self.root / "analysis settings.json"

    def run_analysis(self, source, settings=None, force=False):
        if settings is not None:
            self.config.write_text(json.dumps(settings), encoding="utf-8")
        return p1.analyze("demo", source, self.output, self.config if settings is not None else None, force)

    @staticmethod
    def manifest(result):
        return json.loads(Path(result["frame_manifest_json"]).read_bytes())

    def test_valid_media_with_audio_and_source_preservation(self):
        before = hashlib.sha256(self.cuts.read_bytes()).hexdigest()
        original = self.cuts.stat()
        result = self.run_analysis(self.cuts)
        media = json.loads(Path(result["media_json"]).read_bytes())
        self.assertEqual(media["source_sha256"], before)
        self.assertEqual(media["size_bytes"], original.st_size)
        self.assertAlmostEqual(media["duration_seconds"], 6)
        self.assertIn("mp4", media["container_format"].split(","))
        self.assertEqual(media["video"], {"codec": "mpeg4", "width": 192, "height": 108,
                                          "frame_rate": "10/1"})
        self.assertTrue(media["has_audio"])
        self.assertEqual(media["audio"], {"codec": "aac", "sample_rate_hz": 16000})
        self.assertEqual(hashlib.sha256(self.cuts.read_bytes()).hexdigest(), before)
        self.assertEqual(self.cuts.stat().st_mtime_ns, original.st_mtime_ns)

    def test_missing_corrupted_and_unsupported(self):
        broken = self.root / "broken.mp4"
        broken.write_bytes(self.cuts.read_bytes()[:40])
        wave = self.root / "audio only.wav"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "sine=duration=0.1", str(wave)], check=True, capture_output=True, timeout=10)
        for source, error in ((self.root / "absent.mp4", "does not exist"),
                              (broken, "Invalid or corrupted"),
                              (wave, "Unsupported recording")):
            with self.subTest(source=source), self.assertRaisesRegex(p1.AnalysisError, error):
                self.run_analysis(source)
        self.assertFalse(list((self.output / "demo").glob("*.json")))

    def test_decodable_header_with_truncated_video_fails_publication(self):
        complete = self.root / "complete.mkv"
        self.make_video(complete, "-f", "lavfi", "-i", "testsrc2=s=320x180:r=12:d=4")
        broken = self.root / "truncated.mkv"
        broken.write_bytes(complete.read_bytes()[:complete.stat().st_size // 2])
        with self.assertRaisesRegex(p1.AnalysisError, "decode or processing error"):
            self.run_analysis(broken)
        self.assertFalse(list((self.output / "demo").glob("*.json")))

    def test_short_without_audio_and_static_temporal_sampling(self):
        short = self.run_analysis(self.short)
        media = json.loads(Path(short["media_json"]).read_bytes())
        self.assertFalse(media["has_audio"])
        self.assertIsNone(media["audio"])
        self.assertEqual([f["timestamp_us"] for f in self.manifest(short)["frames"]], [0])
        self.assertIn("representative_targets_coincide", short["limitations"])

        static = self.run_analysis(self.static, {"temporal_interval_seconds": 1, "min_gap_seconds": 0.25})
        manifest = self.manifest(static)
        self.assertEqual(manifest["visual_candidate_timestamps_us"], [])
        reasons = {reason for frame in manifest["frames"] for reason in frame["reasons"]}
        self.assertEqual(reasons, {"beginning", "middle", "ending", "temporal"})
        self.assertEqual(manifest["coverage"], "sampled")

    def test_visual_changes_and_configured_frame_budget(self):
        options = {"scene_threshold": 0.2, "min_gap_seconds": 0.25}
        full = self.manifest(self.run_analysis(self.cuts, options))
        self.assertEqual(full["visual_candidate_timestamps_us"], [i * 1_000_000 for i in range(1, 6)])
        self.assertIn("visual_change", {r for frame in full["frames"] for r in frame["reasons"]})
        bounded = self.run_analysis(self.cuts, {**options, "max_frames": 3})
        manifest = self.manifest(bounded)
        self.assertEqual(bounded["frame_limit"], 3)
        self.assertEqual(len(manifest["frames"]), 3)
        self.assertIn("visual_candidates_omitted_for_budget", manifest["limitations"])
        generation = Path(bounded["media_json"]).parent
        self.assertEqual(len(list(generation.glob("*.png"))), 3)
        with self.assertRaisesRegex(p1.AnalysisError, "Invalid max_frames"):
            self.run_analysis(self.cuts, {"max_frames": 25})

    def test_default_cap_with_many_temporal_targets(self):
        result = self.run_analysis(self.static, {"temporal_interval_seconds": 0.25, "min_gap_seconds": 0.001})
        self.assertEqual(result["frame_limit"], 24)
        self.assertEqual(result["frames_selected"], 24)
        self.assertIn("frame_budget_reached", result["limitations"])

    def test_variable_frame_rate_timestamps_match_ffprobe(self):
        metadata = subprocess.check_output([
            "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_frames",
            "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(self.vfr),
        ], timeout=10)
        actual = {int(Fraction(f["best_effort_timestamp_time"]) * 1_000_000)
                  for f in json.loads(metadata)["frames"]}
        result = self.run_analysis(self.vfr, {"temporal_interval_seconds": 0.5, "min_gap_seconds": 0.1})
        frames = self.manifest(result)["frames"]
        self.assertGreater(len(frames), 2)
        self.assertTrue({f["timestamp_us"] for f in frames} <= actual)
        self.assertEqual([f["timestamp_us"] for f in frames], sorted({f["timestamp_us"] for f in frames}))
        self.assertEqual([f["id"] for f in frames],
                         [f"frame-{f['timestamp_us']:012d}" for f in frames])

    def test_cache_reuse_force_config_source_and_artifact_invalidation(self):
        source = self.root / "replaceable recording.mp4"
        shutil.copyfile(self.static, source)
        first = self.run_analysis(source)
        with patch.object(p1, "inspect", side_effect=AssertionError("cache should skip probe")):
            again = self.run_analysis(source)
        self.assertTrue(again["cache_hit"])
        self.assertEqual(again["frame_manifest_json"], first["frame_manifest_json"])
        forced = self.run_analysis(source, force=True)
        self.assertFalse(forced["cache_hit"])
        self.assertEqual(forced["cache_key"], first["cache_key"])
        self.assertNotEqual(forced["frame_manifest_json"], first["frame_manifest_json"])
        self.assertEqual(self.manifest(forced), self.manifest(first))
        self.assertNotEqual(self.run_analysis(source, {"max_frames": 2})["cache_key"], first["cache_key"])
        image = Path(forced["media_json"]).parent / self.manifest(forced)["frames"][0]["file"]
        image.write_bytes(b"damaged")
        self.assertFalse(self.run_analysis(source)["cache_hit"])
        shutil.copyfile(self.short, source)
        self.assertNotEqual(self.run_analysis(source)["cache_key"], first["cache_key"])

    def test_cache_binds_algorithm_and_tool_versions(self):
        first = self.run_analysis(self.static)
        with patch.object(p1, "ALGORITHM", "new-algorithm"):
            self.assertNotEqual(self.run_analysis(self.static)["cache_key"], first["cache_key"])

        command = p1.command

        def version_change(args, *pos, **kwargs):
            stdout, stderr = command(args, *pos, **kwargs)
            if args == ["ffprobe", "-version"]:
                stdout += b"fixture feature toggle\n"
            return stdout, stderr

        with patch.object(p1, "command", side_effect=version_change):
            self.assertNotEqual(self.run_analysis(self.static)["cache_key"], first["cache_key"])

    def test_interrupted_publish_preserves_prior_valid_evidence(self):
        first = self.run_analysis(self.static)
        with patch.object(Path, "replace", side_effect=OSError("simulated pointer interruption")):
            with self.assertRaisesRegex(OSError, "simulated pointer interruption"):
                self.run_analysis(self.static, force=True)
        project = self.output / "demo"
        self.assertFalse(list(project.glob(".work-*")))
        self.assertEqual(len(list(project.glob("*.json"))), 1)
        cached = self.run_analysis(self.static)
        self.assertTrue(cached["cache_hit"])
        self.assertEqual(cached["frame_manifest_json"], first["frame_manifest_json"])

    def test_rejects_output_project_containing_source(self):
        source = self.output / "demo" / "private.mp4"
        source.parent.mkdir(parents=True)
        shutil.copyfile(self.short, source)
        with self.assertRaisesRegex(p1.AnalysisError, "Source must be outside"):
            self.run_analysis(source)

    def test_cli_with_spaces_and_failure_exit(self):
        args = [sys.executable, "-m", "pipeline.media_analysis", "--project", "demo",
                "--output-dir", str(self.output), "--source"]
        good = subprocess.run([*args, str(self.cuts)], capture_output=True, text=True, timeout=20)
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(json.loads(good.stdout)["status"], "PASS")
        bad = subprocess.run([*args, str(self.root / "missing.mp4")], capture_output=True,
                             text=True, timeout=20)
        self.assertNotEqual(bad.returncode, 0)
        self.assertEqual(bad.stdout, "")


class CommandTests(unittest.TestCase):
    def test_subprocess_failure_and_timeout(self):
        with self.assertRaisesRegex(p1.AnalysisError, "failed .*7"):
            p1.command([sys.executable, "-c", "raise SystemExit(7)"], 1, io.BytesIO())
        with self.assertRaisesRegex(p1.AnalysisError, "timed out"):
            p1.command([sys.executable, "-c", "import time; time.sleep(5)"], 0.1, io.BytesIO())

    def test_bounded_process_and_artifact_output(self):
        args = [sys.executable, "-c", "print('a' * 5000)"]
        with patch.object(p1, "MAX_COMMAND_BYTES", 64):
            with self.assertRaisesRegex(p1.AnalysisError, "size limit"):
                p1.command(args, 1, io.BytesIO())
        capture = io.BytesIO()
        with patch.object(p1, "MAX_ARTIFACT_BYTES", 64):
            with self.assertRaisesRegex(p1.AnalysisError, "size limit"):
                p1.command(args, 1, io.BytesIO(), stdout_file=capture)
        self.assertLessEqual(len(capture.getvalue()), 64)
