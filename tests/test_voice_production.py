import copy
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from jsonschema import Draft202012Validator

from pipeline import media_analysis as p1
from pipeline import semantic_analysis as p2
from pipeline import voice_production as p3
from pipeline.contracts import digest
from pipeline.media_analysis import AnalysisError, read_json
from pipeline.voice_audio import inspect_audio
from pipeline.voice_providers import request_for, synthetic, transport


def script(kind="fixture"):
    segments = []
    timing = []
    for index, text in enumerate(("Open Settings.", "Find the display panel.")):
        name = f"step-{index}"
        start = index * 4_000_000
        segments.append({"id": name, "role": "procedure", "scene_id": "scene",
                         "observation_ids": ["label"], "frame_ids": ["frame-000000000000"],
                         "start_us": start, "end_us": start + 4_000_000, "text": text})
        timing.append({"segment_id": name, "estimated_duration_us": 2_000_000,
                       "available_duration_us": 4_000_000, "units": 4, "suggested_max_units": 10})
    return {"version": 1, "context_sha256": "a"*64, "scenes_sha256": "b"*64, "language": "en",
            "segments": segments, "timing": timing, "issues": [],
            "provenance": {"kind": kind, "model": "fixture", "revision": "offline"},
            "usage": {"model_calls": 0, "input_tokens": None, "output_tokens": None}}


def paid(**overrides):
    return {"provider": "openai", "model": "gpt-4o-mini-tts", "voice": "alloy", "response_format": "wav",
            "allow_paid_tts": True, "max_requests": 2, "max_billable_text_bytes": 100,
            "max_spend_microusd": 20, "max_price_per_request_microusd": 10,
            "pricing_reference": "Mock contractual ceiling", **overrides}


class ContractTests(unittest.TestCase):
    def test_schema_and_voice_validation(self):
        Draft202012Validator.check_schema(read_json(p3.SCHEMA))
        self.assertEqual(p3.configuration({}, "en")["provider"], "synthetic")
        for cfg in ({"api_key": "some-key"}, {"language": "km"}, {"provider": "openai"},
                    paid(speed=5), paid(model="tts-1", guidance="Clear"),
                    paid(max_price_per_request_microusd=None), {"provider": "manual", "voice": "alloy"}):
            with self.subTest(cfg=cfg), self.assertRaises(AnalysisError):
                p3.configuration(cfg, "en")

    def test_external_request_contracts_and_exact_text(self):
        text = "Open Settings — then Display."
        openai = request_for(p3.configuration(paid(guidance="Read the labels clearly.", speed=.95), "en"), text)
        self.assertEqual(openai.host, "api.openai.com")
        self.assertEqual(openai.path, "/v1/audio/speech")
        self.assertEqual(openai.body, {"input": text, "model": "gpt-4o-mini-tts", "voice": "alloy",
                                      "response_format": "wav", "instructions": "Read the labels clearly.",
                                      "speed": .95})
        cfg = p3.configuration({"provider": "elevenlabs", "model": "eleven_flash_v2_5", "voice": "abc123",
             "response_format": "mp3_44100_128", "provider_settings": {"stability": .5}, "speed": .9,
             "dictionaries": [{"pronunciation_dictionary_id": "id", "version_id": "v1"}]}, "en")
        eleven = request_for(cfg, text)
        self.assertEqual(eleven.path, "/v1/text-to-speech/abc123?output_format=mp3_44100_128")
        self.assertEqual(eleven.body["text"], text)
        self.assertEqual(eleven.body["language_code"], "en")
        self.assertEqual(eleven.body["voice_settings"], {"stability": .5, "speed": .9})
        self.assertEqual(eleven.body["pronunciation_dictionary_locators"], cfg["dictionaries"])
        self.assertNotIn("language_code", request_for({**cfg, "model": "eleven_multilingual_v2"}, text).body)

    def test_transport_errors_do_not_reveal_credentials(self):
        cfg = p3.configuration(paid(), "en")
        request = request_for(cfg, "Open Settings.")
        with tempfile.TemporaryDirectory() as folder, patch(
                "pipeline.voice_providers.http.client.HTTPSConnection") as client:
            connection = client.return_value
            connection.request.side_effect = TimeoutError("secret-from-provider")
            with self.assertRaisesRegex(AnalysisError, "timed out") as exc:
                transport(request, "openai", "private-key-123", 2, Path(folder) / "output")
            self.assertNotIn("secret-from-provider", str(exc.exception))
            self.assertNotIn("private-key-123", str(exc.exception))
            self.assertEqual(connection.request.call_args.args[3]["Authorization"], "Bearer private-key-123")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg")
class VoiceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="p3 voice fixtures ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / "p3 output"
        self.output.mkdir()
        self.config = self.root / "config.json"
        self.script = self.root / "script.json"
        self.fixture_approval = self.root / "fixture-approval.json"

    def fixture(self, value):
        if self.script.exists():
            self.script.unlink()
            self.fixture_approval.unlink()
        self.script.write_bytes(p2.json_bytes(value))
        artifact = {"scope": "p3-offline-fixture-only", "script_sha256": p2.file_sha(self.script)}
        self.fixture_approval.write_bytes(p2.json_bytes(p2.approval_record("offline-fixture", artifact)))
        return p3.fixture_script(self.script, self.fixture_approval)

    def production_stub(self):
        value = script("codex")
        return value, digest(value), "c"*64, False

    def options(self, overrides=None, action="generate", **params):
        if overrides is not None:
            self.config.write_bytes(p2.json_bytes(overrides))
        args = dict(action=action, config=self.config if overrides is not None else None,
                    imports=None, live=False, dry_run=False, p2_dir=None, spend_signers=None,
                    spend_record=None, spend_signature=None)
        return SimpleNamespace(**{**args, **params})

    def test_synthetic_cli_dry_run_and_segment_reuse_after_explicit_fixture_revision(self):
        value = script()
        approved = self.fixture(value)
        cli = [sys.executable, "-m", "pipeline.voice_production", "--output-dir", str(self.output),
               "--fixture-script", str(self.script), "--fixture-approval", str(self.fixture_approval)]
        with patch.object(p3, "transport", side_effect=AssertionError("network forbidden")) as transport_mock:
            dry = p3.generate(self.output, self.options(action="generate", dry_run=True), approved)
            self.assertEqual(dry["execution"], "NOT RUN")
            self.assertFalse(list((self.output / "cache").iterdir()))
            result = subprocess.run([*cli, "generate"], text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            first = p3.generate(self.output, self.options(), approved)
            self.assertEqual(first["totals"]["cached_segments"], 2)
            first_audio = read_json(Path(first["audio_manifest"]))
            self.assertTrue(all(not row["spoken_narration"] for row in first_audio["segments"]))
            changed = copy.deepcopy(value)
            changed["segments"][1]["text"] = "Find the screen resolution."
            self.script.write_bytes(p2.json_bytes(changed))
            with self.assertRaisesRegex(AnalysisError, "stale"):
                p3.fixture_script(self.script, self.fixture_approval)
            approved = self.fixture(changed)
            second = p3.generate(self.output, self.options(), approved)
            self.assertEqual(second["totals"]["cached_segments"], 1)
            second_audio = read_json(Path(second["audio_manifest"]))
            self.assertEqual([row["source"] for row in second_audio["segments"]], ["cached", "synthetic"])
            self.assertEqual(first_audio["segments"][0]["cache_key"], second_audio["segments"][0]["cache_key"])
            self.assertNotEqual(first_audio["segments"][1]["cache_key"], second_audio["segments"][1]["cache_key"])
            transport_mock.assert_not_called()

    def test_manual_inspection_duration_and_overlong_report(self):
        path = self.root / "manual original.wav"
        with wave.open(str(path), "wb") as source:
            source.setparams((2, 2, 16000, 0, "NONE", "not compressed"))
            source.writeframes(bytes(16000 * 4 * 5))
        signature = p2.file_sha(path, 32 * 1024**2)
        mapping = self.root / "audio inputs.json"
        mapping.write_bytes(p2.json_bytes({"step-0": path.name, "step-1": path.name}))
        value = self.production_stub()
        result = p3.generate(self.output, self.options({"provider":"manual"}, imports=mapping), value)
        self.assertEqual(result["overlong_segments"], ["step-0", "step-1"])
        for row in read_json(Path(result["audio_manifest"]))["segments"]:
            self.assertEqual(row["metadata"]["duration_us"], 5_000_000)
            self.assertEqual(row["metadata"]["sample_rate_hz"], 48000)
            self.assertEqual(row["metadata"]["channels"], 1)
            self.assertEqual(row["metadata"]["decode_integrity"], "PASS")
        self.assertEqual(p2.file_sha(path, 32 * 1024**2), signature)
        path.write_bytes(b"broken")
        with self.assertRaises(AnalysisError):
            inspect_audio(path, 5, io.BytesIO())

    def test_corrupt_cache_and_voice_change_are_misses(self):
        approved = self.fixture(script())
        config = p3.configuration(paid(), "en")
        config2 = p3.configuration(paid(voice="nova", speed=.9), "en")
        keys = [p3.prepare_segments(approved[0], cfg, None)[0]["key"] for cfg in (config, config2)]
        self.assertNotEqual(*keys)
        result = p3.generate(self.output, self.options(), approved)
        artifact = read_json(Path(result["audio_manifest"]))
        (self.output / artifact["segments"][0]["audio"]).write_bytes(b"corrupted")
        self.assertEqual(p3.generate(self.output, self.options(), approved)["totals"]["cached_segments"], 1)

    def test_unapproved_or_fixture_cannot_route_to_paid(self):
        with self.assertRaisesRegex(AnalysisError, "Missing"):
            p3.fixture_script(self.script, self.fixture_approval)
        fixture = self.fixture(script())
        with patch.object(p3, "transport") as network:
            with self.assertRaisesRegex(AnalysisError, "synthetic audio only"):
                p3.generate(self.output, self.options(paid()), fixture)
            with self.assertRaisesRegex(AnalysisError, "independent signed spending"):
                p3.generate(self.output, self.options(paid()), self.production_stub())
            network.assert_not_called()

    def test_pricing_and_all_runtime_budget_preflights(self):
        value = self.production_stub()
        with patch.object(p3, "transport") as network:
            for options, error in [
                (paid(max_requests=1), "request_limit_exceeded"),
                (paid(max_billable_text_bytes=1), "billable_quantity_limit_exceeded"),
                (paid(max_spend_microusd=19), "spending_limit_exceeded"),
                (paid(max_price_per_request_microusd=None, pricing_reference=None),
                 "verified_price_ceiling_unavailable"),
                (paid(allow_paid_tts=False), "paid_tts_disabled"),
            ]:
                with self.subTest(error=error), self.assertRaisesRegex(AnalysisError, error):
                    p3.generate(self.output, self.options(options, live=True), value)
            network.assert_not_called()

    @unittest.skipUnless(shutil.which("ssh-keygen"), "requires OpenSSH")
    def test_independent_spending_signature_and_mocked_live_response(self):
        value = self.production_stub()
        args = self.options(paid(), live=True)
        p3.initialize(self.output)
        cfg = p3.configuration(paid(), "en")
        plan = p3.make_plan(self.output, cfg, value, p3.prepare_segments(value[0], cfg, None))
        key = self.root / "authorization-key"
        signer = "operator@example.test"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                       check=True, timeout=10)
        trust = self.root / "trusted"
        trust.write_text(signer + " " + key.with_suffix(".pub").read_text())
        record = self.root / "spending.json"
        record.write_bytes(p2.json_bytes(p3.spend_record(plan, signer, int(time.time()) + 180)))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", p3.SPENDING_NAMESPACE, str(record)],
                       check=True, capture_output=True, timeout=10)
        args.spend_signers, args.spend_record = trust, record
        args.spend_signature = record.with_suffix(".json.sig")
        def fake(request, provider, credential, timeout, destination):
            synthetic(request.body["input"], destination)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "offline-mock-key"}), patch.object(
                p3, "transport", side_effect=fake) as mock:
            result = p3.generate(self.output, args, value)
            self.assertEqual(mock.call_count, 2)
            self.assertEqual(result["totals"]["attempted_requests"], 2)
            self.assertEqual(result["totals"]["confirmed_responses"], 2)
            self.assertIsNone(result["totals"]["actual_cost_microusd"])
            self.assertEqual(p3.generate(self.output, self.options(paid()), value)["totals"]["cached_segments"], 2)
            changed = self.options(paid(voice="nova"), live=True,
                                   spend_signers=trust, spend_record=record, spend_signature=args.spend_signature)
            with self.assertRaisesRegex(AnalysisError, "differs"):
                p3.generate(self.output, changed, value)
            self.assertEqual(mock.call_count, 2)

    def test_timeout_stops_duplicate_and_redacts_credential(self):
        value = self.production_stub()
        with patch.object(p3, "live_authorization", return_value={"expires_epoch": int(time.time()) + 120}), \
             patch.object(p3, "credential", return_value="mock-secret"), \
             patch.object(p3, "transport", side_effect=TimeoutError("secret response body")) as mock:
            with self.assertRaisesRegex(AnalysisError, "outcome is unknown") as error:
                p3.generate(self.output, self.options(paid(), live=True), value)
            self.assertNotIn("secret", str(error.exception))
            with self.assertRaisesRegex(AnalysisError, "unknown_request_outcome"):
                p3.generate(self.output, self.options(paid(), live=True), value)
            self.assertEqual(mock.call_count, 1)
        records = list((self.output / "requests").glob("*/result.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(read_json(records[0]), {"status":"unknown"})

    def test_saved_response_recovers_and_failed_publish_keeps_previous_audio(self):
        approved = self.fixture(script())
        first = p3.generate(self.output, self.options(), approved)
        previous = p2.state(self.output)
        with patch.object(p2, "switch_state", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                p3.generate(self.output, self.options(), approved)
        self.assertEqual(p2.state(self.output), previous)
        self.assertTrue(Path(first["audio_manifest"]).exists())
        value = self.production_stub()
        def fake(request, provider, credential, timeout, destination):
            synthetic(request.body["input"], destination)
        with patch.object(p3, "live_authorization", return_value={"expires_epoch": int(time.time()) + 120}), \
             patch.object(p3, "credential", return_value="mock-secret"), patch.object(p3, "transport", side_effect=fake) as mock:
            with patch.object(p3, "normalize", side_effect=OSError("decode stage interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    p3.generate(self.output, self.options(paid(), live=True), value)
            self.assertEqual(p2.state(self.output), previous)
            result = p3.generate(self.output, self.options(paid(), action="recover", live=True), value)
            rows = read_json(Path(result["audio_manifest"]))["segments"]
            self.assertEqual([r["source"] for r in rows], ["recovered","generated"])
            self.assertEqual(mock.call_count, 2)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "requires OpenSSH")
    def test_production_approval_gate_is_reused(self):
        source = self.root / "offline evidence.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=blue:s=160x90:r=10:d=8", "-threads", "1", "-c:v", "mpeg4", str(source)],
                       check=True, timeout=15)
        manifest = Path(p1.analyze("voice", source, self.root / "p1")["frame_manifest_json"])
        root = self.root / "p2"
        root.mkdir()
        p2.prepare(root, source, manifest, {}, {})
        current, context = p2.current_context(root, source, manifest)
        value = script("codex")
        value["context_sha256"] = digest(context)
        frame = context["frames"][0]["id"]
        scenes = {"version": 1, "context_sha256": digest(context), "coverage": "sampled",
                  "scenes": [{"id": "scene", "start_us": 0, "end_us": 8_000_000,
                              "observations": [{"id": "label", "kind": "screen_content",
                              "text": "The frame has a blue background.", "frame_ids": [frame],
                              "question": None}]}]}
        value["scenes_sha256"] = digest(scenes)
        for segment in value["segments"]:
            segment.update(text="Notice the blue background.", frame_ids=[frame])
        draft = {key: value[key] for key in ("version", "language", "context_sha256", "scenes_sha256", "segments")}
        review = p2.finalize(root, current, context, scenes, draft, value["provenance"], value["usage"])
        signers = self.root / "trusted"
        with self.assertRaisesRegex(AnalysisError, "No valid active approval"):
            p3.approved_script(root, source, manifest, signers)

        key = self.root / "temporary-test-reviewer"
        signer = "offline-test@example.test"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True, timeout=10)
        signers.write_text(signer + " " + key.with_suffix(".pub").read_text())
        current = p2.state(root)
        artifact = p2.approval_artifact(root, current, context)
        challenge = self.root / "narration-challenge.json"
        challenge.write_bytes(p2.json_bytes(p2.approval_record(signer, artifact)))
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", p2.NAMESPACE, str(challenge)],
                       check=True, capture_output=True, timeout=10)
        p2.approve(root, current, artifact, signer, signers, challenge.with_suffix(".json.sig"))
        approved = p3.approved_script(root, source, manifest, signers)
        self.assertEqual(approved[1], p2.file_sha(Path(review["script"])))
        Path(review["script"]).write_bytes(b"changed")
        with self.assertRaisesRegex(AnalysisError, "was modified"):
            p3.approved_script(root, source, manifest, signers)
