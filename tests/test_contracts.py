import json
import unittest
from pathlib import Path
from pipeline.contracts import digest, approval_matches

ROOT = Path(__file__).resolve().parents[1]

class Contracts(unittest.TestCase):
    def test_digest_order(self):
        self.assertEqual(digest({"a":1,"b":2}), digest({"b":2,"a":1}))

    def test_approval_invalidated(self):
        artifact = {"text":"Open settings"}
        approval = {"kind":"script","decision":"approved","reviewer":"human","artifact_sha256":digest(artifact)}
        self.assertTrue(approval_matches(approval, artifact, "script"))
        self.assertFalse(approval_matches(approval, {"text":"Close settings"}, "script"))
        self.assertFalse(approval_matches(approval, artifact, "preview"))

    def test_stage_graph(self):
        stages = json.loads((ROOT / "config/stages.json").read_text())["stages"]
        self.assertEqual([s["id"] for s in stages], [f"V{i}" for i in range(10)])
        seen = set()
        for s in stages:
            self.assertTrue(set(s["depends_on"]) <= seen)
            seen.add(s["id"])
        self.assertEqual([s["id"] for s in stages if s["human_gate"]], ["V3","V8"])

    def test_safe_defaults(self):
        config = json.loads((ROOT / "config/production.json").read_text())
        self.assertFalse(config["allow_external_media"])
        self.assertFalse(config["allow_paid_tts"])
