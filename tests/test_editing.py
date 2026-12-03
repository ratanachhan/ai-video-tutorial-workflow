import json
import os
import struct
import subprocess
import unittest
from bisect import bisect_right
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator

from pipeline import editing as p5
from pipeline import editing_media, editing_plan
from pipeline import media_analysis as p1
from pipeline import semantic_analysis as p2
from pipeline import timeline_sync as p4
from pipeline.timeline_engine import video_track
import test_timeline_sync as fixtures


class EditingClockTests(unittest.TestCase):
    def test_fractional_slowdown_and_vfr_floor_and_hold(self):
        fps = 24
        edits = [
            {"kind": "slow", "start": "1/4", "end": "1/2", "extra": "1/24", "rate": "6/7", "evidence": {}},
            {"kind": "hold", "start": "3/4", "end": "3/4", "extra": "1/12", "rate": "0",
             "evidence": {"hold_frame_seconds": "333333/500000"}},
        ]
        video, total = video_track(Fraction(1), edits, fps)
        timeline = {"video": video, "config": {"fps": fps}, "source": {"duration_seconds": "1"}}
        times = list(editing_media.source_times(timeline))
        self.assertEqual((times[7], times[12]), (Fraction(2, 7), Fraction(13, 28)))
        self.assertEqual(total, 27)
        unit = Fraction(1, 126)
        # P4 stores a microsecond-rounded hold PTS. It can round down.
        ticks = [0, 21, 42, 84, 100, 122]
        picked = list(editing_media.frame_selection(timeline, ticks, unit))
        self.assertEqual(picked[19:21], [(3, Fraction(2, 3))] * 2)
        self.assertEqual(picked[7], (1, Fraction(1, 6)))

    def test_source_mapping_skips_a_cut_without_skipping_a_retained_vfr_frame(self):
        cut = {"kind": "cut", "start": "1/2", "end": "5/4", "extra": "-3/4", "rate": "0", "evidence": None}
        video, total = video_track(Fraction(2), [cut], 4)
        timeline = {"video": video, "config": {"fps": 4}, "source": {"duration_seconds": "2"}}
        self.assertEqual(total, 5)
        self.assertEqual(list(editing_media.source_times(timeline)),
                         [Fraction(n, 4) for n in [0, 1, 5, 6, 7]])
        picked = list(editing_media.frame_selection(timeline, [0, 1, 3, 5, 6, 8], Fraction(1, 4)))
        self.assertEqual([frame for frame, _ in picked], [0, 1, 3, 4, 4])

    def test_exclusive_end_frame_is_decoded_but_cannot_be_selected(self):
        source = {"path": "test.mp4", "stream_index": 0, "start_pts": 100,
                  "time_base": "1/100", "duration_seconds": "1"}
        video, _ = video_track(Fraction(1), [], 2)
        timeline = {"source": source, "video": video, "config": {"fps": 2, "timeout_seconds": 5}}

        def probe(ticks):
            def run(_command, *, stdout, **_kwargs):
                stdout.write("".join(f"{tick}\n" for tick in ticks).encode())
            return patch.object(editing_media.subprocess, "run", side_effect=run)

        with probe([100, 160, 200]):
            ticks, unit = editing_media.presentation_frames(timeline, None)
            self.assertEqual(ticks, [100, 160, 200])
            self.assertEqual(list(editing_media.frame_selection(timeline, ticks, unit)), [(0, Fraction(0))] * 2)
        with probe([100, 160, 201]), self.assertRaisesRegex(p1.AnalysisError, "outside the validated"):
            editing_media.presentation_frames(timeline, None)
        timeline["video"] = [{"kind": "hold", "frames": [0, 1],
                              "evidence": {"hold_frame_seconds": "1"}}]
        with self.assertRaisesRegex(p1.AnalysisError, "Approved hold"):
            list(editing_media.frame_selection(timeline, ticks, unit))

    def test_approved_segment_captions_use_p4_frames_and_intro_offset(self):
        timeline = {"fixture": False, "approval": None, "bindings": {}, "duration_frames": 72,
                    "video": [], "config": {"width": 320, "height": 240, "fps": 24},
                    "narration": [{"id": "spoken", "frames": [7, 31]}]}
        script = {"language": "km", "segments": [{"id": "spoken", "text": "សួស្តី 👩🏽‍💻"}]}
        branding = {**editing_plan.NEUTRAL, "intro": {"frames": 5, "title": "Tutorial"}, "logo_sha256": None}
        with patch.object(editing_plan, "settings", return_value=(
                [], branding, {"position": "bottom", "band": .23}, None)):
            plan, _, captions, _ = editing_plan.build(timeline, "a" * 64, script, {},
                                                       {"frames": []}, None, "b" * 64)
        self.assertEqual(captions["segments"], [{"id": "spoken", "frames": [12, 36], "text": "សួស្តី 👩🏽‍💻"}])
        self.assertEqual(plan["output"]["duration_frames"], 77)
        self.assertTrue(plan["approval_required"])

    def test_edit_schema_and_untrusted_paths(self):
        Draft202012Validator.check_schema(p1.read_json(editing_plan.SCHEMA))
        for settings in ({"branding": {"logo": "../private.png"}}, {"source_audio": "mix"},
                         {"bookends": {"intro": "../private.mp4"}},
                         {"effects": [{"type": "exec"}]}, {"captions": {"band": float("nan")}}):
            with self.assertRaises(p1.AnalysisError):
                editing_plan.finite(settings)
                editing_plan.validate(settings, "input")


class EditingStageTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.SyntheticTimelineTests.setUpClass.__func__)
    setUp = fixtures.SyntheticTimelineTests.setUp
    make_audio = fixtures.SyntheticTimelineTests.make_audio
    options = fixtures.SyntheticTimelineTests.options
    run_stage = fixtures.SyntheticTimelineTests.run_stage
    sign = fixtures.SyntheticTimelineTests.sign

    def prepare(self):
        self.make_audio()
        original_config = p1.read_json(self.config)
        self.config.write_bytes(p2.json_bytes({**original_config, "width": 320, "height": 240}))
        self.run_stage("plan")
        self.timing = self.sign()
        self.timeline_generation = Path(self.run_stage("publish", self.timing)["generation"])
        self.editor = self.root / "editor.json"
        self.editor.write_text("{}")
        self.p5_root = self.root / "p5"

    def run_editing(self, action, extra=(), sub=()):
        timing = {"--approval-record": "--timing-approval", "--signature": "--timing-signature"}
        args = ["--source", str(self.source), "--manifest", str(self.manifest), "--output-dir", str(self.p5_root),
                "--p2-dir", str(self.p2), "--p3-dir", str(self.p3), "--p4-dir", str(self.output),
                "--voice-plan", str(self.voice_plan), "--fixture-approval", str(self.fixture_approval),
                "--timeline-config", str(self.config), "--config", str(self.editor),
                *(timing.get(value, value) for value in self.timing), *extra, action, *sub]
        return p5.execute(p5.parser().parse_args(args))

    def material_edits(self, bookends=False):
        _, current = p2.current_context(self.p2, self.source, self.manifest)
        screenshot = next(row["id"] for row in current["frames"] if 0 <= row["timestamp_us"] <= 1_000_000)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=cyan:s=32x16",
                        "-frames:v", "1", "-threads", "1", str(self.root / "mark.png")],
                       check=True, capture_output=True, timeout=15)
        config = {
            "branding": {"logo": "mark.png", "intro": {"frames": 3, "title": "Synthetic timing test"},
                         "outro": {"frames": 4, "title": "End of test"}},
            "effects": [{"id": "observe", "type": "highlight", "frames": [10, 16], "layer": 10, "ease_frames": 1,
                         "target": {"x": .3, "y": .3, "w": .2, "h": .2},
                         "evidence": {"scene_id": "a", "observation_id": "label-a", "frame_id": screenshot}}],
        }
        if bookends:
            config.pop("branding")
            config["bookends"] = dict(editing_media.BOOKENDS)
            for slot, color, frequency in (("intro", "red", 523), ("outro", "blue", 827)):
                path = self.root / config["bookends"][slot]
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                f"color=c={color}:s=160x90:r=24:d=1", "-f", "lavfi", "-i",
                                f"sine=frequency={frequency}:sample_rate=48000:duration=1", "-c:v", "libx264",
                                "-c:a", "aac", "-ac", "2", "-threads", "1", str(path)],
                               check=True, capture_output=True, timeout=15)
        self.editor.write_bytes(p2.json_bytes(config))
        result = self.run_editing("plan")
        self.assertEqual(result["status"], "AWAITING_APPROVAL")
        with self.assertRaisesRegex(p1.AnalysisError, "Independent editing approval"):
            self.run_editing("publish")
        record = self.run_editing("challenge", sub=["--reviewer", "fixture@example.com"])
        approval_path = self.root / "edit-approval.json"
        approval_path.write_bytes(p2.json_bytes(record))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.root / "test-key"), "-n",
                        editing_plan.NAMESPACE + "-fixture", str(approval_path)], check=True, capture_output=True)
        return ["--editing-approval", str(approval_path), "--editing-signature", str(approval_path) + ".sig"]

    def test_bookends_preserve_source_files_and_bind_approval(self):
        self.prepare()
        extra = self.material_edits(bookends=True)
        generation = Path(self.run_editing("publish", extra)["generation"])
        comp = p1.read_json(generation / "composition.json")
        timeline = p1.read_json(self.timeline_generation / "timeline.json")
        self.assertEqual(comp["content_start"], 24)
        self.assertEqual(comp["duration_frames"], timeline["duration_frames"] + 48)
        self.assertEqual(comp["silence"], [[a + 24, b + 24] for a, b in timeline["silence"]])
        self.assertEqual([row["frames"] for row in comp["narration"]],
                         [[a + 24, b + 24] for a, b in (row["frames"] for row in timeline["narration"])])
        for clip in comp["bookends"].values():
            self.assertEqual(clip["sha256"], p2.file_sha(self.root / clip["asset"]))
            self.assertEqual(clip["sha256"], p2.file_sha(generation / "assets" / clip["asset"]))
        self.assertTrue(self.run_editing("validate", extra)["cache_hit"])
        outro = self.root / "outro.mp4"
        outro.write_bytes((self.root / "intro.mp4").read_bytes())
        with self.assertRaisesRegex(p1.AnalysisError, "approval is stale"):
            self.run_editing("publish", extra)
        outro.unlink()
        outro.symlink_to(self.root / "intro.mp4")
        with self.assertRaisesRegex(p1.AnalysisError, "authorized directory"):
            self.run_editing("plan")

    def test_material_approvals_cache_and_recovery(self):
        self.prepare()
        extra = self.material_edits()
        before = p2.file_sha(self.source, p1.MAX_SOURCE_BYTES)
        generation = Path(self.run_editing("publish", extra)["generation"])
        comp = p1.read_json(generation / "composition.json")
        self.assertEqual((comp["width"], comp["height"], comp["fps"]), (320, 240, 24))
        self.assertEqual((comp["content_start"], comp["duration_frames"] - comp["content_frames"]), (3, 7))
        self.assertEqual(comp["narration"][0]["frames"], [3, 9])
        self.assertEqual(comp["silence"][0], [0, 3])
        self.assertTrue(comp["fixture"])
        self.assertEqual(comp["captions"]["segments"], [])
        self.assertEqual(comp["branding"]["logo_sha256"], p2.file_sha(generation / "assets/logo.png"))
        self.assertTrue(self.run_editing("validate", extra)["cache_hit"])
        state = p2.state(self.p5_root)
        with patch.object(p2, "switch_state", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(p1.AnalysisError, "interrupted"):
                self.run_editing("publish", [*extra, "--force"])
        self.assertEqual(state, p2.state(self.p5_root))
        self.assertTrue(self.run_editing("recover", extra)["cache_hit"])
        frame = generation / "assets/frames/0.png"
        copy = frame.read_bytes()
        frame.write_bytes(copy + b"damage")
        with self.assertRaisesRegex(p1.AnalysisError, "No matching"):
            self.run_editing("validate", extra)
        frame.write_bytes(copy)
        changed = p1.read_json(self.editor)
        changed["effects"][0]["color"] = "#EEEE00"
        self.editor.write_bytes(p2.json_bytes(changed))
        with self.assertRaisesRegex(p1.AnalysisError, "approval is stale"):
            self.run_editing("publish", extra)
        self.assertEqual(state, p2.state(self.p5_root))
        self.assertEqual(p2.file_sha(self.source, p1.MAX_SOURCE_BYTES), before)

    def test_stale_p4_and_logo_escape(self):
        self.prepare()
        config = p1.read_json(self.config)
        self.config.write_bytes(p2.json_bytes({**config, "width": 480}))
        with self.assertRaisesRegex(p1.AnalysisError, "exact timing approval"):
            self.run_editing("publish")
        self.config.write_bytes(p2.json_bytes(config))
        folder = self.root / "branding"
        folder.mkdir()
        self.editor = folder / "editor.json"
        (folder / "logo.png").symlink_to(self.source)
        self.editor.write_bytes(p2.json_bytes({"branding": {"logo": "logo.png", "intro": {"frames": 2, "title": "Test"}}}))
        with self.assertRaisesRegex(p1.AnalysisError, "authorized directory"):
            self.run_editing("publish")

    @unittest.skipUnless(os.getenv("P5_SMOKE") == "1", "Run with P5_SMOKE=1 for a complete Remotion render")
    def test_synthetic_remotion_end_to_end(self):
        self.prepare()
        before = p2.file_sha(self.source, p1.MAX_SOURCE_BYTES)
        generation = Path(self.run_editing("publish", self.material_edits())["generation"])
        composition = p1.read_json(generation / "composition.json")
        output = self.root / "synthetic-smoke.mp4"
        diagnostics = Path(os.environ.get("P5_SMOKE_LOG", self.root / "render.log"))
        with diagnostics.open("w") as log:
            rendered = subprocess.run([
                str(p1.ROOT / "node_modules/.bin/remotion"), "render", "src/index.ts", "TutorialP5", str(output),
                "--props", str(generation / "composition.json"), "--public-dir", str(generation / "assets"),
                "--browser-executable", os.getenv("P5_CHROMIUM", "/usr/bin/chromium"),
                "--concurrency", "2", "--log", "error", "--is-production=false",
            ], cwd=p1.ROOT, stdout=log, stderr=log, timeout=180)
        self.assertEqual(rendered.returncode, 0, f"See render log: {diagnostics}")
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                         "stream=time_base:frame=pts", "-of", "json", str(output)])
        info = json.loads(probe)
        unit = Fraction(info["streams"][0]["time_base"])
        self.assertEqual([row["pts"] * unit for row in info["frames"]],
                         [Fraction(frame, 24) for frame in range(composition["duration_frames"])])
        raw = subprocess.check_output(["ffmpeg", "-v", "error", "-threads", "1", "-i", str(output),
                                       "-an", "-pix_fmt", "rgb24", "-threads", "1", "-f", "rawvideo", "-"])
        frame_size = composition["width"] * composition["height"] * 3
        self.assertEqual(len(raw) // frame_size, composition["duration_frames"])
        self.assertEqual(p2.file_sha(self.source, p1.MAX_SOURCE_BYTES), before)
        timeline = p1.read_json(self.timeline_generation / "timeline.json")
        hold = next(row for row in timeline["video"] if row["kind"] == "hold")
        hold_set = range(*(frame + composition["content_start"] for frame in hold["frames"]))
        pixels = [raw[i * frame_size:(i + 1) * frame_size] for i in hold_set]
        self.assertGreaterEqual(len(pixels), 2)
        for frame in pixels[1:]:
            self.assertLess(sum(abs(a - b) for a, b in zip(pixels[0], frame)) / frame_size, 1.0)
        bitmap_index = (generation / "assets.tsv").read_text().splitlines()
        picked = [Fraction(line.split("\t")[2]) for line in bitmap_index[:composition["content_frames"]]]
        self.assertEqual(len(set(picked[slice(*hold["frames"])])), 1)
        ticks, pts_unit = editing_media.presentation_frames(timeline, None)
        self.assertGreater(len({b - a for a, b in zip(ticks, ticks[1:])}), 1)
        self.assertEqual(picked, [time for _, time in editing_media.frame_selection(timeline, ticks, pts_unit)])
        source_pixels = subprocess.check_output(["ffmpeg", "-v", "error", "-threads", "1", "-i", str(self.source),
                                                 "-an", "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-threads", "1",
                                                 "-f", "rawvideo", "-"])
        source_stride = 160 * 90 * 3
        self.assertEqual(len(source_pixels), len(ticks) * source_stride)
        # Sample motion frames outside the annotation window against the independently decoded VFR source.
        for content_frame in (4, 31, 73, 160):
            selected = bisect_right(ticks, Fraction(content_frame, 24) / pts_unit + ticks[0]) - 1
            if content_frame >= hold["frames"][1]:
                extra = Fraction(timeline["adjustments"][0]["extra"])
                selected = bisect_right(ticks, (Fraction(content_frame, 24) - extra) / pts_unit + ticks[0]) - 1
            absolute = (content_frame + composition["content_start"]) * frame_size
            differences = []
            for y in range(0, 90, 3):
                for x in range(0, 160, 3):
                    source_start = selected * source_stride + (y * 160 + x) * 3
                    render_start = absolute + ((18 + 2 * y) * 320 + 2 * x) * 3
                    differences.extend(abs(a - b) for a, b in zip(source_pixels[source_start:source_start + 3],
                                                                   raw[render_start:render_start + 3]))
            self.assertLess(sum(differences) / len(differences), 15, f"Source content mismatch at frame {content_frame}")

        pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(output), "-vn", "-ac", "1",
                                       "-ar", "48000", "-f", "s16le", "-"])
        samples = [sample for sample, in struct.iter_unpack("<h", pcm)]
        for row in composition["narration"]:
            start = row["frames"][0] * 2000
            end = start + row["samples"]
            self.assertGreater(max(map(abs, samples[start + 1500:end - 1500])), 500)
            self.assertLess(max(map(abs, samples[start - 2000:start - 1200])), 200)
        for start, end in composition["silence"]:
            if end - start > 3:
                self.assertLess(max(map(abs, samples[(start + 1) * 2000:(end - 1) * 2000])), 200)
        print(f"P5 synthetic smoke: {composition['duration_frames']} decoded frames at 24 fps, "
              f"{len(composition['narration'])} audio windows, {len(hold_set)} hold frames, "
              "four decoded source-frame comparisons, source SHA-256 unchanged.")
