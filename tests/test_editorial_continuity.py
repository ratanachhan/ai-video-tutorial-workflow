import unittest

from pipeline.editorial_continuity import Beat, Chapter, ProtectedAction, plan_review


class EditorialContinuityTests(unittest.TestCase):
    def test_keeps_continuous_runs_and_places_title_at_visual_anchor(self):
        plan = plan_review(
            [Beat(30, ((10, 40),), "Navigation"), Beat(70, ((40, 100),), "Details")],
            [ProtectedAction("Click and result", 37, 46, "configuration")],
            [Chapter("01 Details", 50, 31, 15, 20, 64)], {70}, source_frames=120)
        self.assertEqual(plan["voice_pauses"], [(70, 20)])
        self.assertEqual(plan["demonstration_frames"], 90)
        self.assertEqual(len(plan["shots"]), 1)
        self.assertEqual(plan["titles"], [{"text": "01 Details", "start": 40, "end": 54}])

    def test_extends_real_footage_for_results_and_does_not_pad_simple_navigation(self):
        plan = plan_review(
            [Beat(30, ((0, 30),), "Open"),
             Beat(60, ((60, 90),), "Config", reading_end=131)],
            [ProtectedAction("See value", 63, 85, "configuration")], [], {60}, source_frames=150)
        self.assertEqual(plan["voice_pauses"], [(60, 41)])
        self.assertEqual(plan["shots"][-1]["source_end"], 131)
        self.assertEqual(plan["shots"][0]["output_end"], 30)

    def test_inserts_no_pause_in_speech_and_does_not_invent_still_frames(self):
        with self.assertRaisesRegex(ValueError, "verified quiet boundary"):
            plan_review([Beat(20, ((0, 30),), "Result")], [], [], set(), source_frames=50)
        with self.assertRaisesRegex(ValueError, "Insufficient reviewed footage"):
            plan_review([Beat(30, ((0, 20),), "Result")], [], [], set(), source_frames=50)

    def test_rejects_cut_between_click_and_result_and_unsafe_title(self):
        beats = [Beat(30, ((0, 14), (24, 40)), "Broken click")]
        with self.assertRaisesRegex(ValueError, "interrupts"):
            plan_review(beats, [ProtectedAction("Click", 13, 25, "navigation")], [], set(), source_frames=50)
        with self.assertRaisesRegex(ValueError, "No safe title"):
            plan_review(beats, [], [Chapter("01", 27, 0, 4, 8, 35)], set(), source_frames=50)
